"""Devices part 3, second round: the rules no test saw before (red first)."""
from __future__ import annotations

import json
import sys
import types
import uuid
from datetime import timedelta

import asyncssh
import pytest
from fastapi import HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from starlette.requests import Request

from app.auth import create_access_token, generate_agent_token
from app.config import settings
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


_DEFAULT = object()


async def _access(host: Host, *, state="ready", host_key=_DEFAULT, address="192.0.2.80", **more):
    credential = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem(KEY), "public_key": pub(KEY), "username": "argyelan",
        })),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(credential)
        await s.flush()
        if state == "removing" and "removing_since" not in more:
            more["removing_since"] = utcnow()
        access = DeviceAccess(host_id=host.id, system="windows", address=address, account="argyelan",
                              credential_id=credential.id, state=state,
                              host_key=(pub(OTHER_KEY) if host_key is _DEFAULT else host_key), **more)
        s.add(access)
        await s.commit()
        return access, credential


async def _visit(host: Host, chat: Chat, *, state="open", **more) -> DeviceVisit:
    now = utcnow()
    fields = {"id": uuid.uuid4(), "host_id": host.id, "host_name": host.slug, "chat_id": chat.id,
              "state": state, "created_at": now, "chat_title": chat.title}
    if state == "open":
        fields.update(span="hour", opened_at=now, until=now + timedelta(hours=1))
    elif state == "asked":
        fields.update(wants="access", asked_at=now, ask_until=now + timedelta(hours=24))
    else:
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


def _fake_changed(monkeypatch):
    calls = []

    async def changed(session, chat_id):
        calls.append((chat_id, session.in_transaction()))

    mod = types.ModuleType("app.services.chat_devices_state")
    mod.changed = changed
    monkeypatch.setitem(sys.modules, "app.services.chat_devices_state", mod)
    import app.services as services_pkg
    monkeypatch.setattr(services_pkg, "chat_devices_state", mod, raising=False)
    return calls


# ── 1-5: the PowerShell block ───────────────────────────────────────────────


def test_setup_block_cmdlets_and_security_rules():
    text = chat_devices.setup_command("https://mc.example.test", "A" * 43, pub(KEY))
    assert "Set-LocalUser -Name $name -Password $pw -Description $tag -PasswordNeverExpires $true -UserMayChangePassword $false" in text
    assert "-UserMayNotChangePassword" in text  # New-LocalUser switch remains
    assert "New-LocalUser -Name $name -Password $pw -Description $tag -UserMayNotChangePassword -PasswordNeverExpires" in text
    # no exit in a pasted block
    assert not __import__("re").search(r"\bexit\b", text)
    # person reads Argyelan, tag stays
    assert "Argyelan MC device access" in text
    assert "MC could not be reached" not in text and "MC has the host key" not in text
    assert "Argyelan has the host key" in text and "Argyelan could not be reached" in text
    assert "that MC does not manage" not in text
    # renewal: disable, stop processes, reparse refusal, delete/write, no /T, /L, groups, enable last
    assert "Disable-LocalUser -Name $name" in text
    assert "Stop-Process" in text and "Win32_Process" in text
    assert "ReparsePoint" in text and "reparse point" in text
    assert "[IO.File]::WriteAllText" in text
    assert "Remove-Item -LiteralPath $keys" in text
    assert "/T" not in text and "/L" in text
    assert "Get-LocalGroup" in text and "S-1-5-32-545" in text
    assert "Enable-LocalUser -Name $name" in text
    assert text.count("if ((Reparse $folder)") == 2
    first_check = text.index("if ((Reparse $folder)")
    assert text.index("Disable-LocalUser") < first_check < text.index("Get-WindowsCapability")
    assert text.index("Remove-Item -LiteralPath $keys") < text.index("[IO.File]::WriteAllText") < text.index("Enable-LocalUser") < text.index("Invoke-WebRequest")
    # ssh-keygen both places; 10 s wait
    assert "(Join-Path $env:SystemRoot 'System32\\OpenSSH\\ssh-keygen.exe')" in text
    assert "(Join-Path $env:ProgramFiles 'OpenSSH\\ssh-keygen.exe')" in text
    assert "AddSeconds(10)" in text and "Start-Sleep" in text


# ── 6-7: changed() and unknown holds ────────────────────────────────────────


async def test_end_use_unknown_holds_and_notifies_sorted(monkeypatch):
    calls = _fake_changed(monkeypatch)
    host = await _host()
    chat_a = await _chat()
    chat_b = await _chat()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await _access(host, state="ready")
        v_open = await _visit(host, chat_a, state="open")
        v_ask = await _visit(host, chat_b, state="asked")
        run = await _run(host, v_open, state="running")
        await s.get(DeviceAccess, host.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await chat_devices.end_use(s, host.id, "locked")
        assert [c[0] for c in calls] == sorted([chat_a.id, chat_b.id])
        assert all(flag for _cid, flag in calls)
        await s.commit()
        r = await s.get(DeviceRun, run.id)
        assert r.state == "unknown" and r.holds is True
        assert r.stop_asked_at is not None and r.ended_at is None
        assert (await s.get(DeviceVisit, v_open.id)).ended_why == "locked"
        assert (await s.get(DeviceVisit, v_ask.id)).ended_why == "locked"


async def test_settle_notifies_changed_chats_before_commit(monkeypatch):
    calls = _fake_changed(monkeypatch)
    host = await _host()
    chat = await _chat()
    access, _cred = await _access(host, state="ready")
    visit = await _visit(host, chat, state="open")
    run = await _run(host, visit, state="unknown", holds=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await chat_devices.settle_device(s, host.id)
        assert [(c[0], c[1]) for c in calls] == [(chat.id, True)]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        r = await s.get(DeviceRun, run.id)
        assert r.holds is False and r.state == "unknown"


async def test_changed_really_reaches_chat_state_revision():
    host = await _host()
    chat = await _chat()
    await _access(host, state="ready")
    visit = await _visit(host, chat, state="open")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await chat_devices.end_use(s, host.id, "locked")
        await s.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Chat, chat.id)
    assert row.state_rev is not None
    assert visit.id


# ── 8: conditional check result writes ──────────────────────────────────────


async def test_check_race_discards_stale_result(client, monkeypatch):
    auth = await _admin()
    host = await _host()
    await _access(host, state="waiting", host_key=pub(OTHER_KEY), address="192.0.2.81")

    async def check(_target):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            row = await s.get(DeviceAccess, host.id)
            row.host_key = pub(KEY)
            await s.commit()

    monkeypatch.setattr(device_exec, "check", check)
    got = await client.post(f"/api/v1/devices/{host.id}/check", headers=auth)
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.host_key == pub(KEY)
    assert row.state == "waiting" and row.check_result is None and row.checked_at is None


async def test_set_host_key_race_discards_stale_result(client, monkeypatch):
    auth = await _admin()
    host = await _host()
    await _access(host, state="ready", host_key=pub(OTHER_KEY), address="192.0.2.82")

    async def check(_target):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            row = await s.get(DeviceAccess, host.id)
            row.host_key = pub(KEY)
            await s.commit()

    monkeypatch.setattr(device_exec, "check", check)
    got = await client.put(f"/api/v1/devices/{host.id}/host-key", headers=auth,
                           json={"line": pub(asyncssh.generate_private_key("ssh-ed25519"))})
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
        assert row.host_key == pub(KEY)
        assert row.state == "waiting" and row.check_result is None and row.checked_at is None


async def test_report_race_discards_stale_result(client, monkeypatch):
    from app.models.chat_device import DeviceAccess
    import hashlib

    host = await _host()
    word = host.id.hex
    access, _cred = await _access(host, state="waiting", host_key=None, address="192.0.2.83",
                                  setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                                  setup_until=utcnow() + timedelta(minutes=15))

    async def check(_target):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            row = await s.get(DeviceAccess, host.id)
            row.address = "192.0.2.84"
            await s.commit()

    monkeypatch.setattr(device_exec, "check", check)
    got = await client.post("/api/v1/device-setup/report",
                            json={"word": word, "hostKey": pub(KEY)})
    assert got.status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(DeviceAccess, host.id)
    assert row.address == "192.0.2.84" and row.state == "waiting" and row.check_result is None


# ── 9-10: report body, shape, attempts ──────────────────────────────────────


async def test_report_refuses_by_content_length_before_reading():
    from app.routers import chat_devices as router_mod
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        raise AssertionError("body read despite Content-Length")

    scope = {"type": "http", "method": "POST", "path": "/api/v1/device-setup/report",
             "headers": [(b"content-length", b"5000")], "query_string": b"",
             "client": ("127.0.0.1", 1234), "server": ("test", 80), "scheme": "http",
             "root_path": "", "http_version": "1.1"}
    req = Request(scope, receive)
    with pytest.raises(HTTPException) as exc:
        await router_mod.report_setup(req, session=None)
    assert exc.value.status_code == 413 and calls == 0


async def test_report_stream_is_limited_to_4kb():
    from app.routers import chat_devices as router_mod
    chunks = [b"x" * 3000, b"y" * 2000]
    state = {"i": 0, "reads": 0}

    async def receive():
        state["reads"] += 1
        i = state["i"]
        state["i"] += 1
        if i < len(chunks):
            return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/v1/device-setup/report",
             "headers": [], "query_string": b"", "client": ("127.0.0.1", 1234),
             "server": ("test", 80), "scheme": "http", "root_path": "", "http_version": "1.1"}
    req = Request(scope, receive)
    with pytest.raises(HTTPException) as exc:
        await router_mod.report_setup(req, session=None)
    assert exc.value.status_code == 413 and state["reads"] <= 2


async def test_report_on_ly_host_key_and_ok_shape(client, monkeypatch):
    import hashlib
    host = await _host()
    word = host.id.hex
    await _access(host, state="waiting", host_key=None, address="192.0.2.85",
                  setup_hash=hashlib.sha256(word.encode()).hexdigest(),
                  setup_until=utcnow() + timedelta(minutes=15))

    async def ok(_target):
        return None

    monkeypatch.setattr(device_exec, "check", ok)
    wrong = await client.post("/api/v1/device-setup/report",
                              json={"word": word, "host_key": pub(KEY)})
    assert wrong.status_code == 422 and wrong.json()["detail"]["reason"] == "bad_host_key"

    host2 = await _host()
    word2 = host2.id.hex
    await _access(host2, state="waiting", host_key=None, address="192.0.2.86",
                  setup_hash=hashlib.sha256(word2.encode()).hexdigest(),
                  setup_until=utcnow() + timedelta(minutes=15))
    got = await client.post("/api/v1/device-setup/report", json={"word": word2, "hostKey": pub(KEY)})
    assert got.status_code == 200, got.text
    assert set(got.json()) == {"ok", "setup", "reach"} and got.json()["ok"] is True


async def test_admin_look_does_not_clear_failed_report_attempts(client):
    auth = await _admin()
    for _ in range(5):
        r = await client.post("/api/v1/device-setup/report", json={"word": "bad", "hostKey": "x"})
        assert r.status_code == 404
    assert (await client.get("/api/v1/devices", headers=auth)).status_code == 200
    blocked = await client.post("/api/v1/device-setup/report", json={"word": "bad", "hostKey": "x"})
    assert blocked.status_code == 429


async def test_delete_host_real_integrity_error_keeps_id_after_rollback(tmp_path, monkeypatch):
    import json as _json
    from types import SimpleNamespace

    from fastapi import HTTPException
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlmodel import SQLModel

    import app.models  # noqa: F401
    from app.models.chat_device import DeviceAccess as _DA
    from app.routers import hosts as hosts_router
    from app.services import runtime_membership

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hostdelete.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi, _record):
        cur = dbapi.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    host = Host(id=uuid.uuid4(), slug="del-real", display_name="Delete PC", kind="local")
    async with AsyncSession(engine, expire_on_commit=False) as s:
        s.add(host)
        await s.commit()

    async def creates_access_after_check(_session, host_id):
        async with AsyncSession(engine, expire_on_commit=False) as other:
            cred = Credential(id=uuid.uuid4(), name="race", credential_type="ssh_key", encrypted_data="x")
            other.add(cred)
            await other.flush()
            other.add(_DA(host_id=host_id, system="windows", address="192.0.2.251",
                          account="argyelan", credential_id=cred.id, state="waiting"))
            await other.commit()
        return []

    monkeypatch.setattr(runtime_membership, "worker_of_runtimes", creates_access_after_check)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        with pytest.raises(HTTPException) as exc:
            await hosts_router.delete_host(str(host.id), session=s,
                                           current_user=SimpleNamespace(id=uuid.uuid4()))
    assert exc.value.status_code == 409
    assert exc.value.detail == {"reason": "device_access_first", "name": "Delete PC"}
    async with AsyncSession(engine, expire_on_commit=False) as s:
        assert await s.get(Host, host.id) is not None
        assert (await s.exec(select(_DA).where(_DA.host_id == host.id))).first() is not None
    await engine.dispose()


# ── 12: removal scheduling ──────────────────────────────────────────────────


async def test_delete_wakes_removal_loop(client, monkeypatch):
    assert getattr(chat_devices, "REMOVAL_IDLE_S", None) == 300.0
    auth = await _admin()
    host = await _host()
    await _access(host, state="ready", host_key=pub(OTHER_KEY))
    called = []
    monkeypatch.setattr(chat_devices, "wake_removal", lambda: called.append(True), raising=False)
    got = await client.delete(f"/api/v1/devices/{host.id}", headers=auth)
    assert got.status_code == 200 and called == [True]


async def test_removal_wait_is_per_device(client, monkeypatch):
    auth = await _admin()
    clock = [0.0]
    monkeypatch.setattr(chat_devices, "time", types.SimpleNamespace(monotonic=lambda: clock[0]), raising=False)

    async def seed(slug, address):
        host = await _host(slug=slug)
        access, cred = await _access(host, state="removing",
                                     host_key=pub(asyncssh.generate_private_key("ssh-ed25519")),
                                     address=address)
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            a = await s.get(DeviceAccess, host.id)
            a.removing_since = utcnow()
            await s.commit()
        return host, access

    a, _ = await seed("rem-a", "192.0.2.90")
    b, _ = await seed("rem-b", "192.0.2.91")
    attempts = {"192.0.2.90": 0, "192.0.2.91": 0, "192.0.2.92": 0}

    async def fake_run(target, script, limit, *, started, stop):
        attempts[target.address] += 1
        if target.address == "192.0.2.90":
            raise device_exec.Unreachable("off")
        return device_exec.Ended("done", 0, "", False, 0)

    async def still_let_in(_target):
        return None

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_exec, "check", still_let_in)
    assert await chat_devices.removal_round() is True
    assert attempts == {"192.0.2.90": 1, "192.0.2.91": 1, "192.0.2.92": 0}
    c, _ = await seed("rem-c", "192.0.2.92")
    clock[0] = 0.1
    assert await chat_devices.removal_round() is True
    assert attempts == {"192.0.2.90": 1, "192.0.2.91": 1, "192.0.2.92": 1}


# ── 13: serialization ───────────────────────────────────────────────────────


async def test_visits_and_runs_have_contract_shape(client):
    auth = await _admin()
    host = await _host()
    await _access(host, state="ready")
    chat = await _chat()
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="U", role="admin", is_active=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(user)
        await s.flush()
        visit = await _visit(host, chat, state="ended", opened_by=user.id)
        run = await _run(host, visit, state="ok", ended_at=utcnow(), reason=None, exit_code=0,
                         output="hello", output_cut=False, masked=0)
        await s.commit()
    got = await client.get(f"/api/v1/devices/{host.id}/visits", headers=auth)
    doc = got.json()
    assert got.status_code == 200
    v = doc["visits"][0]
    assert "openedBy" not in v
    r = v["runs"][0]
    assert set(r) == {"id", "device", "state", "reason", "exitCode", "seconds", "output", "cut", "masked",
                      "command", "startedAt"}
    assert r["startedAt"]
    assert r["device"] == host.slug and r["output"] == "hello" and r["cut"] is False
