"""Devices a chat may use, part 3: the person's routes (docs/specs/chat-devices.md).

Red first: the router and service of this part did not exist when these tests
were written.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import create_access_token, generate_agent_token
from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services.encryption import decrypt, encrypt
from app.utils import utcnow
from tests.conftest import test_engine

pytestmark = pytest.mark.asyncio

KEY = asyncssh.generate_private_key("ssh-ed25519")
OTHER_KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def pub(key) -> str:
    return key.export_public_key().decode().strip()


async def admin() -> dict:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    from app.routers import chat_devices as router_mod

    router_mod._setup_attempts.clear()


async def _host(**more) -> Host:
    host = Host(slug=f"h-{uuid.uuid4().hex[:8]}", display_name=f"PC-{uuid.uuid4().hex[:6]}", kind="ssh", **more)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()
        return host


async def _seed_access(host: Host, *, state="ready", host_key=None, address="192.0.2.20", **more):
    private = KEY
    credential = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem(private), "public_key": pub(private), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(credential)
        await s.flush()
        access = DeviceAccess(
            host_id=host.id, system="windows", address=address, account="argyelan",
            credential_id=credential.id, state=state, host_key=host_key or pub(OTHER_KEY),
            **more,
        )
        s.add(access)
        await s.commit()
        return access, credential


async def _visit(host: Host, *, state="open", **more) -> DeviceVisit:
    now = utcnow()
    fields = {
        "id": uuid.uuid4(), "host_id": host.id, "host_name": host.display_name,
        "state": state, "created_at": now,
    }
    if state == "open":
        fields.update(span="hour", opened_at=now, until=now + timedelta(hours=1))
    elif state == "asked":
        fields.update(wants="access", asked_at=now, ask_until=now + timedelta(hours=24))
    elif state == "ended":
        fields.update(ended_at=now, ended_why="person")
    fields.update(more)
    visit = DeviceVisit(**fields)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(visit)
        await s.commit()
        return visit


async def _run(host: Host, visit: DeviceVisit, *, state="running", **more) -> DeviceRun:
    now = utcnow()
    fields = {
        "id": uuid.uuid4(), "visit_id": visit.id, "host_id": host.id, "limit_s": 600,
        "state": state, "holds": state in ("running", "unknown"),
        "holds_until": now + timedelta(minutes=11), "started_at": now,
    }
    if state not in ("running", "unknown"):
        fields["ended_at"] = now
    fields.update(more)
    run = DeviceRun(**fields)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(run)
        await s.commit()
        return run


async def _agent_token() -> str:
    from app.models.agent import Agent

    raw, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Agent(name=f"A-{uuid.uuid4().hex[:6]}", agent_runtime="cli-bridge", agent_token_hash=token_hash))
        await s.commit()
    return raw


async def _place_token() -> str:
    from app.models.chat_place import ChatPlace
    from app.services import place_tokens

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
        return await place_tokens.issue(s, place)


async def test_every_admin_route_refuses_agent_and_place_tokens(client):
    from app.routers import chat_devices as router_mod

    auth = await admin()
    agent = await _agent_token()
    place = await _place_token()
    host = await _host()
    for route in router_mod.router.routes:
        path = route.path.replace("{device_id}", str(host.id))
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            for raw in (agent, place):
                kw = {"headers": {"Authorization": f"Bearer {raw}"}}
                if method in ("POST", "PUT", "PATCH"):
                    kw["json"] = {}
                got = await client.request(method, path, **kw)
                assert got.status_code in (401, 403), (method, path, raw[:8], got.status_code, got.text)
    assert auth


async def test_switch_off_answers_devices_off_everywhere(client, monkeypatch):
    from app.routers import chat_devices as router_mod

    monkeypatch.setattr(settings, "chat_devices", False)
    auth = await admin()
    host = await _host()
    for route in router_mod.router.routes:
        path = route.path.replace("{device_id}", str(host.id))
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            kw = {"headers": auth, "json": {}} if method in ("POST", "PUT", "PATCH") else {"headers": auth}
            got = await client.request(method, path, **kw)
            assert got.status_code == 409, (method, path, got.status_code, got.text)
            assert got.json()["detail"]["reason"] == "devices_off"


async def test_create_list_duplicates_and_restore(client):
    auth = await admin()
    got = await client.post("/api/v1/devices", headers=auth, json={"name": "windows-pc", "address": "192.0.2.20"})
    assert got.status_code == 200, got.text
    item = got.json()
    assert item["setup"] == "waiting" and item["name"] == "windows-pc" and item["address"] == "192.0.2.20"
    device_id = item["id"]
    listed = await client.get("/api/v1/devices", headers=auth)
    assert listed.status_code == 200
    assert [d["id"] for d in listed.json()] == [device_id]
    # one address, one name, one access per host
    assert (await client.post("/api/v1/devices", headers=auth, json={"name": "other", "address": "192.0.2.20"})).json()["detail"]["reason"] == "device_known"
    assert (await client.post("/api/v1/devices", headers=auth, json={"name": "windows-pc", "address": "192.0.2.21"})).json()["detail"]["reason"] == "name_taken"
    assert (await client.post("/api/v1/devices", headers=auth, json={"hostId": device_id, "address": "192.0.2.22"})).json()["detail"]["reason"] == "device_known"

    # take it off by forget and bring it back with its recent visits
    recent = await _visit(await _host_by_id(device_id), state="ended", created_at=utcnow() - timedelta(days=2))
    old = await _visit(await _host_by_id(device_id), state="ended", created_at=utcnow() - timedelta(days=100))
    gone = await client.delete(f"/api/v1/devices/{device_id}?forget=true", headers=auth)
    assert gone.status_code in (200, 204), gone.text
    assert (await client.get(f"/api/v1/devices/{device_id}/visits", headers=auth)).status_code == 404
    back = await client.post("/api/v1/devices", headers=auth, json={"name": "windows-pc", "address": "192.0.2.23"})
    assert back.status_code == 200, back.text
    assert back.json()["id"] == device_id
    visits = await client.get(f"/api/v1/devices/{device_id}/visits", headers=auth)
    ids = {v["id"] for v in visits.json()["visits"]}
    assert str(recent.id) in ids and str(old.id) not in ids


async def _host_by_id(ident: str) -> Host:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return await s.get(Host, uuid.UUID(ident))


async def test_setup_needs_https_and_returns_a_strict_command(client, monkeypatch):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="waiting", host_key=pub(OTHER_KEY))
    from app.routers import nodes

    monkeypatch.setattr(nodes, "install_base_urls", lambda: [{"label": "LAN", "url": "http://192.0.2.10"}])
    off = await client.post(f"/api/v1/devices/{host.id}/setup", headers=auth)
    assert off.status_code == 409 and off.json()["detail"]["reason"] == "https_needed"

    monkeypatch.setattr(nodes, "install_base_urls", lambda: [{"label": "LAN", "url": "https://192.0.2.10"}])
    got = await client.post(f"/api/v1/devices/{host.id}/setup", headers=auth)
    assert got.status_code == 200, got.text
    doc = got.json()
    assert doc["command"].lstrip().startswith("& {")
    assert "argyelan" in doc["command"] and "https://192.0.2.10" in doc["command"]
    assert doc["word"] in doc["command"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        access = await s.get(DeviceAccess, host.id)
    assert access.setup_hash == __import__("hashlib").sha256(doc["word"].encode()).hexdigest()
    from app.utils import ensure_aware

    assert ensure_aware(access.setup_until) > utcnow() + timedelta(minutes=14)


async def test_host_key_bad_and_change_ends_windows_and_runs(client, monkeypatch):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="ready", host_key=pub(OTHER_KEY))
    v_open = await _visit(host, state="open")
    v_ask = await _visit(host, state="asked")
    run = await _run(host, v_open)

    from app.services import device_exec

    async def off(_target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)
    bad = await client.put(f"/api/v1/devices/{host.id}/host-key", headers=auth, json={"line": "not a key"})
    assert bad.status_code == 422 and bad.json()["detail"]["reason"] == "bad_host_key"

    # a one-time word is wiped by a valid paste
    word = "x" * 43
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        access = await s.get(DeviceAccess, host.id)
        access.setup_hash = __import__("hashlib").sha256(word.encode()).hexdigest()
        access.setup_until = utcnow() + timedelta(minutes=15)
        await s.commit()

    new_key = pub(KEY)
    got = await client.put(f"/api/v1/devices/{host.id}/host-key", headers=auth, json={"line": new_key + " comment"})
    assert got.status_code == 200, got.text
    assert got.json()["hostKey"] == new_key and got.json()["reach"] == "off" and got.json()["setup"] == "waiting"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(DeviceAccess, host.id)
        assert a.host_key == new_key and a.setup_hash is None
        v1 = await s.get(DeviceVisit, v_open.id)
        v2 = await s.get(DeviceVisit, v_ask.id)
        r = await s.get(DeviceRun, run.id)
    assert v1.state == "ended" and v1.ended_why == "key_changed"
    assert v2.state == "ended" and v2.ended_why == "key_changed"
    assert r.state == "unknown" and r.holds is True
    assert r.stop_asked_at is not None and r.ended_at is None


async def test_lock_ends_visits_and_running_command_unlock_opens_none(client):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="ready")
    v_open = await _visit(host, state="open")
    v_ask = await _visit(host, state="asked")
    run = await _run(host, v_open)
    got = await client.put(f"/api/v1/devices/{host.id}/lock", headers=auth, json={"locked": True})
    assert got.status_code == 200 and got.json()["locked"] is True
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).locked is True
        assert (await s.get(DeviceVisit, v_open.id)).ended_why == "locked"
        assert (await s.get(DeviceVisit, v_ask.id)).ended_why == "locked"
        r = await s.get(DeviceRun, run.id)
        assert r.state == "unknown" and r.holds is True
        assert r.stop_asked_at is not None and r.ended_at is None
    got = await client.put(f"/api/v1/devices/{host.id}/lock", headers=auth, json={"locked": False})
    assert got.status_code == 200 and got.json()["locked"] is False
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).state == "ready"


async def test_settle_lets_unknown_runs_go_but_not_running(client):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="ready")
    v = await _visit(host, state="open")
    unknown = await _run(host, v, state="unknown")
    ok = await client.post(f"/api/v1/devices/{host.id}/settle", headers=auth)
    assert ok.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        r = await s.get(DeviceRun, unknown.id)
    assert r.state == "unknown" and r.holds is False
    running = await _run(host, v, state="running")
    busy = await client.post(f"/api/v1/devices/{host.id}/settle", headers=auth)
    assert busy.status_code == 409 and busy.json()["detail"]["reason"] == "busy"
    assert running.state == "running"


async def test_visits_page_and_unknown(client):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="ready")
    visits = [await _visit(host, state="ended", created_at=utcnow() - timedelta(minutes=i)) for i in range(25)]
    got = await client.get(f"/api/v1/devices/{host.id}/visits", headers=auth)
    doc = got.json()
    assert got.status_code == 200 and len(doc["visits"]) == 20 and doc["hasMore"] is True
    assert doc["visits"][0]["id"] == str(visits[0].id)
    older = await client.get(f"/api/v1/devices/{host.id}/visits", headers=auth,
                             params={"before": doc["visits"][-1]["id"]})
    assert older.status_code == 200 and len(older.json()["visits"]) == 5
    hidden = await _host(devices_hidden=True)
    assert (await client.get(f"/api/v1/devices/{hidden.id}/visits", headers=auth)).status_code == 404


async def test_address_is_free_while_its_device_is_removing(client):
    auth = await admin()
    host = await _host()
    await _seed_access(host, state="ready", address="192.0.2.60")
    removed = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert removed.status_code == 200 and removed.json()["setup"] == "removing"
    other = await client.post("/api/v1/devices", headers=auth, json={"name": "new-pc", "address": "192.0.2.60"})
    assert other.status_code == 200, other.text
    assert other.json()["setup"] == "waiting"


async def test_delete_forget_removes_access_and_key_but_keeps_host(client):
    auth = await admin()
    host = await _host()
    access, credential = await _seed_access(host, state="ready")
    v = await _visit(host, state="open")
    run = await _run(host, v)
    got = await client.delete(f"/api/v1/devices/{host.id}?forget=true", headers=auth)
    assert got.status_code in (200, 204)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None
        assert await s.get(Credential, credential.id) is None
        h = await s.get(Host, host.id)
        assert h.devices_hidden is True
        assert (await s.get(DeviceVisit, v.id)).ended_why == "removed"
        run_row = await s.get(DeviceRun, run.id)
        assert run_row.state == "unknown" and run_row.holds is True


async def test_delete_access_first_on_host_and_vault(client):
    auth = await admin()
    host = await _host()
    access, credential = await _seed_access(host, state="ready")
    got = await client.delete(f"/api/v1/hosts/{host.id}", headers=auth)
    assert got.status_code == 409
    assert got.json()["detail"] == {"reason": "device_access_first", "name": host.display_name}
    patched = await client.patch(f"/api/v1/credentials/{credential.id}", headers=auth, json={"notes": "x"})
    assert patched.status_code == 409 and patched.json()["detail"]["reason"] == "device_access_first"
    deleted = await client.delete(f"/api/v1/credentials/{credential.id}", headers=auth)
    assert deleted.status_code == 409 and deleted.json()["detail"]["name"] == host.display_name


async def test_setup_replaces_a_missing_or_unreadable_key(client, monkeypatch):
    auth = await admin()
    host = await _host()
    access, credential = await _seed_access(host, state="ready", host_key=pub(OTHER_KEY))
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        cred = await s.get(Credential, credential.id)
        cred.encrypted_data = "not a fernet token"
        await s.commit()
    from app.routers import nodes

    monkeypatch.setattr(nodes, "install_base_urls", lambda: [{"label": "LAN", "url": "https://192.0.2.10"}])
    got = await client.post(f"/api/v1/devices/{host.id}/setup", headers=auth)
    assert got.status_code == 200, got.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(DeviceAccess, host.id)
        cred = await s.get(Credential, credential.id)
    assert a.state == "waiting" and a.credential_id == credential.id
    key = json.loads(decrypt(cred.encrypted_data))
    assert key["public_key"] in got.json()["command"]
    assert "BEGIN" not in got.text and "PRIVATE" not in got.text


async def test_private_key_never_in_device_answers(client):
    auth = await admin()
    got = await client.post("/api/v1/devices", headers=auth, json={"name": "keys-pc", "address": "192.0.2.30"})
    assert got.status_code == 200
    device_id = got.json()["id"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        access = await s.get(DeviceAccess, uuid.UUID(device_id))
        cred = await s.get(Credential, access.credential_id)
    secret = json.loads(decrypt(cred.encrypted_data))["private_key_pem"]
    from app.routers import nodes

    old = nodes.install_base_urls
    nodes.install_base_urls = lambda: [{"label": "LAN", "url": "https://192.0.2.10"}]
    try:
        setup = await client.post(f"/api/v1/devices/{device_id}/setup", headers=auth)
    finally:
        nodes.install_base_urls = old
    for resp in (got, setup, await client.get("/api/v1/devices", headers=auth),
                 await client.get(f"/api/v1/devices/{device_id}/visits", headers=auth),
                 await client.get("/api/v1/credentials", headers=auth),
                 await client.get(f"/api/v1/credentials/{cred.id}", headers=auth)):
        assert secret not in resp.text
