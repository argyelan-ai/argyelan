"""Taking access away: normal removal goes on by itself until MC's key is off
the device; a refused key counts as done; ``?forget=true`` does not wait.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import asyncssh
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.credential import Credential
from app.models.host import Host
from app.services import chat_devices, device_exec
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


async def admin() -> dict:
    from app.auth import create_access_token
    from app.models.user import User

    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)


@pytest.fixture
async def device():
    dev = await Device().start()
    dev.fits = [pub(KEY)]
    yield dev
    await dev.stop()


async def _seed(address: str, host_key: str) -> tuple[Host, DeviceAccess, Credential]:
    host = Host(id=uuid.uuid4(), slug=f"h-{uuid.uuid4().hex[:8]}",
                display_name=f"PC-{uuid.uuid4().hex[:6]}", kind="ssh")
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
        access = DeviceAccess(
            host_id=host.id, system="windows", address=address, account="argyelan",
            credential_id=credential.id, state="ready", host_key=host_key,
        )
        s.add(access)
        await s.commit()
        return host, access, credential


async def test_removing_runs_script_and_forgets_only_when_key_is_off(client, device):
    auth = await admin()
    host, access, credential = await _seed(f"127.0.0.1:{device.port}", pub(device.host_key))
    now = utcnow()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        visit = DeviceVisit(id=uuid.uuid4(), host_id=host.id, host_name=host.display_name,
                            state="open", span="hour", opened_at=now, until=now + timedelta(hours=1),
                            created_at=now)
        s.add(visit)
        await s.flush()
        run = DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600,
                        state="running", holds=True, holds_until=now + timedelta(minutes=11),
                        started_at=now)
        s.add(run)
        await s.commit()
        visit_id, run_id = visit.id, run.id

    got = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert got.status_code == 200 and got.json()["setup"] == "removing"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(DeviceAccess, host.id)
        v = await s.get(DeviceVisit, visit_id)
        r = await s.get(DeviceRun, run_id)
    assert a.state == "removing" and a.setup_hash is None and a.setup_until is None
    assert v.ended_why == "removed"
    assert r.state == "unknown" and r.holds is True
    assert r.stop_asked_at is not None and r.ended_at is None

    async def removes_key(dev, process, n: bytes) -> None:
        await dev.hears(process)  # the script line
        dev.fits = []  # the next connection must refuse MC's key
        process.stdout.write(b"\r\n" + n + b" end 0 done 1\r\n")
        await dev.hears(process)

    device.talk = removes_key
    assert await chat_devices.removal_round() is True  # the unknown run still holds it
    assert not device.received, "without the key nobody could end the command that still runs"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceRun, run_id)
        row.holds = False
        await s.commit()
    assert await chat_devices.removal_round(force=True) is False
    assert device.received, "the removal script never reached the device"
    script = base64.b64decode(device.received[0].split(b" ")[1]).decode("utf-8")
    assert "$env:USERPROFILE" in script and "Get-ChildItem" in script and "Remove-Item" in script
    assert "Get-LocalUser" not in script and "authorized_keys" not in script

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None
        assert await s.get(Credential, credential.id) is None
        h = await s.get(Host, host.id)
        assert h.devices_hidden is True
        assert await s.get(DeviceVisit, visit_id) is not None
        assert await s.get(DeviceRun, run_id) is not None


async def test_refused_key_counts_as_done(client, device):
    auth = await admin()
    device.fits = []
    host, access, credential = await _seed(f"127.0.0.1:{device.port}", pub(device.host_key))
    got = await client.delete(f"/api/v1/devices/{host.id}?forget=false", headers=auth)
    assert got.status_code == 200
    assert await chat_devices.removal_round() is False
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None
        assert (await s.get(Host, host.id)).devices_hidden is True


async def test_off_device_stays_removing_and_round_returns_pending(client, device, monkeypatch):
    auth = await admin()
    host, access, credential = await _seed(f"127.0.0.1:{device.port}", pub(device.host_key))

    async def unavailable(*_a, **_k):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", unavailable)
    got = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert got.status_code == 200
    assert await chat_devices.removal_round() is True
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        assert row is not None and row.state == "removing" and row.removing_since is not None


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs pwsh")
async def test_removal_script_takes_the_whole_key_folder_off(tmp_path):
    profile = tmp_path / "profile"
    ssh = profile / ".ssh"
    ssh.mkdir(parents=True)
    keys = ssh / "authorized_keys"
    keys.write_text(f"restrict {pub(KEY)}\nssh-ed25519 AAAAother\n", encoding="utf-8")
    (ssh / "id_rsa").write_text("foreign key\n", encoding="utf-8")
    script = chat_devices._remove_command("argyelan")
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    done = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                          capture_output=True, timeout=60,
                          env={**os.environ, "USERPROFILE": str(profile)})
    assert done.returncode == 0, done.stderr.decode()
    assert not keys.exists() and not (ssh / "id_rsa").exists()
    assert ssh.is_dir()


async def test_forget_does_not_wait_for_the_device(client, monkeypatch):
    auth = await admin()

    async def must_not_run(*_a, **_k):
        raise AssertionError("device contacted on forget")

    monkeypatch.setattr(device_exec, "run", must_not_run)
    host, access, credential = await _seed("192.0.2.200", pub(asyncssh.generate_private_key("ssh-ed25519")))
    got = await client.delete(f"/api/v1/devices/{host.id}?forget=true", headers=auth)
    assert got.status_code == 200 and got.json()["setup"] == "none"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None
        assert await s.get(Credential, credential.id) is None
