"""Device slugs: the door and setup speak the same ASCII form; accents
transliterate, a taken slug gets a number, an existing bad slug is refused."""
from __future__ import annotations

import uuid

import asyncssh
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_device import DeviceAccess
from app.models.credential import Credential
from app.models.host import Host
from app.services import chat_devices
from app.services.encryption import encrypt
from tests.conftest import test_engine

KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def pub(key) -> str:
    return key.export_public_key().decode().strip()


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)


async def admin() -> dict:
    from app.auth import create_access_token
    from app.models.user import User

    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


async def _seed_access(host: Host) -> DeviceAccess:
    credential = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(__import__("json").dumps({
            "private_key_pem": pem(KEY), "public_key": pub(KEY), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(credential)
        await s.flush()
        access = DeviceAccess(host_id=host.id, system="windows", address="192.0.2.70",
                              account="argyelan", credential_id=credential.id, state="waiting")
        s.add(access)
        await s.commit()
        return access


def test_door_and_setup_share_one_pattern():
    from app.egress_proxy.profile import PARAM_VALUE_RE

    assert chat_devices.SLUG_RE is PARAM_VALUE_RE
    for value in ("buero-pc", "BÜRO-PC", "a_b-1", "x" * 64):  # lang-de-ok
        assert chat_devices.valid_slug(value) is bool(PARAM_VALUE_RE.fullmatch(value))


def test_slug_transliterates_accents_and_never_is_empty():
    assert chat_devices.device_slug("Büro PC") == "buero-pc"  # lang-de-ok
    assert chat_devices.device_slug("Café") == "cafe"  # lang-de-ok
    assert chat_devices.device_slug("ÉCOLE") == "ecole"  # lang-de-ok
    assert chat_devices.device_slug("Straße") == "strasse"  # lang-de-ok
    assert chat_devices.device_slug("!!!") != ""
    for name in ("Büro PC", "Café", "!!!", "日本", "a_b-c"):  # lang-de-ok
        slug = chat_devices.device_slug(name)
        assert slug and chat_devices.SLUG_RE.fullmatch(slug)
        assert slug == slug.lower()


async def test_create_generates_ascii_lower_slug_and_numbers_taken(client):
    auth = await admin()
    first = await client.post("/api/v1/devices", headers=auth,
                              json={"name": "Büro PC", "address": "192.0.2.71"})  # lang-de-ok
    assert first.status_code == 200, first.text
    assert first.json()["slug"] == "buero-pc" and first.json()["name"] == "Büro PC"  # lang-de-ok
    second = await client.post("/api/v1/devices", headers=auth,
                               json={"name": "Büro-PC", "address": "192.0.2.72"})  # lang-de-ok
    assert second.status_code == 200, second.text
    assert second.json()["slug"] == "buero-pc-2" and second.json()["name"] == "Büro-PC"  # lang-de-ok
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        hosts = {h.slug: h.display_name for h in (await s.exec(__import__("sqlmodel").select(Host))).all()}
    assert hosts["buero-pc"] == "Büro PC" and hosts["buero-pc-2"] == "Büro-PC"  # lang-de-ok


async def test_existing_bad_slug_is_refused_without_renaming(client):
    auth = await admin()
    host = Host(slug="büro pc", display_name="Büro PC", kind="ssh")  # lang-de-ok
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()
    by_id = await client.post("/api/v1/devices", headers=auth,
                              json={"hostId": str(host.id), "address": "192.0.2.73"})
    assert by_id.status_code == 409 and by_id.json()["detail"]["reason"] == "bad_slug"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Host, host.id)).slug == "büro pc"  # lang-de-ok

    await _seed_access(host)
    setup = await client.post(f"/api/v1/devices/{host.id}/setup", headers=auth)
    assert setup.status_code == 409 and setup.json()["detail"]["reason"] == "bad_slug"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Host, host.id)).slug == "büro pc"  # lang-de-ok


async def test_existing_door_slug_is_accepted_and_not_renamed(client):
    auth = await admin()
    host = Host(slug="Buero-PC", display_name="Büro PC", kind="ssh")  # lang-de-ok
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()
    got = await client.post("/api/v1/devices", headers=auth,
                            json={"hostId": str(host.id), "address": "192.0.2.74"})
    assert got.status_code == 200, got.text
    assert got.json()["slug"] == "Buero-PC"
