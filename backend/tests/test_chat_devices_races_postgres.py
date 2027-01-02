"""The races of part 3 on the real Postgres lane: one word reported twice and
two devices created with one address, both at the same time."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta

import asyncssh
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import create_access_token
from app.config import settings
from app.models.chat_device import DeviceAccess
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services import device_exec
from app.services.encryption import encrypt
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane

pytestmark = pytestmark

KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def pub(key) -> str:
    return key.export_public_key().decode().strip()


async def _admin() -> dict:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


async def test_two_reports_one_word_postgres(client, monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)

    async def noop(_target):
        return None

    monkeypatch.setattr(device_exec, "check", noop)
    host = Host(id=uuid.uuid4(), slug=f"h-{uuid.uuid4().hex[:8]}", display_name="PC", kind="ssh")
    cred = Credential(name="d", credential_type="ssh_key",
                      encrypted_data=encrypt(json.dumps({"private_key_pem": pem(KEY),
                                                         "public_key": pub(KEY), "username": "argyelan"})))
    word = host.id.hex
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(cred)
        await s.flush()
        s.add(DeviceAccess(host_id=host.id, system="windows", address="192.0.2.150",
                           account="argyelan", credential_id=cred.id, state="waiting",
                           setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                           setup_until=utcnow() + timedelta(minutes=15)))
        await s.commit()
    body = {"word": word, "hostKey": pub(KEY)}
    a, b = await asyncio.gather(
        client.post("/api/v1/device-setup/report", json=body),
        client.post("/api/v1/device-setup/report", json=body),
    )
    assert sorted([a.status_code, b.status_code]) == [200, 404], (a.text, b.text)


async def test_two_creates_one_address_postgres(client, monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    auth = await _admin()
    a, b = await asyncio.gather(
        client.post("/api/v1/devices", headers=auth, json={"name": "race-a", "address": "192.0.2.151"}),
        client.post("/api/v1/devices", headers=auth, json={"name": "race-b", "address": "192.0.2.151"}),
    )
    assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
    loss = a if a.status_code == 409 else b
    assert loss.json()["detail"]["reason"] == "device_known"


async def test_host_delete_real_integrity_error_keeps_id_after_rollback(client, monkeypatch):
    from app.services import runtime_membership

    monkeypatch.setattr(settings, "chat_devices", True)
    auth = await _admin()
    host = Host(id=uuid.uuid4(), slug=f"del-{uuid.uuid4().hex[:8]}", display_name="Delete PC", kind="local")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()

    async def creates_access_just_before_delete(_session, host_id):
        cred = Credential(name="race", credential_type="ssh_key",
                          encrypted_data=encrypt(json.dumps({"private_key_pem": pem(KEY),
                                                             "public_key": pub(KEY), "username": "argyelan"})))
        async with AsyncSession(test_engine, expire_on_commit=False) as other:
            other.add(cred)
            await other.flush()
            other.add(DeviceAccess(host_id=host_id, system="windows", address="192.0.2.152",
                                   account="argyelan", credential_id=cred.id, state="waiting"))
            await other.commit()
        return []

    monkeypatch.setattr(runtime_membership, "worker_of_runtimes", creates_access_just_before_delete)
    got = await client.delete(f"/api/v1/hosts/{host.id}", headers=auth)
    assert got.status_code == 409, got.text
    assert got.json()["detail"] == {"reason": "device_access_first", "name": "Delete PC"}


async def test_old_key_check_and_new_key_race_postgres(monkeypatch):
    from sqlalchemy import update
    from sqlmodel import select

    from app.models.chat_device import DeviceAccess
    from app.models.credential import Credential
    from app.models.host import Host
    from app.services import chat_devices, device_exec
    from app.services.encryption import encrypt

    monkeypatch.setattr(settings, "chat_devices", True)
    key = asyncssh.generate_private_key("ssh-ed25519")
    other = asyncssh.generate_private_key("ssh-ed25519")
    old = " ".join(other.export_public_key().decode().split()[:2])
    new = " ".join(key.export_public_key().decode().split()[:2])
    host = Host(id=uuid.uuid4(), slug=f"race-{uuid.uuid4().hex[:8]}", display_name="PC", kind="ssh")
    cred = Credential(id=uuid.uuid4(), name="d", credential_type="ssh_key",
                      encrypted_data=encrypt(json.dumps({
                          "private_key_pem": key.export_private_key().decode(),
                          "public_key": new, "username": "argyelan"})))
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(cred)
        await s.flush()
        s.add(DeviceAccess(host_id=host.id, system="windows", address="192.0.2.153",
                           account="argyelan", credential_id=cred.id, state="waiting", host_key=old))
        await s.commit()

    async def off(_target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)

    async with AsyncSession(test_engine, expire_on_commit=False) as blocker:
        await blocker.execute(select(DeviceAccess).where(
            DeviceAccess.host_id == host.id).with_for_update())
        async with AsyncSession(test_engine, expire_on_commit=False) as writer:
            task = asyncio.create_task(chat_devices.set_host_key(writer, host.id, new, "/x"))
            await asyncio.sleep(0.2)
            await blocker.execute(update(DeviceAccess).where(
                DeviceAccess.host_id == host.id).values(state="ready"))
            await blocker.commit()
            await task
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == new and row.state == "waiting"


async def test_a_new_key_waits_for_a_removal_and_changes_nothing_postgres(monkeypatch):
    from sqlalchemy import update
    from sqlmodel import select

    from app.models.chat_device import DeviceAccess
    from app.models.credential import Credential
    from app.models.host import Host
    from app.services import chat_devices, device_exec
    from app.services.encryption import encrypt
    from app.utils import utcnow

    monkeypatch.setattr(settings, "chat_devices", True)
    key = asyncssh.generate_private_key("ssh-ed25519")
    other = asyncssh.generate_private_key("ssh-ed25519")
    old = " ".join(other.export_public_key().decode().split()[:2])
    new = " ".join(key.export_public_key().decode().split()[:2])
    host = Host(id=uuid.uuid4(), slug=f"race-{uuid.uuid4().hex[:8]}", display_name="PC", kind="ssh")
    cred = Credential(id=uuid.uuid4(), name="d", credential_type="ssh_key",
                      encrypted_data=encrypt(json.dumps({
                          "private_key_pem": key.export_private_key().decode(),
                          "public_key": new, "username": "argyelan"})))
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(cred)
        await s.flush()
        s.add(DeviceAccess(host_id=host.id, system="windows", address="192.0.2.154",
                           account="argyelan", credential_id=cred.id, state="ready", host_key=old))
        await s.commit()

    async def off(_target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)

    async with AsyncSession(test_engine, expire_on_commit=False) as blocker:
        await blocker.execute(select(DeviceAccess).where(
            DeviceAccess.host_id == host.id).with_for_update())
        async with AsyncSession(test_engine, expire_on_commit=False) as writer:
            task = asyncio.create_task(chat_devices.set_host_key(writer, host.id, new, "/x"))
            await asyncio.sleep(0.2)
            await blocker.execute(update(DeviceAccess).where(
                DeviceAccess.host_id == host.id).values(state="removing", removing_since=utcnow()))
            await blocker.commit()
            with pytest.raises(chat_devices.Refused) as no:
                await task
            assert no.value.reason == "not_ready"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == old and row.state == "removing"


async def test_setup_waits_for_a_removal_and_gives_no_word_postgres(monkeypatch):
    from sqlalchemy import update
    from sqlmodel import select

    from app.models.chat_device import DeviceAccess
    from app.models.credential import Credential
    from app.models.host import Host
    from app.services import chat_devices, device_exec
    from app.services.encryption import encrypt
    from app.utils import utcnow

    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr(chat_devices, "https_base_url", lambda: "https://mc.example.test")
    key = asyncssh.generate_private_key("ssh-ed25519")
    other = asyncssh.generate_private_key("ssh-ed25519")
    old = " ".join(other.export_public_key().decode().split()[:2])
    new = " ".join(key.export_public_key().decode().split()[:2])
    host = Host(id=uuid.uuid4(), slug=f"race-{uuid.uuid4().hex[:8]}", display_name="PC", kind="ssh")
    cred = Credential(id=uuid.uuid4(), name="d", credential_type="ssh_key",
                      encrypted_data=encrypt(json.dumps({
                          "private_key_pem": key.export_private_key().decode(),
                          "public_key": new, "username": "argyelan"})))
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(cred)
        await s.flush()
        s.add(DeviceAccess(host_id=host.id, system="windows", address="192.0.2.155",
                           account="argyelan", credential_id=cred.id, state="ready", host_key=old))
        await s.commit()

    async def off(_target):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "check", off)

    async with AsyncSession(test_engine, expire_on_commit=False) as blocker:
        await blocker.execute(select(DeviceAccess).where(
            DeviceAccess.host_id == host.id).with_for_update())
        async with AsyncSession(test_engine, expire_on_commit=False) as writer:
            task = asyncio.create_task(chat_devices.setup_device(writer, host.id))
            await asyncio.sleep(0.2)
            await blocker.execute(update(DeviceAccess).where(
                DeviceAccess.host_id == host.id).values(state="removing", removing_since=utcnow()))
            await blocker.commit()
            with pytest.raises(chat_devices.Refused) as no:
                await task
            assert no.value.reason == "not_ready"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.setup_hash is None and row.state == "removing"
