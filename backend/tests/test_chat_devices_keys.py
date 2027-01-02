"""MC's device private key is in the vault only: no answer of any route carries it."""
from __future__ import annotations

import json
import uuid

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import sealed_routes as sr
from app.auth import create_access_token
from app.config import settings
from app.models.chat_device import DeviceAccess
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services.encryption import encrypt
from tests.conftest import test_engine
from tests.test_sealed_route_probe import _path_for, _seed

pytestmark = pytest.mark.asyncio


async def _admin() -> tuple[uuid.UUID, dict]:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    raw = create_access_token(str(user.id), "admin", user.token_version)
    return user.id, {"Authorization": f"Bearer {raw}"}


async def _fresh(uid: uuid.UUID) -> dict:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        user = await s.get(User, uid)
        version = user.token_version if user is not None else 0
    return {"Authorization": f"Bearer {create_access_token(str(uid), 'admin', version)}"}


async def _device_key() -> tuple[str, DeviceAccess, Credential]:
    key = asyncssh.generate_private_key("ssh-ed25519")
    pem = key.export_private_key().decode()
    public = key.export_public_key().decode().strip()
    host = Host(id=uuid.uuid4(), slug=f"keys-{uuid.uuid4().hex[:6]}", display_name="Keys PC", kind="ssh")
    credential = Credential(
        name="Device — keys", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem, "public_key": public, "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        s.add(credential)
        await s.flush()
        access = DeviceAccess(host_id=host.id, system="windows", address="192.0.2.50",
                              account="argyelan", credential_id=credential.id, state="waiting")
        s.add(access)
        await s.commit()
        return pem, access, credential


async def test_no_route_answers_with_the_private_key(client, make_board, make_agent, make_task, monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr(settings, "chat_record_enabled", True)
    uid, auth = await _admin()
    pem, access, credential = await _device_key()
    seed = await _seed(make_board, make_agent, make_task)
    fill = {
        **seed.fill,
        "credential_id": str(credential.id),
        "host_id": str(access.host_id),
        "device_id": str(access.host_id),
        "id": str(access.host_id),
    }
    body_line = pem.splitlines()[1]
    leaked = []
    saw_device = False
    for route in sr.walk(__import__("app.main", fromlist=["app"]).app):
        if route.method in ("WS", "HEAD", "OPTIONS", "ANY"):
            continue
        path = _path_for(route.path, fill)
        kw = {"headers": await _fresh(uid)}
        if route.method in ("POST", "PUT", "PATCH"):
            kw["json"] = {}
        try:
            resp = await client.request(route.method, path, **kw)
            if route.path == "/api/v1/devices" and route.method == "GET" and resp.status_code == 200:
                saw_device = True
            text = resp.text
            if pem in text or body_line in text:
                leaked.append(f"{route.method} {route.path}")
        except Exception as exc:  # noqa: BLE001 - a missing fixture must not hide a leak
            if pem in str(exc) or body_line in str(exc):
                leaked.append(f"{route.method} {route.path}: exception")
    assert saw_device
    assert not leaked, leaked
