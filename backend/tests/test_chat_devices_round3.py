"""Devices part 3, third round: races, removal proof, weak-account script and
the limits around the public report. Red first."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta
from pathlib import Path

import asyncssh
import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.requests import Request

from app.auth import create_access_token
from app.config import settings
from app.device_names import SLUG_RE, device_slug, valid_slug
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.chat_record import Chat
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services import chat_devices, device_exec
from app.services.encryption import encrypt
from app.utils import utcnow
from tests.conftest import test_engine

KEY = asyncssh.generate_private_key("ssh-ed25519")
OTHER_KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def pub(key) -> str:
    return key.export_public_key().decode().strip()


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    from app.routers import chat_devices as router_mod

    router_mod._setup_attempts.clear()


async def _admin() -> dict:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(user.id), 'admin')}"}


async def _host(slug: str | None = None) -> Host:
    host = Host(id=uuid.uuid4(), slug=slug or f"h-{uuid.uuid4().hex[:8]}",
                display_name="PC", kind="ssh", ui_order=0)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()
        return host


async def _chat() -> Chat:
    chat = Chat(id=uuid.uuid4(), title="t", next_seq=1, pinned=False, agent_default=False)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(chat)
        await s.commit()
        return chat


async def _credential(host: Host) -> Credential:
    cred = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem(KEY), "public_key": pub(KEY), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(cred)
        await s.commit()
    return cred


_DEFAULT = object()


async def _access(host: Host, *, state="ready", host_key=_DEFAULT, address="192.0.2.100", **more):
    cred = await _credential(host)
    if host_key is _DEFAULT:
        host_key = pub(OTHER_KEY)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        if state == "removing" and "removing_since" not in more:
            more["removing_since"] = utcnow()
        access = DeviceAccess(host_id=host.id, system="windows", address=address, account="argyelan",
                              credential_id=cred.id, state=state, host_key=host_key, **more)
        s.add(access)
        await s.commit()
        return access, cred


async def _visit(host: Host, chat: Chat | None, *, state="open", **more) -> DeviceVisit:
    now = utcnow()
    fields = {"id": uuid.uuid4(), "host_id": host.id, "host_name": host.slug,
              "state": state, "created_at": now}
    if chat is not None:
        fields["chat_id"] = chat.id
    if state == "open":
        fields.update(span="hour", opened_at=now, until=now + timedelta(hours=1))
    elif state == "ended":
        fields.update(ended_at=now, ended_why="person")
    fields.update(more)
    visit = DeviceVisit(**fields)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(visit)
        await s.commit()
        return visit


async def _run(host: Host, visit: DeviceVisit, *, state="running", holds=None, **more) -> DeviceRun:
    now = utcnow()
    fields = {"id": uuid.uuid4(), "visit_id": visit.id, "host_id": host.id, "limit_s": 600,
              "state": state, "holds": state in ("running", "unknown") if holds is None else holds,
              "holds_until": now + timedelta(minutes=11), "started_at": now}
    if state not in ("running", "unknown"):
        fields["ended_at"] = now
    fields.update(more)
    run = DeviceRun(**fields)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(run)
        await s.commit()
        return run


# ── 1: key + state written in one explicit UPDATE ───────────────────────────


async def test_key_update_writes_state_over_stale_orm_row():
    host = await _host()
    await _access(host, state="waiting", host_key=pub(OTHER_KEY))
    async with AsyncSession(test_engine, expire_on_commit=False) as a:
        stale = await a.get(DeviceAccess, host.id)
        assert stale.state == "waiting"
        async with AsyncSession(test_engine, expire_on_commit=False) as b:
            row = await b.get(DeviceAccess, host.id)
            row.state = "ready"
            await b.commit()
        # a check of the old key set ready; the new key must set waiting, not leave ready
        new_key = pub(KEY)
        assert hasattr(chat_devices, "_write_key_update")
        await chat_devices._write_key_update(a, host.id, new_key, "waiting")
        await a.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == new_key and row.state == "waiting"


async def test_a_late_key_never_takes_a_removal_back():
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY))
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await chat_devices._write_key_update(s, host.id, pub(KEY), "waiting") is False
        await s.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.state == "removing" and row.host_key == pub(OTHER_KEY)


async def test_report_new_key_on_ready_goes_waiting(client):
    host = await _host()
    word = host.id.hex
    await _access(host, state="ready", host_key=pub(OTHER_KEY), address="192.0.2.101",
                  setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                  setup_until=utcnow() + timedelta(minutes=15))

    async def off(_target):
        raise device_exec.Unreachable("off")

    old = device_exec.check
    device_exec.check = off
    try:
        got = await client.post("/api/v1/device-setup/report",
                                json={"word": word, "hostKey": pub(KEY)})
    finally:
        device_exec.check = old
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == pub(KEY) and row.state == "waiting"


async def test_set_host_key_stale_session_writes_state(monkeypatch):
    host = await _host()
    await _access(host, state="waiting", host_key=pub(OTHER_KEY))
    async with AsyncSession(test_engine, expire_on_commit=False) as a:
        assert (await a.get(DeviceAccess, host.id)).state == "waiting"
        await a.commit()  # keep the cached waiting row while closing the transaction
        async with AsyncSession(test_engine, expire_on_commit=False) as b:
            row = await b.get(DeviceAccess, host.id)
            row.state = "ready"
            await b.commit()

        async def off(_target):
            raise device_exec.Unreachable("off")

        monkeypatch.setattr(device_exec, "check", off)
        await chat_devices.set_host_key(a, host.id, pub(KEY), "/x")
        await a.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == pub(KEY) and row.state == "waiting"


async def test_report_stale_session_writes_state(monkeypatch):
    host = await _host()
    word = host.id.hex
    await _access(host, state="waiting", host_key=pub(OTHER_KEY), address="192.0.2.111",
                  setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                  setup_until=utcnow() + timedelta(minutes=15))
    async with AsyncSession(test_engine, expire_on_commit=False) as a:
        assert (await a.get(DeviceAccess, host.id)).state == "waiting"
        await a.commit()
        async with AsyncSession(test_engine, expire_on_commit=False) as b:
            row = await b.get(DeviceAccess, host.id)
            row.state = "ready"
            await b.commit()

        async def off(_target):
            raise device_exec.Unreachable("off")

        monkeypatch.setattr(device_exec, "check", off)
        out = await chat_devices.report_setup(a, word, pub(KEY), "/api/v1/device-setup/report")
        await a.commit()
    assert out["setup"] == "waiting"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == pub(KEY) and row.state == "waiting"


# ── 2: removal script as weak account + proof after done ────────────────────


def test_remove_script_uses_userprofile_and_deletes_all_key_files():
    text = chat_devices._remove_command("argyelan")
    assert "$env:USERPROFILE" in text
    assert "Get-LocalUser" not in text and "ProfileList" not in text and "Get-ItemProperty" not in text
    assert "authorized_keys" not in text or "Remove-Item" in text
    assert "exit 0" in text and "exit 20" in text and "exit 21" in text and "exit 22" in text and "exit 23" in text
    assert "catch { exit 0 }" not in text


async def test_removal_done_verifies_connection_and_only_refused_finishes(monkeypatch):
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY), address="192.0.2.102")
    calls = []

    async def fake_run(_target, _script, _limit, *, started, stop):
        return device_exec.Ended("done", 0, "", False, 0)

    async def fake_check(_target):
        calls.append("check")
        raise device_exec.Unreachable("refused")

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_exec, "check", fake_check)
    assert await chat_devices.removal_round() is False
    assert calls == ["check"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None


async def test_removal_script_nonzero_exit_and_check_ok_stay_removing(monkeypatch):
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY), address="192.0.2.103")
    monkeypatch.setattr(chat_devices.time, "monotonic", lambda: 0.0)

    async def bad_exit(_target, _script, _limit, *, started, stop):
        return device_exec.Ended("done", 7, "", False, 0)

    async def ok(_target):
        return None

    monkeypatch.setattr(device_exec, "run", bad_exit)
    monkeypatch.setattr(device_exec, "check", ok)
    assert await chat_devices.removal_round() is True
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).state == "removing"

    async def good_exit(_target, _script, _limit, *, started, stop):
        return device_exec.Ended("done", 0, "", False, 0)

    monkeypatch.setattr(device_exec, "run", good_exit)
    monkeypatch.setattr(chat_devices.time, "monotonic", lambda: 1000.0)
    assert await chat_devices.removal_round() is True  # check returned ok: still there
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).state == "removing"


# ── 3: whole key file removed; ADR notes what a chat can leave ──────────────


def test_removal_whole_file_and_adr_note():
    text = chat_devices._remove_command("argyelan")
    assert "Get-ChildItem" in text and "Remove-Item" in text
    adr = (Path(__file__).resolve().parents[2] / "docs/decisions/129-devices-a-chat-may-use.md").read_text(encoding="utf-8")
    assert "key of its own" in adr and "access is removed" in adr


# ── 4: absolute powershell, SystemRoot, cmd AutoRun, tasks ──────────────────


def test_device_exec_starts_absolute_windows_powershell():
    shell = device_exec._shells["windows"]
    full = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    assert shell.start.startswith(full + " ")
    assert shell.end(1, 2).startswith(full + " ")
    assert len(shell.start) < device_exec.MAX_COMMAND
    assert len(shell.end(2**31 - 1, 2**63 - 1)) < device_exec.MAX_COMMAND
    starter = (Path(__file__).resolve().parents[1] / "app/device_starters/windows_start.ps1").read_text(encoding="utf-8")
    assert full in starter


def test_setup_block_refuses_wrong_windows_and_cleans_renewal():
    text = chat_devices.setup_command("https://mc.example.test", "A" * 43, pub(KEY))
    assert "SystemRoot" in text and r"'C:\Windows'" in text and "throw" in text
    assert "Command Processor" in text
    assert "Get-ScheduledTask" in text and "Unregister-ScheduledTask" in text
    assert "NTUSER.DAT" in text and "reg.exe load" in text and "reg.exe unload" in text


# ── 5: guard pattern stays inside egress_proxy ──────────────────────────────


def test_device_names_imports_pattern_from_guard():
    from app.egress_proxy.profile import PARAM_VALUE_RE
    assert chat_devices.SLUG_RE is PARAM_VALUE_RE
    assert app_names_slug_is_guard()


def app_names_slug_is_guard() -> bool:
    import app.device_names as names
    from app.egress_proxy.profile import PARAM_VALUE_RE
    return names.SLUG_RE is PARAM_VALUE_RE


# ── 6: held run blocks final removal, log once ──────────────────────────────


async def test_removal_waits_for_held_run_and_logs_once(caplog, monkeypatch):
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY), address="192.0.2.104")
    chat = await _chat()
    visit = await _visit(host, chat)
    run = await _run(host, visit, state="unknown", holds=True)

    async def done(_target, _script, _limit, *, started, stop):
        return device_exec.Ended("done", 0, "", False, 0)

    async def refused(_target):
        raise device_exec.Unreachable("refused")

    monkeypatch.setattr(device_exec, "run", done)
    monkeypatch.setattr(device_exec, "check", refused)
    monkeypatch.setattr(chat_devices.time, "monotonic", lambda: 0.0)
    with caplog.at_level("INFO", logger="mc.chat_devices"):
        import sys
        import types as _types
        fake = _types.ModuleType("app.services.chat_devices_state")
        async def changed(_s, _c): return None
        fake.changed = changed
        monkeypatch.setitem(sys.modules, "app.services.chat_devices_state", fake)
        await chat_devices.removal_round()
        await chat_devices.removal_round()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(DeviceAccess, host.id)).state == "removing"
    msgs = [r.message for r in caplog.records if "hold" in r.message.lower() or "hold" in str(r.args).lower()]
    assert len(msgs) == 1, msgs

    monkeypatch.setattr(chat_devices.time, "monotonic", lambda: 1000.0)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        r = await s.get(DeviceRun, run.id)
        r.holds = False
        await s.commit()
    assert await chat_devices.removal_round() is False
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None


async def test_forget_ignores_held_run(client):
    auth = await _admin()
    host = await _host()
    await _access(host, state="ready", host_key=pub(OTHER_KEY))
    visit = await _visit(host, None)
    await _run(host, visit, state="unknown", holds=True)
    got = await client.delete(f"/api/v1/devices/{host.id}?forget=true", headers=auth)
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None


# ── 7: removing edge cases ──────────────────────────────────────────────────


async def test_removing_without_host_key_or_word_finishes_at_once(monkeypatch):
    host = await _host()
    await _access(host, state="removing", host_key=None)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        # ensure no word
        a = await s.get(DeviceAccess, host.id)
        assert a.setup_hash is None
        await s.commit()

    async def must_not_run(*_a, **_k):
        raise AssertionError("contacted device")

    monkeypatch.setattr(device_exec, "run", must_not_run)
    assert await chat_devices.removal_round() is False
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None


async def test_delete_waiting_without_key_or_word_finishes_at_once(client):
    auth = await _admin()
    host = await _host()
    await _access(host, state="waiting", host_key=None)
    got = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await s.get(DeviceAccess, host.id) is None
        assert (await s.get(Host, host.id)).devices_hidden is True


async def test_removing_refuses_setup_and_host_key_with_not_ready(client):
    auth = await _admin()
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY), address="192.0.2.105")
    from app.routers import nodes

    old = nodes.install_base_urls
    nodes.install_base_urls = lambda: [{"label": "LAN", "url": "https://192.0.2.10"}]
    try:
        setup = await client.post(f"/api/v1/devices/{host.id}/setup", headers=auth)
        key = await client.put(f"/api/v1/devices/{host.id}/host-key", headers=auth,
                               json={"line": pub(KEY)})
    finally:
        nodes.install_base_urls = old
    assert setup.status_code == 409 and setup.json()["detail"]["reason"] == "not_ready"
    assert key.status_code == 409 and key.json()["detail"]["reason"] == "not_ready"


def test_setup_block_group_firewall_and_4xx_messages():
    text = chat_devices.setup_command("https://mc.example.test", "A" * 43, pub(KEY))
    assert "Get-LocalGroupMember -SID $gid -ErrorAction Stop" in text
    assert "-Profile Private,Domain" in text
    assert "Get-NetConnectionProfile" in text and "Public" in text
    assert "too old" in text and "new one" in text


# ── 8: missing tests (masked/failed run/round off) ──────────────────────────


async def test_check_result_is_discarded_when_credential_changes(client, monkeypatch):
    auth = await _admin()
    host = await _host()
    access, cred = await _access(host, state="waiting", host_key=pub(OTHER_KEY), address="192.0.2.106")

    async def check(_target):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            c = await s.get(Credential, cred.id)
            c.encrypted_data = encrypt(json.dumps({"private_key_pem": pem(KEY),
                                                    "public_key": pub(KEY), "username": "argyelan"}))
            await s.commit()

    monkeypatch.setattr(device_exec, "check", check)
    got = await client.post(f"/api/v1/devices/{host.id}/check", headers=auth)
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.state == "waiting" and row.check_result is None and row.checked_at is None


async def test_check_result_is_discarded_when_state_changes(client, monkeypatch):
    auth = await _admin()
    host = await _host()
    await _access(host, state="waiting", host_key=pub(OTHER_KEY), address="192.0.2.107")

    async def check(_target):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            row = await s.get(DeviceAccess, host.id)
            row.state = "ready"
            await s.commit()

    monkeypatch.setattr(device_exec, "check", check)
    got = await client.post(f"/api/v1/devices/{host.id}/check", headers=auth)
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.state == "ready" and row.check_result is None and row.checked_at is None


async def test_word_after_delete_is_invalid(client):
    auth = await _admin()
    host = await _host()
    word = host.id.hex
    await _access(host, state="waiting", host_key=pub(OTHER_KEY), address="192.0.2.108",
                  setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                  setup_until=utcnow() + timedelta(minutes=15))
    deleted = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert deleted.status_code == 200
    got = await client.post("/api/v1/device-setup/report", json={"word": word, "hostKey": pub(KEY)})
    assert got.status_code == 404 and got.json()["detail"]["reason"] == "setup_word_invalid"


async def test_round_does_not_run_with_switch_off(monkeypatch):
    from app.config import settings
    host = await _host()
    await _access(host, state="removing", host_key=pub(OTHER_KEY), address="192.0.2.109")

    async def must_not_run(*_a, **_k):
        raise AssertionError("removal round ran with switch off")

    monkeypatch.setattr(settings, "chat_devices", False)
    monkeypatch.setattr(device_exec, "run", must_not_run)
    assert await chat_devices.removal_round() is False


async def test_visit_command_and_run_output_are_masked(client):
    auth = await _admin()
    host = await _host()
    await _access(host, state="ready")
    chat = await _chat()
    secret = "hunter2-super-secret"
    visit = await _visit(host, chat, state="ended", command=f"echo token={secret}")
    await _run(host, visit, state="ok", command=f"echo token={secret}", output=f"token={secret}\n", masked=0)
    got = await client.get(f"/api/v1/devices/{host.id}/visits", headers=auth)
    doc = got.json()
    assert secret not in got.text
    assert "<redacted>" in doc["visits"][0]["command"]
    assert "<redacted>" in doc["visits"][0]["runs"][0]["output"]
    assert doc["visits"][0]["runs"][0]["command"] == "echo token=<redacted>"


# ── 9: report word/timeout and credentials delete error ─────────────────────


async def test_surrogate_word_is_404_and_counted(client):
    from app.routers import chat_devices as router_mod
    body = b'{"word":"\\ud800","hostKey":"ssh-ed25519 AAAA"}'
    got = await client.post("/api/v1/device-setup/report", content=body,
                            headers={"content-type": "application/json"})
    assert got.status_code == 404 and got.json()["detail"]["reason"] == "setup_word_invalid"
    assert sum(len(v) for v in router_mod._setup_attempts.values()) == 1


async def test_dripping_report_body_times_out(monkeypatch):
    from app.routers import chat_devices as router_mod
    monkeypatch.setattr(router_mod, "REPORT_READ_S", 0.05)

    async def receive():
        await asyncio.sleep(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/v1/device-setup/report",
             "headers": [], "query_string": b"", "client": ("127.0.0.1", 1),
             "server": ("test", 80), "scheme": "http", "root_path": "", "http_version": "1.1"}
    req = Request(scope, receive)
    with pytest.raises(HTTPException) as exc:
        await router_mod.report_setup(req, session=None)
    assert exc.value.status_code == 408


async def test_credentials_delete_other_integrity_error_raises(client):
    from app.models.credential import Credential
    from app.routers import credentials as cred_router

    cred = Credential(name="c", credential_type="login", encrypted_data="x")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(cred)
        await s.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        real = s.commit
        async def boom():
            raise IntegrityError("stmt", {}, Exception("other"))
        s.commit = boom
        with pytest.raises(IntegrityError):
            await cred_router.delete_credential(cred.id, session=s, current_user=None)
        s.commit = real
