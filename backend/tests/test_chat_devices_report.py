"""The one device route without a login: ``POST /api/v1/device-setup/report``.

The word is redeemed in one atomic step; every "no" is the same 404; the host
key comes only from the report (never from the connection).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta

import asyncssh
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceVisit
from app.models.credential import Credential
from app.models.host import Host
from app.services import device_exec
from app.services.encryption import encrypt
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_device_exec import Device

pytestmark = pytest.mark.asyncio

KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def pub(key) -> str:
    return key.export_public_key().decode().strip()


def word_of(access: DeviceAccess) -> str:
    return access.host_id.hex


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    from app.routers import chat_devices as router_mod

    router_mod._setup_attempts.clear()


@pytest.fixture
async def device():
    dev = await Device().start()
    dev.fits = [pub(KEY)]
    yield dev
    await dev.stop()


async def _access(address: str, **more) -> tuple[Host, DeviceAccess]:
    host = Host(id=uuid.uuid4(), slug=f"h-{uuid.uuid4().hex[:8]}", display_name=f"PC-{uuid.uuid4().hex[:6]}", kind="ssh")
    word = host.id.hex
    credential = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem(KEY), "public_key": pub(KEY), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(credential)
        await s.flush()
        fields = {
            "host_id": host.id, "system": "windows", "address": address, "account": "argyelan",
            "credential_id": credential.id, "state": "waiting",
            "setup_hash": hashlib.sha256(word.encode()).hexdigest(),
            "setup_until": utcnow() + timedelta(minutes=15),
        }
        fields.update(more)
        access = DeviceAccess(**fields)
        s.add(access)
        await s.commit()
        return host, access


async def _fresh(access: DeviceAccess, word: str, minutes: int = 15) -> str:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, access.host_id)
        row.setup_hash = hashlib.sha256(word.encode()).hexdigest()
        row.setup_until = utcnow() + timedelta(minutes=minutes)
        await s.commit()
    return word


async def test_report_sets_key_and_ready_with_the_stand_in(client, device):
    host, access = await _access(f"127.0.0.1:{device.port}")
    word = word_of(access)
    got = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": pub(device.host_key)})
    assert got.status_code == 200, got.text
    doc = got.json()
    assert doc["setup"] == "ready" and doc["reach"] == "ok"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        h = await s.get(Host, host.id)
    assert row.state == "ready" and row.check_result == "ok"
    assert row.host_key == pub(device.host_key)
    assert row.setup_hash is None and row.setup_until is None
    assert h.ssh_host_key is None  # nothing learned into the registry
    assert device.connections >= 1


async def test_word_twice_expired_and_every_no_looks_the_same(client, device):
    host, access = await _access(f"127.0.0.1:{device.port}")
    word = word_of(access)
    first = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": pub(device.host_key)})
    assert first.status_code == 200
    no = lambda r: (r.status_code, r.json())  # noqa: E731
    again = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": pub(device.host_key)})

    host2, access2 = await _access("192.0.2.99")
    expired = await _fresh(access2, word_of(access2), minutes=-1)
    exp = await client.post("/api/v1/device-setup/report", json={"word": expired, "hostKey": pub(OTHER)})
    unknown = await client.post("/api/v1/device-setup/report", json={"word": "nope", "hostKey": pub(OTHER)})
    other_key = asyncssh.generate_private_key("ssh-ed25519")
    for r in (again, exp, unknown):
        assert no(r) == (404, {"detail": {"reason": "setup_word_invalid"}}), (r.status_code, r.text)
    assert host.id != host2.id


OTHER = asyncssh.generate_private_key("ssh-ed25519")


async def test_bad_host_key_and_duplicate_consume_the_word(client, device, monkeypatch):
    host, access = await _access(f"127.0.0.1:{device.port}")
    word = word_of(access)
    bad = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": "ssh-rsa AAAA"})
    assert bad.status_code == 422 and bad.json()["detail"]["reason"] == "bad_host_key"
    used = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": pub(device.host_key)})
    assert used.status_code == 404  # word used up even by the bad key

    host2, access2 = await _access("192.0.2.100")
    word2 = await _fresh(access2, word_of(access2))
    # same key as the first device? first has none (bad key consumed); use a device with its key
    other_host, other_access = await _access("192.0.2.101")
    key_other = asyncssh.generate_private_key("ssh-ed25519")

    async def off(_target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)
    ok = await client.post("/api/v1/device-setup/report",
                           json={"word": word_of(other_access), "hostKey": pub(key_other)})
    # the stand-in address is not reachable: word was still consumed, device stays waiting
    assert ok.status_code == 200 and ok.json()["setup"] == "waiting"
    dup = await client.post("/api/v1/device-setup/report",
                            json={"word": word2, "hostKey": pub(key_other)})
    assert dup.status_code == 409 and dup.json()["detail"]["reason"] == "device_known"
    replay = await client.post("/api/v1/device-setup/report",
                               json={"word": word2, "hostKey": pub(key_other)})
    assert replay.status_code == 404


async def test_report_never_learns_the_host_key_from_the_connection(client, device):
    host, access = await _access(f"127.0.0.1:{device.port}")
    reported = pub(asyncssh.generate_private_key("ssh-ed25519"))
    got = await client.post("/api/v1/device-setup/report", json={"word": word_of(access), "hostKey": reported})
    assert got.status_code == 200
    assert got.json()["setup"] == "waiting" and got.json()["reach"] == "changed"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        h = await s.get(Host, host.id)
    assert row.host_key == reported  # not the key the connection presented
    assert h.ssh_host_key is None


async def test_body_limit_and_rate_limit(client, device):
    host, access = await _access("192.0.2.110")
    big = await client.post("/api/v1/device-setup/report", content=b"{" + b"x" * 4096 + b"}")
    assert big.status_code == 413
    for _ in range(5):
        r = await client.post("/api/v1/device-setup/report", json={"word": "bad", "hostKey": "x"})
        assert r.status_code == 404
    blocked = await client.post("/api/v1/device-setup/report", json={"word": "bad", "hostKey": "x"})
    assert blocked.status_code == 429


async def test_same_key_again_keeps_window_and_time_moves(client, device):
    host, access = await _access(f"127.0.0.1:{device.port}")
    first = await client.post("/api/v1/device-setup/report",
                              json={"word": word_of(access), "hostKey": pub(device.host_key)})
    assert first.status_code == 200 and first.json()["setup"] == "ready"
    now = utcnow()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        v = DeviceVisit(id=uuid.uuid4(), host_id=host.id, host_name=host.display_name,
                        state="open", span="hour", opened_at=now, until=now + timedelta(hours=1),
                        created_at=now)
        s.add(v)
        await s.get(DeviceAccess, host.id)
        await s.commit()
        vid = v.id
    seen = utcnow()
    await _fresh(access, word_of(access))
    again = await client.post("/api/v1/device-setup/report",
                              json={"word": word_of(access), "hostKey": pub(device.host_key)})
    assert again.status_code == 200 and again.json()["setup"] == "ready"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(DeviceAccess, host.id)
        v = await s.get(DeviceVisit, vid)
    assert a.host_key_at is not None and a.state == "ready"
    assert v.state == "open"
    assert seen.replace(tzinfo=None) <= a.host_key_at.replace(tzinfo=None)


async def _admin() -> dict:
    from app.auth import create_access_token
    from app.models.user import User

    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


async def test_check_new_address_only_when_pinned_key_answers(client, device):
    auth = await _admin()
    host, access = await _access("127.0.0.1:1", host_key=pub(device.host_key), state="waiting")
    got = await client.post(f"/api/v1/devices/{host.id}/check", headers=auth,
                            json={"address": f"127.0.0.1:{device.port}"})
    assert got.status_code == 200, got.text
    assert got.json()["reach"] == "ok" and got.json()["setup"] == "ready"
    assert got.json()["address"] == f"127.0.0.1:{device.port}"

    # another device has that address: device_known and nothing stored
    host2, access2 = await _access("127.0.0.1:2", host_key=pub(OTHER))
    dup = await client.post(f"/api/v1/devices/{host2.id}/check", headers=auth,
                            json={"address": f"127.0.0.1:{device.port}"})
    assert dup.status_code == 409 and dup.json()["detail"]["reason"] == "device_known"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host2.id)).address == "127.0.0.1:2"

    # wrong pinned key: the new address is not stored
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        (await s.get(DeviceAccess, host.id)).address = "127.0.0.1:9"
        await s.commit()
    other = pub(asyncssh.generate_private_key("ssh-ed25519"))
    host3, access3 = await _access("127.0.0.1:3", host_key=other)
    changed = await client.post(f"/api/v1/devices/{host3.id}/check", headers=auth,
                                json={"address": f"127.0.0.1:{device.port}"})
    assert changed.status_code == 200 and changed.json()["reach"] == "changed"
    assert changed.json()["address"] == "127.0.0.1:3"


async def test_word_is_bound_to_its_own_device(client, device):
    host_a, access_a = await _access(f"127.0.0.1:{device.port}")
    host_b, access_b = await _access("192.0.2.160")
    got = await client.post("/api/v1/device-setup/report",
                            json={"word": word_of(access_a), "hostKey": pub(device.host_key)})
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(DeviceAccess, host_a.id)
        b = await s.get(DeviceAccess, host_b.id)
    assert a.host_key == pub(device.host_key)
    assert b.host_key is None and b.setup_hash == hashlib.sha256(word_of(access_b).encode()).hexdigest()
    assert host_a.id != host_b.id


async def test_two_reports_at_once_redeem_once(client, device):
    host, access = await _access(f"127.0.0.1:{device.port}")
    word = word_of(access)
    body = json.dumps({"word": word, "hostKey": pub(device.host_key)})
    a, b = await asyncio.gather(
        client.post("/api/v1/device-setup/report", content=body),
        client.post("/api/v1/device-setup/report", content=body),
    )
    codes = sorted([a.status_code, b.status_code])
    assert codes[0] == 200 and codes[1] == 404, (a.text, b.text)
