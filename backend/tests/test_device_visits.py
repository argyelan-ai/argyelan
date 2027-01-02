"""Visits, windows, runs and their ends (docs/specs/chat-devices.md).

Fake ``device_exec`` for the rules; the SSH stand-in in ``test_device_visits_exec``
for two whole ways. No test waits for real seconds or opens 192.0.2.x.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import asyncssh
import pytest
from sqlalchemy import delete, update
from sqlmodel import select

from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSentMessage
from app.models.credential import Credential
from app.models.host import Host
from app.models.user import User
from app.services import chat_devices, chat_devices_state, chat_record, device_exec, device_visits, place_control, places
from sqlmodel.ext.asyncio.session import AsyncSession
from app.services.device_exec import Ended, Target
from app.services.encryption import encrypt
from app.utils import ensure_aware, utcnow
from tests.conftest import test_engine

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
KEY, OTHER_KEY = (asyncssh.generate_private_key("ssh-ed25519") for _ in range(2))


def pem(key) -> str:
    return key.export_private_key().decode()


def public(key) -> str:
    return key.export_public_key().decode().strip()


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(device_visits, "utcnow", lambda: NOW)


def _s():
    return device_visits.database.async_session_maker()


async def _user() -> User:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@mc.local", name="A", role="admin")
    async with _s() as s:
        s.add(user)
        await s.commit()
    return user


async def _chat(owner: User | None = None) -> Chat:
    chat = Chat(id=uuid.uuid4(), title="t", next_seq=1, pinned=False, agent_default=False,
                owner_user_id=owner.id if owner else None, place_id=uuid.uuid4() if owner else None)
    async with _s() as s:
        s.add(chat)
        await s.commit()
    return chat


async def _host(slug: str = "pc") -> Host:
    host = Host(id=uuid.uuid4(), slug=slug, display_name=slug, kind="ssh", ui_order=0)
    async with _s() as s:
        s.add(host)
        await s.commit()
    return host


async def _access(host: Host, *, state="ready", host_key=None, **more) -> DeviceAccess:
    cred = Credential(
        name=f"Device {host.slug}", credential_type="ssh_key",
        encrypted_data=encrypt(json.dumps({
            "private_key_pem": pem(KEY), "public_key": public(KEY), "username": "argyelan",
        })),
    )
    async with _s() as s:
        s.add(cred)
        await s.flush()
        access = DeviceAccess(
            host_id=host.id, system="windows",
            address=more.pop("address", f"{host.slug}-{host.id.hex[:6]}.example"),
            account="argyelan", credential_id=cred.id, state=state,
            host_key=public(asyncssh.generate_private_key("ssh-ed25519")) if host_key is None else host_key, **more,
        )
        s.add(access)
        await s.commit()
        return access


async def _open(chat: Chat, host: Host, *, until: datetime | None = None, **more) -> DeviceVisit:
    visit = DeviceVisit(
        id=more.pop("id", uuid.uuid4()), host_id=host.id, host_name=host.slug, chat_id=chat.id,
        chat_title=chat.title, state="open", wants="access", span="hour",
        opened_at=more.pop("opened_at", NOW),
        until=NOW + timedelta(hours=1) if until is None else until,
        created_at=more.pop("created_at", NOW), **more,
    )
    async with _s() as s:
        s.add(visit)
        await s.commit()
        return visit


async def _ask(chat: Chat, host: Host, *, until: datetime | None = None, **more) -> DeviceVisit:
    visit = DeviceVisit(
        id=more.pop("id", uuid.uuid4()), host_id=host.id, host_name=host.slug, chat_id=chat.id,
        chat_title=chat.title, state="asked", wants=more.pop("wants", "access"), why="why",
        command="cmd", asked_at=NOW,
        ask_until=NOW + timedelta(hours=24) if until is None else until,
        created_at=more.pop("created_at", NOW), **more,
    )
    async with _s() as s:
        s.add(visit)
        await s.commit()
        return visit


async def _run_row(host: Host, visit: DeviceVisit, *, state="running", **more) -> DeviceRun:
    row = DeviceRun(
        id=more.pop("id", uuid.uuid4()), visit_id=visit.id, host_id=host.id, limit_s=600,
        state=state, holds=more.pop("holds", state in ("running", "unknown")),
        holds_until=more.pop("holds_until", NOW + timedelta(minutes=11)),
        started_at=NOW, created_at=more.pop("created_at", NOW), **more,
    )
    async with _s() as s:
        s.add(row)
        await s.commit()
        return row


async def _row(model, ident):
    async with _s() as s:
        return await s.get(model, ident)


async def _set_changed(monkeypatch):
    calls = []

    async def fake(session, chat_id):
        calls.append((chat_id, session.in_transaction()))

    monkeypatch.setattr(chat_devices_state, "changed", fake)
    return calls


# ── refusals: exact order ───────────────────────────────────────────────────


async def test_refusals_follow_the_contract_order(monkeypatch):
    chat = await _chat()
    host = await _host()
    access = await _access(host)
    monkeypatch.setattr(settings, "chat_devices", False)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, "nope", host.slug, "w", "Get-Date")
    assert exc.value.reason == "bad_request"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w" * 201, "Get-Date")
    assert exc.value.reason == "too_long"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date")
    assert exc.value.reason == "devices_off"
    monkeypatch.setattr(settings, "chat_devices", True)

    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), "nope", "w", "Get-Date")
    assert exc.value.reason == "device_unknown"

    access.state, access.locked = "waiting", True
    async with _s() as s:
        s.add(access)
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date <redacted>")
    assert exc.value.reason == "not_ready"
    access.state, access.locked = "ready", True
    async with _s() as s:
        s.add(access)
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date <redacted>")
    assert exc.value.reason == "locked"
    access.locked = False
    async with _s() as s:
        s.add(access)
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date <REDACTED>")
    assert exc.value.reason == "has_redaction"


async def test_no_key_comes_before_locked():
    chat = await _chat()
    host = await _host()
    access = await _access(host, locked=True)
    async with _s() as s:
        cred = await s.get(Credential, access.credential_id)
        cred.encrypted_data = "not a token"
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date")
    assert exc.value.reason == "no_key"


async def test_not_ready_comes_before_no_key():
    chat = await _chat()
    host = await _host()
    access = await _access(host, state="waiting", locked=True)
    async with _s() as s:
        cred = await s.get(Credential, access.credential_id)
        cred.encrypted_data = "not a token"
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "Get-Date")
    assert exc.value.reason == "not_ready"


async def test_a_no_to_more_does_not_stop_a_run_in_the_still_open_window(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    ask = await _ask(chat, host, wants="more")
    await device_visits.decline(chat, host.slug, ask.id)

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(701, 702)
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert out["state"] == "ok"


async def _allow(*args, **more):
    """A yes, and what follows it in the background."""
    out = await device_visits.allow(*args, **more)
    while device_visits._background:
        await asyncio.gather(*device_visits._background, return_exceptions=True)
    return out


async def test_after_a_person_ends_the_window_the_chat_is_declined():
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    await device_visits.end(chat, host.slug)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert exc.value.reason == "declined"


# ── asks and windows ────────────────────────────────────────────────────────


async def test_no_window_files_masked_ask_and_an_open_ask_never_changes():
    chat = await _chat()
    host = await _host()
    await _access(host)
    secret = "token=" + "SUPERSECRET" + "123456"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug,
                                       f"read {secret}", f"echo {secret}")
    assert exc.value.reason == "asked"
    async with _s() as s:
        rows = list((await s.exec(select(DeviceVisit))).all())
        runs = list((await s.exec(select(DeviceRun))).all())
    assert len(rows) == 1 and rows[0].state == "asked" and rows[0].wants == "access"
    assert secret not in (rows[0].why or "") and "<redacted>" in (rows[0].why or "")
    assert secret not in (rows[0].command or "") and "<redacted>" in (rows[0].command or "")
    assert runs == []
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "another", "another")
    assert exc.value.reason == "asked"
    async with _s() as s:
        one = (await s.exec(select(DeviceVisit))).all()
    assert len(one) == 1 and one[0].why == rows[0].why and one[0].command == rows[0].command


async def test_time_over_files_an_ask_for_more_and_lapses_the_window():
    chat = await _chat()
    host = await _host()
    await _access(host)
    old = await _open(chat, host, until=NOW - timedelta(minutes=1))
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "again", "dir")
    assert exc.value.reason == "window_over" and exc.value.more == {"asked": True}
    row = await _row(DeviceVisit, old.id)
    assert row.state == "lapsed" and row.ended_why == "time"
    async with _s() as s:
        ask = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "asked"))).one()
    assert ask.wants == "more"


async def test_declined_until_a_person_writes_and_by_mc_does_not_count():
    owner = await _user()
    chat = await _chat(owner)
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    await device_visits.decline(chat, host.slug, ask.id)
    assert (await _row(DeviceVisit, ask.id)).state == "declined"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "now", "dir")
    assert exc.value.reason == "declined"

    async with _s() as s:
        s.add(ChatSentMessage(chat_id=chat.id, message_id="mc", text="go on", origin="operator",
                              by_mc=True, accepted_at=NOW + timedelta(seconds=1),
                              asked_at=NOW + timedelta(seconds=1)))
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "now", "dir")
    assert exc.value.reason == "declined"

    async with _s() as s:
        s.add(ChatSentMessage(chat_id=chat.id, message_id="p", text="yes", origin="operator",
                              by_mc=False, accepted_at=NOW + timedelta(seconds=2),
                              asked_at=NOW + timedelta(seconds=2)))
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "now", "dir")
    assert exc.value.reason == "asked"


async def test_a_person_window_lifts_the_no_and_a_person_end_sets_it():
    chat = await _chat()
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    await device_visits.decline(chat, host.slug, ask.id)
    window = await _open(chat, host)
    await device_visits.end(chat, host.slug)
    assert (await _row(DeviceVisit, window.id)).ended_why == "person"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert exc.value.reason == "declined"
    # A window the person opens lifts the no.
    await _allow(chat, host.slug, uuid.uuid4(), "hour", "UTC")
    async with _s() as s:
        for v in (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "open"))).all():
            v.until = NOW - timedelta(minutes=1)
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "again", "dir")
    assert exc.value.reason == "window_over"


# ── allow / decline / end ───────────────────────────────────────────────────


async def test_allow_ask_becomes_a_window_and_unknown_id_ends_the_ask():
    chat = await _chat()
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    await _allow(chat, host.slug, ask.id, "hour", "UTC")
    row = await _row(DeviceVisit, ask.id)
    assert row.state == "open" and ensure_aware(row.until) == NOW + timedelta(hours=1)
    await device_visits.end(chat, host.slug)
    ask2 = await _ask(chat, host)
    new_id = uuid.uuid4()
    await _allow(chat, host.slug, new_id, "hour", "UTC")
    assert (await _row(DeviceVisit, ask2.id)).state == "ended"
    assert (await _row(DeviceVisit, ask2.id)).ended_why == "person"
    assert (await _row(DeviceVisit, new_id)).state == "open"
    assert (await _row(DeviceVisit, ask.id)).ended_why == "person"


async def test_old_id_and_new_id_while_a_window_is_open_are_visit_over():
    chat = await _chat()
    host = await _host()
    await _access(host)
    old = await _open(chat, host, until=NOW - timedelta(seconds=1))
    with pytest.raises(device_visits.Refused) as exc:
        await _allow(chat, host.slug, old.id, "hour", "UTC")
    assert exc.value.reason == "visit_over"
    async with _s() as s:
        r = await s.get(DeviceVisit, old.id)
        r.state, r.ended_at, r.ended_why = "lapsed", NOW, "time"
        await s.commit()
    live = await _open(chat, host)
    with pytest.raises(device_visits.Refused) as exc:
        await _allow(chat, host.slug, uuid.uuid4(), "hour", "UTC")
    assert exc.value.reason == "visit_over"


async def test_expired_window_is_closed_before_a_new_one_opens():
    chat = await _chat()
    host = await _host()
    await _access(host)
    old = await _open(chat, host, until=NOW - timedelta(seconds=1))
    new = uuid.uuid4()
    await _allow(chat, host.slug, new, "hour", "UTC")
    assert (await _row(DeviceVisit, old.id)).state == "lapsed"
    assert (await _row(DeviceVisit, new)).state == "open"


async def test_more_lengthens_the_open_window_and_never_shortens():
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host, until=NOW + timedelta(hours=13))
    ask = await _ask(chat, host, wants="more")
    await _allow(chat, host.slug, ask.id, "hour", "UTC")
    assert ensure_aware((await _row(DeviceVisit, window.id)).until) == NOW + timedelta(hours=13)
    assert (await _row(DeviceVisit, ask.id)).state == "ended"
    assert (await _row(DeviceVisit, ask.id)).ended_why == "lengthened"
    ask2 = await _ask(chat, host, wants="more")
    await _allow(chat, host.slug, ask2.id, "today", "UTC")
    assert ensure_aware((await _row(DeviceVisit, window.id)).until) == NOW + timedelta(hours=13)


async def test_more_with_the_window_over_becomes_an_ordinary_window():
    chat = await _chat()
    host = await _host()
    await _access(host)
    old = await _open(chat, host, until=NOW - timedelta(minutes=1))
    ask = await _ask(chat, host, wants="more")
    await _allow(chat, host.slug, ask.id, "hour", "UTC")
    assert (await _row(DeviceVisit, old.id)).state == "lapsed"
    row = await _row(DeviceVisit, ask.id)
    assert row.state == "open" and ensure_aware(row.until) == NOW + timedelta(hours=1)


async def test_today_is_midnight_in_tz_at_least_an_hour_and_dst(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _allow(chat, host.slug, uuid.uuid4(), "today", "Europe/Berlin")
    async with _s() as s:
        row = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "open"))).one()
    assert ensure_aware(row.until).astimezone(timezone.utc) == datetime(2027, 1, 2, 23, 0, tzinfo=timezone.utc)
    # DST spring-forward day in Berlin: midnight is 22:00 UTC.
    chat2 = await _chat()
    monkeypatch.setattr(device_visits, "utcnow", lambda: datetime(2027, 3, 28, 0, 30, tzinfo=timezone.utc))
    await _allow(chat2, host.slug, uuid.uuid4(), "today", "Europe/Berlin")
    async with _s() as s:
        row2 = (await s.exec(select(DeviceVisit).where(DeviceVisit.chat_id == chat2.id))).one()
    assert ensure_aware(row2.until).astimezone(timezone.utc) == datetime(2027, 3, 28, 22, 0, tzinfo=timezone.utc)
    # Near midnight: at least 60 minutes.
    chat3 = await _chat()
    monkeypatch.setattr(device_visits, "utcnow", lambda: datetime(2027, 1, 2, 23, 30, tzinfo=timezone.utc))
    await _allow(chat3, host.slug, uuid.uuid4(), "today", "UTC")
    async with _s() as s:
        row3 = (await s.exec(select(DeviceVisit).where(DeviceVisit.chat_id == chat3.id))).one()
    assert ensure_aware(row3.until).astimezone(timezone.utc) == datetime(2027, 1, 3, 0, 30, tzinfo=timezone.utc)


async def test_unknown_tz_and_bad_span_are_bad_request():
    chat = await _chat()
    host = await _host()
    await _access(host)
    with pytest.raises(device_visits.Refused) as exc:
        await _allow(chat, host.slug, uuid.uuid4(), "today", "Mars/Olympus")
    assert exc.value.reason == "bad_request"
    with pytest.raises(device_visits.Refused) as exc:
        await _allow(chat, host.slug, uuid.uuid4(), "week", "UTC")
    assert exc.value.reason == "bad_request"


async def test_decline_old_or_foreign_visit_is_visit_over():
    chat, other = await _chat(), await _chat()
    host = await _host()
    await _access(host)
    foreign = await _ask(other, host)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.decline(chat, host.slug, foreign.id)
    assert exc.value.reason == "visit_over"
    old = await _ask(chat, host, until=NOW - timedelta(seconds=1))
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.decline(chat, host.slug, old.id)
    assert exc.value.reason == "visit_over"


# ── the run ─────────────────────────────────────────────────────────────────


async def test_run_row_is_committed_before_the_device_and_stored_masked(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    seen = []
    scripts = []

    async def fake_run(target, script, limit_s, *, started, stop):
        async with _s() as s:
            rows = list((await s.exec(select(DeviceRun))).all())
        seen.append([(r.state, r.holds) for r in rows])
        scripts.append(script)
        assert await started(4242, 99)
        return Ended("done", 0, "out <redacted>", False, 1)

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    secret = "token=" + "TOPSECRET" + "987654"
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", f"echo {secret}")
    assert out["state"] == "ok" and out["exitCode"] == 0 and out["masked"] == 1
    assert seen == [[("running", True)]]
    assert scripts == [f"echo {secret}"]  # the device got it as it came
    row = await _row(DeviceRun, rid)
    assert row.command and secret not in row.command and "<redacted>" in row.command
    assert row.holds is False and row.reason is None
    assert row.pid == 4242 and row.pid_started == 99
    assert (await _row(DeviceVisit, window.id)).state == "open"


async def test_same_id_again_returns_the_run_and_conflicts_refuse(monkeypatch):
    chat, other = await _chat(), await _chat()
    host, host2 = await _host(), await _host("pc2")
    await _access(host)
    await _access(host2)
    await _open(chat, host)
    await _open(other, host)
    calls = []

    async def fake_run(target, script, limit_s, *, started, stop):
        calls.append(script)
        await started(7, 8)
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    first = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    again = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert first == again and calls == ["dir"]
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, rid, host.slug, "why", "other")
    assert exc.value.reason == "id_conflict"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(other, rid, host.slug, "why", "dir")
    assert exc.value.reason == "id_conflict"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, rid, host2.slug, "why", "dir")
    assert exc.value.reason == "id_conflict"


async def test_busy_is_decided_by_the_unique_index_and_no_script_starts(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    await _run_row(host, window)
    called = []

    async def fake_run(*a, **k):
        called.append(1)
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "why", "dir")
    assert exc.value.reason == "busy" and called == []


async def test_wait_five_seconds_else_running_and_the_task_goes_on(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    go = asyncio.Event()

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(11, 12)
        await go.wait()
        return Ended("done", 0, "late")

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    rid = uuid.uuid4()
    early = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert early["state"] == "running" and early["output"] is None
    go.set()
    task = device_visits._active[rid].task
    await asyncio.wait_for(task, 1)
    row = await _row(DeviceRun, rid)
    assert row.state == "ok" and row.output == "late" and row.holds is False


async def test_started_sees_window_lock_key_access_and_stop(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)

    async def fake_run(target, script, limit_s, *, started, stop):
        async with _s() as s:
            acc = await s.get(DeviceAccess, host.id)
            acc.locked = True
            await s.commit()
        ok = await started(21, 22)
        assert ok is False
        return Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert out["state"] == "stopped" and out["reason"] == "locked"
    row = await _row(DeviceRun, rid)
    assert row.reason == "locked" and row.holds is False
    assert row.pid == 21 and row.pid_started == 22


async def test_started_window_over_marks_the_window_lapsed(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host, until=NOW + timedelta(seconds=1))

    async def fake_over_run(target, script, limit_s, *, started, stop):
        monkeypatch.setattr(device_visits, "utcnow", lambda: NOW + timedelta(seconds=2))
        assert await started(1, 2) is False
        return Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_over_run)
    rid = uuid.uuid4()
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert out["state"] == "stopped" and out["reason"] == "window_over"
    row = await _row(DeviceVisit, window.id)
    assert row.state == "lapsed" and row.ended_why == "time"


async def test_started_sees_pinned_key_change_and_stop_wish(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)

    async def fake_run(target, script, limit_s, *, started, stop):
        async with _s() as s:
            acc = await s.get(DeviceAccess, host.id)
            acc.host_key = public(KEY)
            await s.commit()
        assert await started(31, 32) is False
        return Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert out["state"] == "stopped" and out["reason"] == "stopped"

    host2 = await _host("pc2")
    await _access(host2)
    chat2 = await _chat()
    await _open(chat2, host2)

    async def fake_run2(target, script, limit_s, *, started, stop):
        async with _s() as s:
            r = (await s.exec(select(DeviceRun).where(DeviceRun.state == "running"))).one()
            r.stop_asked_at = NOW
            await s.commit()
        assert await started(41, 42) is False
        return Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_run2)
    out2 = await device_visits.ask_or_run(chat2, uuid.uuid4(), host2.slug, "why", "dir")
    assert out2["state"] == "stopped" and out2["reason"] == "stopped"


@pytest.mark.parametrize("word,exit_code,state,reason,holds", [
    ("done", 0, "ok", None, False),
    ("done", 3, "failed", None, False),
    ("stopped", None, "stopped", "stopped", False),
    ("time_limit", None, "stopped", "time_limit", False),
    ("not_ended", None, "unknown", "not_ended", True),
    ("no_job", None, "failed", "no_job", False),
    ("not_sent", None, "failed", "not_sent", False),
    ("connection_lost", None, "unknown", "connection_lost", True),
])
async def test_end_table(word, exit_code, state, reason, holds):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    run = await _run_row(host, window, id=rid, state="running", holds=True)
    await device_visits._finish_run(rid, Ended(word, exit_code, "out", False, 0))
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == (state, reason, holds)


async def test_not_sent_after_a_stop_wish_is_stopped():
    chat, host = await _chat(), await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, stop_asked_at=NOW)
    await device_visits._finish_run(rid, Ended("not_sent"))
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == ("stopped", "stopped", False)


async def test_an_end_line_counts_also_when_a_stop_was_asked_meanwhile():
    chat, host = await _chat(), await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="unknown", holds=True, stop_asked_at=NOW)
    await device_visits._finish_run(rid, Ended("done", 0, "all of it"))
    row = await _row(DeviceRun, rid)
    assert (row.state, row.exit_code, row.output, row.holds) == ("ok", 0, "all of it", False)


async def test_stop_it_again_asks_the_device_for_a_lost_run_and_keeps_its_word(monkeypatch):
    chat, host = await _chat(), await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="unknown", reason="connection_lost", holds=True, pid=7, pid_started=8)
    asked, gone = [], [False, True]

    async def end(_target, pid, started):
        asked.append((pid, started))
        return gone.pop(0)

    monkeypatch.setattr(device_exec, "end", end)
    await device_visits.end(chat, host.slug)
    assert (await _row(DeviceRun, rid)).holds is True
    await device_visits.end(chat, host.slug)
    row = await _row(DeviceRun, rid)
    assert asked == [(7, 8), (7, 8)] and (row.state, row.reason, row.holds) == ("unknown", "connection_lost", False)


@pytest.mark.parametrize("change, reason", [({"locked": True}, "locked"), ({"state": "waiting"}, "not_ready")])
async def test_nobody_opens_a_window_on_a_device_that_is_locked_or_not_ready(change, reason):
    chat, host = await _chat(), await _host()
    await _access(host, **change)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.allow(chat, host.slug, uuid.uuid4(), "today", "UTC")
    assert exc.value.reason == reason
    async with _s() as s:
        assert (await s.exec(select(DeviceVisit))).all() == []


async def test_ending_while_the_device_is_called_frees_it_at_once(monkeypatch):
    chat, host = await _chat(), await _host()
    await _access(host)
    await _open(chat, host)
    calling, go = asyncio.Event(), asyncio.Event()

    async def run(*_a, **_k):
        calling.set()
        await go.wait()
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", run)
    rid = uuid.uuid4()
    asked = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))
    await calling.wait()
    ended = asyncio.create_task(device_visits.end(chat, host.slug))
    while (await _row(DeviceRun, rid)).state == "running":
        await asyncio.sleep(0.01)
    go.set()
    told = await asked
    await ended
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == ("stopped", "stopped", False) and told["state"] == "stopped"


async def test_the_same_number_heard_twice_exists_from_then_on(monkeypatch):
    chat, host = await _chat(), await _host()
    await _access(host)
    await _open(chat, host)
    calling, go = asyncio.Event(), asyncio.Event()

    async def run(*_a, **_k):
        calling.set()
        await go.wait()
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", run)
    rid = uuid.uuid4()
    first = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))
    await calling.wait()
    assert (await device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))["state"] == "running"
    go.set()
    assert (await first)["state"] == "failed"
    assert (await _row(DeviceRun, rid)).reason == "not_sent"


async def test_the_answer_to_a_yes_does_not_wait_for_the_message(monkeypatch):
    chat, host, owner = await _chat(), await _host(), await _user()
    await _access(host)
    go = asyncio.Event()

    async def slow(**_kw):
        await go.wait()

    monkeypatch.setattr(place_control, "say_as_person", slow)
    vid = uuid.uuid4()
    assert await asyncio.wait_for(device_visits.allow(chat, host.slug, vid, "hour", "UTC", user_id=owner.id), 1)
    assert (await _row(DeviceVisit, vid)).told_at is None
    go.set()
    await asyncio.gather(*device_visits._background)
    assert (await _row(DeviceVisit, vid)).told_at is not None


async def test_an_old_no_does_not_come_back_when_a_later_window_was_locked():
    chat, host = await _chat(), await _host()
    await _access(host)
    await device_visits.decline(chat, host.slug, (await _ask(chat, host)).id)
    window = await _open(chat, host)
    async with _s() as s:
        v = await s.get(DeviceVisit, window.id)
        v.state, v.ended_why, v.ended_at = "ended", "locked", NOW
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert exc.value.reason == "asked"


async def test_a_message_taken_back_is_no_message():
    chat, host = await _chat(), await _host()
    await _access(host)
    await device_visits.decline(chat, host.slug, (await _ask(chat, host)).id)
    later = NOW + timedelta(minutes=1)
    async with _s() as s:
        s.add(ChatSentMessage(chat_id=chat.id, message_id="m", text="x", origin="operator", state="withdrawn",
                              accepted_at=later, asked_at=later))
        await s.commit()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert exc.value.reason == "declined"


async def test_the_round_frees_a_device_whose_run_is_over_its_time():
    chat, host = await _chat(), await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="unknown", holds=True, holds_until=NOW - timedelta(seconds=1))
    await device_visits.round_once()
    row = await _row(DeviceRun, rid)
    assert (row.state, row.holds) == ("unknown", False)


# ── told once ───────────────────────────────────────────────────────────────


async def test_a_yes_tells_once_in_the_persons_language_with_the_fixed_id(monkeypatch):
    owner = await _user()
    chat = await _chat(owner)
    host = await _host()
    await _access(host)
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "de"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", "Europe/Berlin", user_id=owner.id)
    assert len(said) == 1
    assert said[0]["message_id"] == str(uuid.uuid5(vid, "open"))
    assert said[0]["user_id"] == str(owner.id)
    assert said[0]["text"] == "pc ist bis 14:00 erlaubt, mach weiter."  # lang-de-ok
    row = await _row(DeviceVisit, vid)
    assert row.told_at is not None and row.opened_by == owner.id


async def test_told_at_only_on_success_and_the_round_retries_never_twice(monkeypatch):
    owner = await _user()
    chat = await _chat(owner)
    host = await _host()
    await _access(host)
    calls = []
    fail = {"on": True}

    async def fake_say(**kw):
        calls.append(kw["message_id"])
        if fail["on"]:
            raise RuntimeError("not now")

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", "UTC", user_id=owner.id)
    assert calls == [str(uuid.uuid5(vid, "open"))]
    assert (await _row(DeviceVisit, vid)).told_at is None
    fail["on"] = False
    await device_visits.round_once()
    assert len(calls) == 2 and calls[0] == calls[1] == str(uuid.uuid5(vid, "open"))
    assert (await _row(DeviceVisit, vid)).told_at is not None
    await device_visits.round_once()
    assert len(calls) == 2


async def test_place_control_handback_sets_by_mc(monkeypatch):
    from types import SimpleNamespace

    from app.services import chat_messages, chat_place, place_control

    owner = await _user()
    chat = await _chat(owner)
    place_id = chat.place_id
    seen = []

    async def fake_send(place, user, message_id, text, attachments, **kw):
        seen.append((message_id, kw.get("by_mc")))

    async def fake_place_of(session, user, chat_id):
        return SimpleNamespace(place_id=place_id)

    monkeypatch.setattr(chat_messages, "send", fake_send)
    monkeypatch.setattr(chat_place, "place_of", fake_place_of)
    await place_control.say_as_person(place_id=place_id, chat_id=chat.id, user_id=str(owner.id),
                                      message_id="m1", text="hello")
    assert seen == [("m1", True)]


# ── end_use and proof ───────────────────────────────────────────────────────


async def test_end_use_stops_the_owned_task_and_proves_it(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    running_now = asyncio.Event()
    stop_seen = asyncio.Event()

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(51, 52)
        running_now.set()
        await stop.wait()
        stop_seen.set()
        return Ended("stopped")

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    ask_task = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "why", "dir"))
    await asyncio.wait_for(running_now.wait(), 1)
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "locked")
    await asyncio.wait_for(stop_seen.wait(), 1)
    await asyncio.wait_for(ask_task, 1)
    row = await _row(DeviceRun, rid)
    assert row.state == "stopped" and row.reason == "stopped" and row.holds is False
    assert row.stop_asked_at is not None


async def test_end_proof_fallback_and_not_proven(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=71, pid_started=72)
    calls = []

    async def end_true(target, pid, pid_started):
        calls.append((pid, pid_started))
        return True

    monkeypatch.setattr(device_exec, "end", end_true)
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "locked")
    row = await _row(DeviceRun, rid)
    assert calls == [(71, 72)]
    assert (row.state, row.reason, row.holds) == ("stopped", "stopped", False)

    rid2 = uuid.uuid4()
    await _run_row(host, window, id=rid2, state="running", holds=True, pid=81, pid_started=82)

    async def end_false(target, pid, pid_started):
        return False

    monkeypatch.setattr(device_exec, "end", end_false)
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "person")
    row2 = await _row(DeviceRun, rid2)
    assert (row2.state, row2.holds) == ("unknown", True)


async def test_end_use_answer_never_waits_longer_than_the_constant(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=91, pid_started=92)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.02)

    async def slow_end(target, pid, pid_started):
        await asyncio.sleep(0.3)
        return True

    monkeypatch.setattr(device_exec, "end", slow_end)
    began = time.monotonic()
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "removed")
    assert time.monotonic() - began < 0.15
    await asyncio.sleep(0.35)
    row = await _row(DeviceRun, rid)
    assert (row.state, row.holds) == ("stopped", False)


# ── round and start ─────────────────────────────────────────────────────────


async def test_round_lapses_asks_windows_releases_runs_tells_and_purges(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    host2 = await _host("pc2")
    await _access(host2)
    host3 = await _host("pc3")
    await _access(host3)
    host4 = await _host("pc4")
    await _access(host4)
    window = await _open(chat, host, until=NOW - timedelta(minutes=1), told_at=NOW)
    running = await _run_row(host, window, state="running", holds=True,
                             holds_until=NOW + timedelta(minutes=5))
    window2 = await _open(chat, host2, until=NOW + timedelta(hours=1), told_at=NOW)
    unknown = await _run_row(host2, window2, state="unknown", holds=True,
                             holds_until=NOW - timedelta(seconds=1))
    ask = await _ask(chat, host, until=NOW - timedelta(seconds=1))
    old_visit = await _open(chat, host3, until=NOW - timedelta(minutes=5),
                            created_at=NOW - timedelta(days=91), told_at=NOW)
    old_run = await _run_row(host3, old_visit, state="ok", holds=False,
                             created_at=NOW - timedelta(days=91))
    told = []

    async def fake_say(**kw):
        told.append(kw)

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    person = await _user()
    untold = await _open(chat, host4, until=NOW + timedelta(hours=1), opened_by=person.id)
    await device_visits.round_once()
    assert (await _row(DeviceVisit, window.id)).state == "lapsed"
    assert (await _row(DeviceVisit, window.id)).ended_why == "time"
    assert (await _row(DeviceVisit, ask.id)).state == "lapsed"
    assert (await _row(DeviceVisit, ask.id)).ended_why == "unanswered"
    assert (await _row(DeviceRun, running.id)).state == "running"
    row_u = await _row(DeviceRun, unknown.id)
    assert row_u.state == "unknown" and row_u.holds is False
    assert (await _row(DeviceVisit, window2.id)).state == "open"
    assert await _row(DeviceVisit, old_visit.id) is None
    assert await _row(DeviceRun, old_run.id) is None
    assert [c["message_id"] for c in told] == [str(uuid.uuid5(untold.id, "open"))]
    assert (await _row(DeviceVisit, untold.id)).told_at is not None


async def test_start_recovers_running_unknown_and_tries_end_once(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=101, pid_started=102)
    got = []
    gate = asyncio.Event()

    async def end_true(target, pid, pid_started):
        got.append((pid, pid_started))
        await gate.wait()
        return True

    monkeypatch.setattr(device_exec, "end", end_true)
    await asyncio.wait_for(device_visits.startup(), 0.5)
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == ("unknown", "restarted", True)
    background = list(device_visits._background)
    gate.set()
    if background:
        await asyncio.wait_for(asyncio.gather(*background), 1)
    assert got == [(101, 102)]
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == ("unknown", "restarted", False)
    await device_visits.startup()
    assert got == [(101, 102)]  # not running any more: tried once


async def test_start_with_switch_off_ends_everything_and_asks_no_device(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    ask = await _ask(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=111, pid_started=112)
    monkeypatch.setattr(settings, "chat_devices", False)
    called = []

    async def end_any(*a):
        called.append(1)
        return True

    monkeypatch.setattr(device_exec, "end", end_any)
    await device_visits.startup()
    assert called == []
    for v in (window, ask):
        row = await _row(DeviceVisit, v.id)
        assert row.state == "ended" and row.ended_why == "switched_off"
    row = await _row(DeviceRun, rid)
    assert row.state == "unknown"


async def test_a_three_minute_run_over_the_window_end_goes_on_and_the_next_is_window_over(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    # Window is open at NOW, ends two minutes later.
    window = await _open(chat, host, opened_at=NOW - timedelta(minutes=58),
                         until=NOW + timedelta(minutes=2))

    async def fake_run(target, script, limit_s, *, started, stop):
        assert await started(201, 202)
        # Three minutes pass; the window ends after two.
        monkeypatch.setattr(device_visits, "utcnow", lambda: NOW + timedelta(minutes=3))
        return Ended("done", 0, "finished")

    monkeypatch.setattr(device_exec, "run", fake_run)
    rid = uuid.uuid4()
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "long")
    row = await _row(DeviceRun, rid)
    assert out["state"] == "ok" and row.holds is False
    await device_visits.round_once()
    assert (await _row(DeviceVisit, window.id)).state == "lapsed"
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "again", "dir")
    assert exc.value.reason == "window_over" and exc.value.more == {"asked": True}
    async with _s() as s:
        ask = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "asked"))).one()
    assert ask.wants == "more"


async def test_each_change_tells_the_chat_in_the_same_transaction(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    calls = await _set_changed(monkeypatch)
    with pytest.raises(device_visits.Refused):
        await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "why", "dir")
    assert calls and all(inside for _cid, inside in calls)
    calls.clear()
    async with _s() as s:
        rows = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "asked"))).all()
        ask = rows[0]
    await _allow(chat, host.slug, ask.id, "hour", "UTC")
    assert calls and all(inside for _cid, inside in calls)
    calls.clear()
    async with _s() as s:
        window = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "open"))).one()
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "person")
    # end_use lights the changed chats in the transaction before commit (and
    # after_end_use's proof only when a run clears its hold).
    assert calls and all(inside for _cid, inside in calls)
    calls.clear()
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "person")


async def test_logs_hold_no_script_output_key_or_address(monkeypatch, caplog):
    chat = await _chat()
    host = await _host()
    access = await _access(host, address="host.invalid.example")
    await _open(chat, host)
    secret = "canary " + "4242 of the script"
    private = pem(KEY)

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(401, 402)
        return Ended("done", 0, "out <redacted>", False, 1)

    monkeypatch.setattr(device_exec, "run", fake_run)
    with caplog.at_level("DEBUG", logger="mc.device_visits"):
        out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, f"why {secret}",
                                             f"echo {secret}")
    blob = "\n".join(r.getMessage() for r in caplog.records)
    for bad in (secret, private, "host.invalid.example", access.host_key or ""):
        assert bad not in blob
    assert secret not in json.dumps(out)


async def test_removal_goes_on_after_the_end_is_proven(monkeypatch):
    chat = await _chat()
    host = await _host()
    access = await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=501, pid_started=502)

    async def end_true(target, pid, pid_started):
        return True

    monkeypatch.setattr(device_exec, "end", end_true)
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "removed")
    assert (await _row(DeviceRun, rid)).holds is False
    # Set the access to removing (as delete_device does) and finalize it.
    async with _s() as s:
        a = await s.get(DeviceAccess, host.id)
        a.state, a.removing_since = "removing", NOW
        await s.commit()
        assert await chat_devices._finalize_removal(s, host.id) is True
    assert await _row(DeviceAccess, host.id) is None


async def test_unreachable_is_a_refusal_and_leaves_no_run_for_the_id(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)

    async def off(target, script, limit_s, *, started, stop):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", off)
    rid = uuid.uuid4()
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, rid, host.slug, "why", "dir")
    assert exc.value.reason == "unreachable" and exc.value.status == 503
    assert exc.value.more == {"why": "off"}
    async with _s() as s:
        assert (await s.exec(select(DeviceRun))).all() == []

    async def fine(target, script, limit_s, *, started, stop):
        await started(601, 602)
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fine)
    out = await device_visits.ask_or_run(chat, rid, host.slug, "why", "other")
    assert out["id"] == str(rid) and out["state"] == "ok"


async def test_the_session_is_released_before_the_device_is_asked(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    events = []
    original = device_visits.release_session

    async def release(session, *, route="?"):
        events.append("released")
        await original(session, route=route)

    async def fake_run(target, script, limit_s, *, started, stop):
        events.append("device")
        await started(801, 802)
        return Ended("done", 0)

    monkeypatch.setattr(device_visits, "release_session", release)
    monkeypatch.setattr(device_exec, "run", fake_run)
    await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert events == ["released", "device"]


async def test_started_access_not_ready_is_stopped(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)

    async def fake_run(target, script, limit_s, *, started, stop):
        async with _s() as s:
            access = await s.get(DeviceAccess, host.id)
            access.state = "removing"
            access.removing_since = NOW
            await s.commit()
        assert await started(901, 902) is False
        return Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_run)
    out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert out["state"] == "stopped" and out["reason"] == "stopped"


# ── second round: person, truth, pending changes, rounds, startup ───────────


async def test_the_tapper_is_opened_by_and_the_message_speaks_in_their_name(monkeypatch):
    owner = await _user()
    tapper = await _user()
    chat = await _chat(owner)
    host = await _host()
    await _access(host)
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", "UTC", user_id=tapper.id)
    assert said[0]["user_id"] == str(tapper.id)
    assert (await _row(DeviceVisit, vid)).opened_by == tapper.id


async def test_a_lengthened_ask_carries_the_person_and_the_message_name(monkeypatch):
    tapper = await _user()
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    ask = await _ask(chat, host, wants="more")
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    await _allow(chat, host.slug, ask.id, "hour", "UTC", user_id=tapper.id)
    assert (await _row(DeviceVisit, ask.id)).opened_by == tapper.id
    assert (await _row(DeviceVisit, window.id)).opened_by == tapper.id
    assert said and said[0]["user_id"] == str(tapper.id)


async def test_no_person_known_sets_told_at_with_one_log_line(monkeypatch, caplog):
    chat = await _chat(await _user())
    host = await _host()
    await _access(host)
    called = []

    async def fake_say(**kw):
        called.append(kw)

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    vid = uuid.uuid4()
    with caplog.at_level("INFO", logger="mc.device_visits"):
        await _allow(chat, host.slug, vid, "hour", "UTC")
    row = await _row(DeviceVisit, vid)
    assert row.told_at is not None and called == []
    assert len([r for r in caplog.records if "device_visits" in r.name]) == 1


async def test_round_tells_only_open_windows_with_no_time_and_skips_over(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    host2 = await _host("pc2")
    await _access(host2)
    person = await _user()
    open_visit = await _open(chat, host, until=NOW + timedelta(hours=1), opened_by=person.id)
    over_visit = await _open(chat, host2, until=NOW - timedelta(minutes=1))
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "de"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    await device_visits.round_once()
    assert len(said) == 1
    assert said[0]["message_id"] == str(uuid.uuid5(open_visit.id, "open"))
    assert said[0]["text"] == "pc ist jetzt erlaubt, mach weiter."  # lang-de-ok
    assert (await _row(DeviceVisit, open_visit.id)).told_at is not None
    assert (await _row(DeviceVisit, over_visit.id)).told_at is None


async def test_a_lengthened_ask_is_told_only_while_its_window_is_open(monkeypatch):
    person = await _user()
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host, until=NOW + timedelta(hours=1), told_at=NOW, opened_by=person.id)
    ask = await _ask(chat, host, wants="more", opened_by=person.id)
    async with _s() as s:
        r = await s.get(DeviceVisit, ask.id)
        r.state, r.ended_at, r.ended_why = "ended", NOW, "lengthened"
        await s.commit()
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    await device_visits.round_once()
    assert [c["message_id"] for c in said] == [str(uuid.uuid5(ask.id, "open"))]
    assert said[0]["text"] == "pc is allowed now, go on."
    # Over window: another lengthened ask stays untold and is not said.
    chat2 = await _chat()
    host2 = await _host("pc2")
    await _access(host2)
    await _open(chat2, host2, until=NOW - timedelta(minutes=1), told_at=NOW, opened_by=person.id)
    ask2 = await _ask(chat2, host2, wants="more", opened_by=person.id)
    async with _s() as s:
        r = await s.get(DeviceVisit, ask2.id)
        r.state, r.ended_at, r.ended_why = "ended", NOW, "lengthened"
        await s.commit()
    said.clear()
    await device_visits.round_once()
    assert said == []


async def test_a_zone_less_allow_uses_the_no_time_text(monkeypatch):
    user = await _user()
    chat = await _chat(user)
    host = await _host()
    await _access(host)
    said = []

    async def fake_say(**kw):
        said.append(kw)

    async def fake_lang(user_id):
        return "en"

    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", None, user_id=user.id)
    assert said[0]["text"] == "pc is allowed now, go on."


async def test_end_use_flushes_pending_lock_and_removal_changes():
    chat = await _chat()
    host = await _host()
    await _access(host)
    async with _s() as s:
        s.autoflush = False
        access = await s.get(DeviceAccess, host.id)
        access.locked = True
        await chat_devices.end_use(s, host.id, "locked")
    assert (await _row(DeviceAccess, host.id)).locked is True

    chat2 = await _chat()
    host2 = await _host("pc2")
    await _access(host2)
    async with _s() as s:
        s.autoflush = False
        access = await s.get(DeviceAccess, host2.id)
        access.state, access.removing_since = "removing", NOW
        access.setup_hash = access.setup_until = None
        await chat_devices.end_use(s, host2.id, "removed")
    assert (await _row(DeviceAccess, host2.id)).state == "removing"


async def test_delete_device_turns_an_end_use_integrity_error_into_device_known(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    chat = await _chat()
    host = await _host()
    await _access(host)

    async def boom(*a, **k):
        raise IntegrityError("STMT", {}, Exception("boom"))

    monkeypatch.setattr(chat_devices, "end_use", boom)
    async with _s() as s:
        with pytest.raises(chat_devices.Refused) as exc:
            await chat_devices.delete_device(s, host.id)
        assert exc.value.reason == "device_known"
    async with _s() as s:
        with pytest.raises(chat_devices.Refused) as exc:
            await chat_devices.delete_device(s, host.id, forget=True)
        assert exc.value.reason == "device_known"


async def test_a_window_on_another_device_does_not_lift_the_no_here():
    chat = await _chat()
    host1 = await _host("pc1")
    host2 = await _host("pc2")
    await _access(host1)
    await _access(host2)
    ask = await _ask(chat, host1)
    await device_visits.decline(chat, host1.slug, ask.id)
    await _allow(chat, host2.slug, uuid.uuid4(), "hour", "UTC")
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), host1.slug, "w", "dir")
    assert exc.value.reason == "declined"


async def test_an_open_window_wins_over_an_open_ask(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    await _ask(chat, host, wants="more")

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(1001, 1002)
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert out["state"] == "ok"


async def test_a_second_equal_tap_lengthens_the_same_window():
    chat = await _chat()
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    first = await _allow(chat, host.slug, ask.id, "hour", "UTC")
    second = await _allow(chat, host.slug, ask.id, "hour", "UTC")
    assert first and second and first["visit"] == second["visit"] == str(ask.id)
    async with _s() as s:
        rows = (await s.exec(select(DeviceVisit).where(DeviceVisit.state == "open"))).all()
    assert len(rows) == 1


async def test_answer_and_unreachable_delete_exclude_each_other(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    await _open(chat, host)
    delete_started = asyncio.Event()
    delete_gate = asyncio.Event()

    class SlowSession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            table = getattr(getattr(statement, "table", None), "name", None)
            if table == "device_runs" and getattr(statement, "is_delete", False):
                delete_started.set()
                await delete_gate.wait()
            return await super().execute(statement, *args, **kwargs)

    monkeypatch.setattr(device_visits.database, "async_session_maker",
                        lambda: SlowSession(test_engine, expire_on_commit=False))
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)

    async def off(target, script, limit_s, *, started, stop):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_exec, "run", off)
    rid = uuid.uuid4()
    ask_task = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))
    await asyncio.wait_for(delete_started.wait(), 1)
    await asyncio.sleep(0.08)
    delete_gate.set()
    raised = None
    try:
        result = await asyncio.wait_for(ask_task, 1)
    except device_visits.Refused as exc:
        raised = exc
        result = None
    background = list(device_visits._active.values())
    for entry in background:
        await asyncio.wait_for(entry.task, 1)
    row = await _row(DeviceRun, rid)
    if raised is not None:
        assert raised.reason == "unreachable" and row is None
    else:
        assert result is not None and row is not None


async def test_old_records_are_deleted_without_telling_a_chat(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    old = await _open(chat, host, until=NOW - timedelta(minutes=5),
                      created_at=NOW - timedelta(days=91), told_at=NOW)
    async with _s() as s:
        r = await s.get(DeviceVisit, old.id)
        r.state, r.ended_at, r.ended_why = "ended", NOW, "person"
        await s.commit()
    calls = await _set_changed(monkeypatch)
    await device_visits.round_once()
    assert await _row(DeviceVisit, old.id) is None
    assert calls == []


async def test_ask_names_only_the_slug_and_the_person_may_name_the_id():
    chat = await _chat()
    host = await _host()
    await _access(host)
    with pytest.raises(device_visits.Refused) as exc:
        await device_visits.ask_or_run(chat, uuid.uuid4(), str(host.id), "w", "dir")
    assert exc.value.reason == "device_unknown"
    await _allow(chat, str(host.id), uuid.uuid4(), "hour", "UTC")


async def test_end_use_proof_uses_async_session_maker(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    rid = uuid.uuid4()
    await _run_row(host, window, id=rid, state="running", holds=True, pid=1101, pid_started=1102)
    calls = []
    original = device_visits.database.async_session_maker

    def maker():
        calls.append(1)
        return original()

    async def end_true(target, pid, pid_started):
        return True

    monkeypatch.setattr(device_visits.database, "async_session_maker", maker)
    monkeypatch.setattr(device_exec, "end", end_true)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await chat_devices.end_use(s, host.id, "locked")
    assert calls, "the proof must open its session through database.async_session_maker"


# ── stop_runs, deleting, purging and an old computer ───────────────────────


async def test_stop_runs_ends_every_run_of_the_chat_and_keeps_the_windows(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    host2 = await _host("pc2")
    await _access(host2)
    window = await _open(chat, host)
    window2 = await _open(chat, host2)
    rid = uuid.uuid4()
    rid2 = uuid.uuid4()
    run = await _run_row(host, window, id=rid, state="running", holds=True)
    run2 = await _run_row(host2, window2, id=rid2, state="running", holds=True)
    host3 = await _host("pc3")
    await _access(host3)
    other = await _chat()
    other_window = await _open(other, host3)
    other_run = await _run_row(host3, other_window, id=uuid.uuid4(), state="running", holds=True)

    assert await device_visits.stop_runs(chat) is True
    assert (await _row(DeviceVisit, window.id)).state == "open"
    assert (await _row(DeviceVisit, window2.id)).state == "open"
    for run_id in (rid, rid2):
        row = await _row(DeviceRun, run_id)
        assert (row.state, row.holds) == ("unknown", True)
        assert row.stop_asked_at is not None
    untouched = await _row(DeviceRun, other_run.id)
    assert untouched.state == "running" and untouched.stop_asked_at is None

    # One run named: only that one is asked to stop.
    async with _s() as s:
        row = await s.get(DeviceRun, rid)
        row.holds, row.state = False, "ok"
        await s.commit()
    rid3 = uuid.uuid4()
    run3 = await _run_row(host, window, id=rid3, state="running", holds=True)
    assert await device_visits.stop_runs(chat, run=rid3) is True
    assert (await _row(DeviceRun, rid3)).state == "unknown"
    assert (await _row(DeviceRun, rid2)).state == "unknown"


async def test_stop_runs_says_false_when_nothing_runs():
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    await _run_row(host, window, id=uuid.uuid4(), state="ok", holds=False)
    assert await device_visits.stop_runs(chat) is False


async def test_delete_chat_ends_its_windows_and_asks_and_stops_its_running_commands(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    ask = await _ask(chat, host)
    rid = uuid.uuid4()
    run = await _run_row(host, window, id=rid, state="running", holds=True, pid=301, pid_started=302)
    ended = []

    async def end_true(target, pid, pid_started):
        ended.append((pid, pid_started))
        return True

    monkeypatch.setattr(device_exec, "end", end_true)
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await s.commit()
    await asyncio.gather(*list(device_visits._background))
    assert (await _row(DeviceVisit, window.id)).state == "ended"
    assert (await _row(DeviceVisit, window.id)).ended_why == "chat_deleted"
    assert (await _row(DeviceVisit, ask.id)).ended_why == "chat_deleted"
    stopped = await _row(DeviceRun, rid)
    assert ended == [(301, 302)] and (stopped.state, stopped.holds) == ("stopped", False)

    # Restoring the chat opens none of its windows and asks again.
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.restore_chat(s, row)
        await s.commit()
    assert (await _row(DeviceVisit, window.id)).state == "ended"
    assert (await _row(DeviceVisit, ask.id)).state == "ended"
    assert await device_visits.stop_runs(chat) is False


async def test_purge_takes_the_texts_and_the_title_and_keeps_the_record(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    await _allow(chat, host.slug, ask.id, "hour", "UTC")
    window = await _row(DeviceVisit, ask.id)
    rid = uuid.uuid4()
    run = await _run_row(host, window, id=rid, state="unknown", holds=True, pid=401, pid_started=402,
                         command="secret command", output="secret output")
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await s.commit()
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.purge_chat(s, row)
        await s.commit()
    visit = await _row(DeviceVisit, window.id)
    assert visit is not None
    assert visit.why is None and visit.command is None and visit.chat_title is None
    assert visit.state == "ended" and visit.ended_why == "chat_deleted"
    assert visit.opened_at is not None and visit.until is not None
    kept = await _row(DeviceRun, rid)
    assert kept.command is None and kept.output is None
    assert (kept.state, kept.holds, kept.pid, kept.pid_started) == ("unknown", True, 401, 402)
    assert kept.started_at is not None and kept.created_at is not None


async def test_purge_before_a_run_ends_keeps_the_late_output_out(monkeypatch):
    chat = await _chat()
    host = await _host()
    await _access(host)
    ask = await _ask(chat, host)
    rid = uuid.uuid4()
    run = await _run_row(host, ask, id=rid, state="running", holds=True, pid=501, pid_started=502,
                         command="secret command")
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await s.commit()
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.purge_chat(s, row)
        await s.commit()
    await device_visits._finish_run(rid, Ended("done", 0, "late output"))
    kept = await _row(DeviceRun, rid)
    assert (kept.state, kept.holds, kept.output, kept.command) == ("ok", False, None, None)
    assert (kept.pid, kept.pid_started) == (501, 502)


async def test_archiving_the_chat_leaves_device_windows_and_runs_alone():
    chat = await _chat()
    host = await _host()
    await _access(host)
    window = await _open(chat, host)
    run = await _run_row(host, window, id=uuid.uuid4(), state="running", holds=True)
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.update_chat(s, row, archived=True)
        await s.commit()
    kept = await _row(DeviceVisit, window.id)
    assert (kept.state, ensure_aware(kept.until)) == ("open", ensure_aware(window.until))
    live = await _row(DeviceRun, run.id)
    assert (live.state, live.holds) == ("running", True)


async def test_a_yes_switches_an_old_computer_off_before_the_message(monkeypatch):
    owner = await _user()
    chat = await _chat()
    host = await _host()
    await _access(host)
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        row.owner_user_id, row.place_id = owner.id, uuid.uuid4()
        chat.place_id = row.place_id
        s.add(ChatPlace(id=row.place_id, state="on", image="old"))
        await s.commit()
    events = []

    class Manager:
        async def _image_id(self):
            return "new"

        async def turn_off(self, place_id, **kw):
            events.append(("off", place_id, kw))
            return places.Outcome("done")

    async def fake_say(**kw):
        events.append(("say", kw["message_id"]))

    async def fake_lang(_user_id):
        return "en"

    monkeypatch.setattr(places, "manager", lambda: Manager())
    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", "UTC", user_id=owner.id)
    await asyncio.gather(*list(device_visits._background))
    assert events[0][0] == "off" and events[0][1] == chat.place_id
    assert events[0][2].get("wait") is False
    assert events[1] == ("say", str(uuid.uuid5(vid, "open")))
    assert (await _row(DeviceVisit, vid)).told_at is not None


async def test_an_old_computer_with_a_turn_running_is_switched_off_by_the_round(monkeypatch):
    owner = await _user()
    chat = await _chat()
    host = await _host()
    await _access(host)
    async with _s() as s:
        row = await s.get(Chat, chat.id)
        row.owner_user_id, row.place_id = owner.id, uuid.uuid4()
        chat.place_id = row.place_id
        s.add(ChatPlace(id=row.place_id, state="on", image="old"))
        await s.commit()
    calls = []
    busy = {"on": True}

    class Manager:
        async def _image_id(self):
            return "new"

        async def turn_off(self, place_id, **kw):
            calls.append("off")
            return places.Outcome("refused", "busy") if busy["on"] else places.Outcome("done")

    async def fake_say(**kw):
        calls.append("say")

    async def fake_lang(_user_id):
        return "en"

    monkeypatch.setattr(places, "manager", lambda: Manager())
    monkeypatch.setattr(place_control, "say_as_person", fake_say)
    monkeypatch.setattr(place_control, "language_of", fake_lang)
    vid = uuid.uuid4()
    await _allow(chat, host.slug, vid, "hour", "UTC", user_id=owner.id)
    await asyncio.gather(*list(device_visits._background))
    assert calls == ["off"]
    assert (await _row(DeviceVisit, vid)).told_at is None
    busy["on"] = False
    await device_visits.round_once()
    assert calls == ["off", "off", "say"]
    assert (await _row(DeviceVisit, vid)).told_at is not None
