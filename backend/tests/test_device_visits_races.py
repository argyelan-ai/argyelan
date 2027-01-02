"""Races of visits, taps and runs on the real Postgres lane."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import asyncssh
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit
from app.models.chat_record import Chat
from app.models.credential import Credential
from app.models.host import Host
from app.services import chat_devices, chat_devices_state, chat_record, device_exec, device_visits
from app.services.device_exec import Ended
from app.services.encryption import encrypt
from tests.conftest import test_engine
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane

pytestmark = pytestmark

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
KEY = asyncssh.generate_private_key("ssh-ed25519")


def pem(key) -> str:
    return key.export_private_key().decode()


def public(key) -> str:
    return key.export_public_key().decode().strip()


@pytest.fixture(autouse=True)
def engine(monkeypatch):
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr(device_visits, "utcnow", lambda: NOW)


def _s():
    return database.async_session_maker()


async def _world(*, open_window=True):
    host = Host(id=uuid.uuid4(), slug="pc", display_name="pc", kind="ssh", ui_order=0)
    cred = Credential(name="device", credential_type="ssh_key", encrypted_data=encrypt(json.dumps({
        "private_key_pem": pem(KEY), "public_key": public(KEY), "username": "argyelan",
    })))
    chat = Chat(id=uuid.uuid4(), title="t", next_seq=1, pinned=False, agent_default=False)
    async with _s() as s:
        s.add_all([host, cred, chat])
        await s.flush()
        s.add(DeviceAccess(
            host_id=host.id, system="windows", address="race.example", account="argyelan",
            credential_id=cred.id, state="ready",
            host_key=public(asyncssh.generate_private_key("ssh-ed25519")),
        ))
        visit = DeviceVisit(
            id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, chat_title=chat.title,
            state="open", wants="access", span="hour", opened_at=NOW, until=NOW + timedelta(hours=1),
        ) if open_window else None
        if visit is not None:
            s.add(visit)
        await s.commit()
        return host, chat, visit


async def _ask(chat, host):
    async with _s() as s:
        v = DeviceVisit(
            id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, chat_title=chat.title,
            state="asked", wants="access", why="w", command="c", asked_at=NOW,
            ask_until=NOW + timedelta(hours=24),
        )
        s.add(v)
        await s.commit()
        return v


async def _rows(model):
    async with _s() as s:
        return list((await s.exec(select(model))).all())


async def _ok_gate(monkeypatch):
    calls = []
    started = asyncio.Event()
    gate = asyncio.Event()

    async def changed(session, chat_id):
        calls.append(session.in_transaction())
        if len(calls) == 1:
            started.set()
            await gate.wait()

    monkeypatch.setattr(chat_devices_state, "changed", changed)
    return started, gate


async def test_two_runs_at_once_one_device(monkeypatch):
    host, chat, visit = await _world()
    go = asyncio.Event()
    calls = []

    async def fake_run(target, script, limit_s, *, started, stop):
        calls.append(script)
        await started(1, 2)
        await go.wait()
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    results = await asyncio.gather(
        device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "one"),
        device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "two"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, device_visits.Refused) and r.reason == "busy" for r in results) == 1
    assert sum(isinstance(r, dict) for r in results) == 1
    assert len(calls) == 1
    go.set()
    for entry in list(device_visits._active.values()):
        await asyncio.wait_for(entry.task, 1)


async def test_same_id_from_two_requests_at_once(monkeypatch):
    host, chat, visit = await _world()
    go = asyncio.Event()
    calls = []

    async def fake_run(target, script, limit_s, *, started, stop):
        calls.append(script)
        await started(3, 4)
        await go.wait()
        return Ended("done", 0)

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    rid = uuid.uuid4()
    a, b = await asyncio.gather(
        device_visits.ask_or_run(chat, rid, host.slug, "w", "one"),
        device_visits.ask_or_run(chat, rid, host.slug, "w", "one"),
    )
    assert a["id"] == b["id"] == str(rid)
    assert a["state"] == b["state"] == "running"
    assert calls == ["one"]
    assert len(await _rows(DeviceRun)) == 1
    go.set()
    for entry in list(device_visits._active.values()):
        await asyncio.wait_for(entry.task, 1)


async def test_two_taps_on_one_ask_both_lengthen_one_window(monkeypatch):
    host, chat, visit = await _world(open_window=False)
    ask = await _ask(chat, host)
    started, gate = await _ok_gate(monkeypatch)
    first = asyncio.create_task(device_visits.allow(chat, host.slug, ask.id, "hour", "UTC"))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(device_visits.allow(chat, host.slug, ask.id, "hour", "UTC"))
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(r, dict) for r in results), results
    open_rows = [v for v in await _rows(DeviceVisit) if v.state == "open"]
    assert len(open_rows) == 1 and open_rows[0].id == ask.id


async def test_two_new_ids_at_once_one_wins_the_other_visit_over(monkeypatch):
    host, chat, visit = await _world(open_window=False)
    started, gate = await _ok_gate(monkeypatch)
    first = asyncio.create_task(device_visits.allow(chat, host.slug, uuid.uuid4(), "hour", "UTC"))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(device_visits.allow(chat, host.slug, uuid.uuid4(), "hour", "UTC"))
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert sum(isinstance(r, device_visits.Refused) and r.reason == "visit_over" for r in results) == 1
    assert sum(r is None or isinstance(r, dict) for r in results) == 1


async def test_tap_and_no_at_once_one_wins(monkeypatch):
    host, chat, visit = await _world(open_window=False)
    ask = await _ask(chat, host)
    started, gate = await _ok_gate(monkeypatch)
    tap = asyncio.create_task(device_visits.allow(chat, host.slug, ask.id, "hour", "UTC"))
    await asyncio.wait_for(started.wait(), 1)
    no = asyncio.create_task(device_visits.decline(chat, host.slug, ask.id))
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(tap, no, return_exceptions=True)
    assert sum(isinstance(r, device_visits.Refused) and r.reason == "visit_over" for r in results) == 1
    assert sum(r is None or isinstance(r, dict) for r in results) == 1


async def test_lock_while_a_run_begins_is_seen_in_started(monkeypatch):
    host, chat, visit = await _world()
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def fake_run(target, script, limit_s, *, started, stop):
        entered.set()
        await gate.wait()
        ok = await started(11, 12)
        return Ended("done", 0) if ok else Ended("not_sent")

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    rid = uuid.uuid4()
    task = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))
    await asyncio.wait_for(entered.wait(), 1)
    active = list(device_visits._active.values())
    async with _s() as s:
        await chat_devices.lock_device(s, host.id, True)
    gate.set()
    await asyncio.wait_for(task, 1)
    for entry in active:
        await asyncio.wait_for(entry.task, 1)
    rows = await _rows(DeviceRun)
    assert len(rows) == 1 and rows[0].holds is False and rows[0].state == "stopped"
    assert rows[0].reason == "locked"
    visits = await _rows(DeviceVisit)
    locked = [v for v in visits if v.id == visit.id][0]
    assert locked.state == "ended" and locked.ended_why == "locked"


async def test_removal_while_a_run_ends_holds_then_finalizes(monkeypatch):
    host, chat, visit = await _world()
    go = asyncio.Event()
    started_evt = asyncio.Event()

    async def fake_run(target, script, limit_s, *, started, stop):
        await started(21, 22)
        started_evt.set()
        await go.wait()
        return Ended("done", 0)

    async def no_end(target, pid, pid_started):
        return False

    monkeypatch.setattr(device_exec, "run", fake_run)
    monkeypatch.setattr(device_exec, "end", no_end)
    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.05)
    rid = uuid.uuid4()
    task = asyncio.create_task(device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))
    await asyncio.wait_for(started_evt.wait(), 1)
    active = list(device_visits._active.values())
    async with _s() as s:
        await chat_devices.end_use(s, host.id, "removed")
    go.set()
    await asyncio.wait_for(task, 1)
    for entry in active:
        await asyncio.wait_for(entry.task, 1)
    rows = await _rows(DeviceRun)
    assert rows and rows[0].holds is False and rows[0].state == "ok"
    # The device is free now: the removal may finalize.
    async with _s() as s:
        a = await s.get(DeviceAccess, host.id)
        a.state, a.removing_since = "removing", NOW
        await s.commit()
        assert await chat_devices._finalize_removal(s, host.id) is True


async def test_a_window_lengthened_during_the_round_is_not_lapsed(monkeypatch):
    host, chat, visit = await _world(open_window=False)
    window = DeviceVisit(
        id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, chat_title=chat.title,
        state="open", wants="access", span="hour", opened_at=NOW,
        until=NOW - timedelta(minutes=1),
    )
    async with _s() as s:
        s.add(window)
        await s.commit()
    async with _s() as blocker:
        row = await blocker.get(DeviceVisit, window.id, with_for_update=True)
        task = asyncio.create_task(device_visits.round_once())
        await asyncio.sleep(0.2)
        row.until = NOW + timedelta(hours=1)
        await blocker.commit()
        await asyncio.wait_for(task, 5)
    final = await _rows(DeviceVisit)
    assert final[0].state == "open" and final[0].until > NOW


async def test_a_run_ends_while_its_chat_sends_the_next_one_postgres(monkeypatch):
    """Both lock a run and the chat. Once in different orders: the end was broken off and its output lost."""
    host, chat, visit = await _world()
    for turn in range(12):
        rid = uuid.uuid4()
        async with _s() as s:
            s.add(DeviceRun(id=rid, visit_id=visit.id, host_id=host.id, command="c", limit_s=600, state="running",
                            holds=True, holds_until=NOW + timedelta(minutes=11), started_at=NOW))
            await s.commit()
        others = [device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir") for _ in range(6)]

        async def off(*_a, **_k):
            raise device_exec.Unreachable("off")

        monkeypatch.setattr(device_exec, "run", off)
        said = await asyncio.gather(device_visits._finish_run(rid, Ended("done", 0, f"out {turn}")), *others,
                                    return_exceptions=True)
        # Whoever it hits: the database has to break nobody off.
        assert not [x for x in said if isinstance(x, BaseException) and not isinstance(x, device_visits.Refused)]
        async with _s() as s:
            row = await s.get(DeviceRun, rid)
            assert (row.state, row.output, row.holds) == ("ok", f"out {turn}", False)
            for left in (await s.exec(select(DeviceRun).where(DeviceRun.holds.is_(True)))).all():
                await s.delete(left)
            await s.commit()


async def _gate_changed_after_lock(monkeypatch):
    original = chat_devices_state.changed
    calls = []
    started = asyncio.Event()
    gate = asyncio.Event()

    async def changed(session, chat_id):
        if not calls:
            calls.append(chat_id)
            started.set()
            await gate.wait()
        await original(session, chat_id)

    monkeypatch.setattr(chat_devices_state, "changed", changed)
    return started, gate


async def test_stop_and_the_end_of_a_run_at_once_postgres(monkeypatch):
    host, chat, visit = await _world()
    rid = uuid.uuid4()
    async with _s() as s:
        s.add(DeviceRun(id=rid, visit_id=visit.id, host_id=host.id, command="c", limit_s=600, state="running",
                        holds=True, holds_until=NOW + timedelta(minutes=11), started_at=NOW))
        await s.commit()
    started, gate = await _gate_changed_after_lock(monkeypatch)

    async def run_end():
        await device_visits._finish_run(rid, Ended("done", 0, "out"))
        return True

    async def stop():
        return await device_visits.stop_runs(chat)

    end = asyncio.create_task(run_end())
    await asyncio.wait_for(started.wait(), 1)
    stop_task = asyncio.create_task(stop())
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.wait_for(asyncio.gather(end, stop_task), 1)
    row = (await _rows(DeviceRun))[0]
    assert (row.state, row.output, row.holds) == ("ok", "out", False)
    assert (await _rows(DeviceVisit))[0].state == "open"


async def test_delete_and_a_yes_at_once_postgres(monkeypatch):
    host, chat, visit = await _world(open_window=False)
    ask = await _ask(chat, host)
    started, gate = await _gate_changed_after_lock(monkeypatch)

    async def tap():
        try:
            await device_visits.allow(chat, host.slug, ask.id, "hour", "UTC")
        except device_visits.Refused as exc:
            assert exc.reason == "visit_over"

    async def delete():
        async with _s() as s:
            row = await s.get(Chat, chat.id)
            await chat_record.delete_chat(s, row)
            await s.commit()

    yes = asyncio.create_task(tap())
    await asyncio.wait_for(started.wait(), 1)
    gone = asyncio.create_task(delete())
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.wait_for(asyncio.gather(yes, gone), 1)
    visits = await _rows(DeviceVisit)
    assert visits and all(v.state == "ended" and v.ended_why == "chat_deleted" for v in visits)
    assert not [v for v in visits if v.state in ("open", "asked")]


async def test_purge_while_a_run_ends_postgres(monkeypatch):
    host, chat, visit = await _world()
    ask = await _ask(chat, host)
    async with _s() as s:
        row = await s.get(DeviceVisit, ask.id)
        row.state, row.ended_at, row.ended_why = "ended", NOW, "chat_deleted"
        chat_row = await s.get(Chat, chat.id)
        chat_row.deleted_at = NOW
        send = DeviceRun(id=uuid.uuid4(), visit_id=ask.id, host_id=host.id, command="secret",
                         limit_s=600, state="running", holds=True, holds_until=NOW + timedelta(minutes=11),
                         pid=11, pid_started=12, started_at=NOW, output="old")
        s.add(send)
        await s.commit()
    rid = send.id
    started, gate = await _gate_changed_after_lock(monkeypatch)

    async def finish():
        await device_visits._finish_run(rid, Ended("done", 0, "late"))

    async def purge():
        async with _s() as s:
            row = await s.get(Chat, chat.id)
            await chat_record.purge_chat(s, row)
            await s.commit()

    done = asyncio.create_task(finish())
    await asyncio.wait_for(started.wait(), 1)
    gone = asyncio.create_task(purge())
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.wait_for(asyncio.gather(done, gone), 1)
    kept = (await _rows(DeviceRun))[0]
    assert kept.id == rid
    assert kept.command is None and kept.output is None
    assert (kept.state, kept.holds) == ("ok", False)
    assert (kept.pid, kept.pid_started) == (11, 12)
    visited = await _rows(DeviceVisit)
    assert visited and all(v.chat_id is None and v.why is None and v.command is None and v.chat_title is None
                          for v in visited)
