"""Visits and runs when the database fails at the wrong moment (docs/specs/chat-devices.md): no device stays held
by a run nobody looks after, and nothing that ended is told as something else."""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

from app.services import chat_devices, device_exec, device_visits
from app.models.chat_device import DeviceRun
from app.services.device_exec import Ended
from tests.test_device_visits import NOW, _access, _chat, _host, _open, _row, _run_row, _s, on  # noqa: F401


def _broken(*_a, **_k):
    raise OperationalError("statement", {}, ConnectionResetError())


async def _ready():
    chat, host = await _chat(), await _host()
    await _access(host)
    return chat, host, await _open(chat, host)


async def _tasks_over():
    for entry in list(device_visits._active.values()):
        await asyncio.wait({entry.task}, timeout=2)
    if device_visits._background:
        await asyncio.wait(set(device_visits._background), timeout=2)


def _later(monkeypatch, seconds=11):
    monkeypatch.setattr(device_visits, "utcnow", lambda: NOW + timedelta(seconds=seconds))


async def test_an_end_is_written_again_when_the_database_breaks_it_off(monkeypatch):
    chat, host, _window = await _ready()
    real, calls = device_visits._run_changed, []

    async def once(session, statement):
        calls.append(1)
        if len(calls) == 1:
            _broken()
        return await real(session, statement)

    async def fine(target, script, limit_s, *, started, stop):
        await started(1, 2)
        return Ended("done", 0, "all of it", False, 0)

    monkeypatch.setattr(device_visits, "_run_changed", once)
    monkeypatch.setattr(device_exec, "run", fine)
    out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    assert (out["state"], out["output"], len(calls)) == ("ok", "all of it", 2)


async def test_a_fault_before_the_yes_sends_nothing_and_frees_the_device(monkeypatch):
    chat, host, _window = await _ready()
    sent = []

    async def device(target, script, limit_s, *, started, stop):
        if await started(1, 2):
            sent.append(script)
        return Ended("not_sent")

    async def broken(*_a):
        _broken()

    monkeypatch.setattr(device_visits, "_started", broken)
    monkeypatch.setattr(device_exec, "run", device)
    out = await device_visits.ask_or_run(chat, uuid.uuid4(), host.slug, "w", "dir")
    row = await _row(DeviceRun, uuid.UUID(out["id"]))
    assert (out["state"], out["reason"], row.holds, sent) == ("failed", "not_sent", False, [])


@pytest.mark.parametrize("pid, gone, want", [
    (None, None, ("failed", "not_sent", False)),
    (7, True, ("unknown", "connection_lost", False)),
    (7, False, ("unknown", "connection_lost", True)),
])
async def test_the_round_takes_over_a_run_without_a_task(monkeypatch, pid, gone, want):
    _chat_row, host, window = await _ready()
    row = await _run_row(host, window, pid=pid, pid_started=pid and 8)
    asked, woken, round_over = [], [], asyncio.Event()

    async def end(target, *numbers):
        asked.append(numbers)
        await round_over.wait()  # SQLite has one connection here, and the round still uses it
        return gone

    monkeypatch.setattr(device_exec, "end", end)
    monkeypatch.setattr(chat_devices, "wake_removal", lambda: woken.append(1))
    await device_visits.round_once()
    assert (await _row(DeviceRun, row.id)).state == "running"  # just begun
    _later(monkeypatch)
    await device_visits.round_once()
    round_over.set()
    await _tasks_over()
    row = await _row(DeviceRun, row.id)
    assert (row.state, row.reason, row.holds) == want
    assert asked == ([(7, 8)] if pid else []) and bool(woken) is bool(gone)


async def test_the_round_leaves_a_run_alone_that_has_its_task(monkeypatch):
    chat, host, _window = await _ready()
    go = asyncio.Event()

    async def slow(target, script, limit_s, *, started, stop):
        await started(1, 2)
        await go.wait()
        return Ended("done", 0, "x", False, 0)

    monkeypatch.setattr(device_visits, "END_WAIT_S", 0.02)
    monkeypatch.setattr(device_exec, "run", slow)
    rid = uuid.uuid4()
    assert (await device_visits.ask_or_run(chat, rid, host.slug, "w", "dir"))["state"] == "running"
    _later(monkeypatch, 300)
    await device_visits.round_once()
    assert (await _row(DeviceRun, rid)).state == "running"
    go.set()
    await _tasks_over()
    assert (await _row(DeviceRun, rid)).state == "ok" and rid not in device_visits._active


async def test_a_run_heard_of_before_its_task_exists_is_not_taken_away(monkeypatch):
    chat, host, _window = await _ready()
    real, rid, heard = device_visits.release_session, uuid.uuid4(), []

    async def release(session, **kw):
        await real(session, **kw)
        if not heard:  # the row can be read already, the task does not exist yet
            heard.append(None)
            heard[0] = await device_visits.ask_or_run(chat, rid, host.slug, "w", "dir")

    async def off(target, script, limit_s, *, started, stop):
        raise device_exec.Unreachable("off")

    monkeypatch.setattr(device_visits, "release_session", release)
    monkeypatch.setattr(device_exec, "run", off)
    out = await device_visits.ask_or_run(chat, rid, host.slug, "w", "dir")
    assert heard[0]["state"] == "running" and (out["state"], out["reason"]) == ("failed", "not_sent")


async def test_a_fault_between_the_row_and_its_task_does_not_hold_the_device(monkeypatch):
    chat, host, _window = await _ready()

    async def broken(*_a, **_k):
        _broken()

    monkeypatch.setattr(device_visits, "release_session", broken)
    rid = uuid.uuid4()
    with pytest.raises(OperationalError):
        await device_visits.ask_or_run(chat, rid, host.slug, "w", "dir")
    assert rid not in device_visits._active
    _later(monkeypatch)
    await device_visits.round_once()
    row = await _row(DeviceRun, rid)
    assert (row.state, row.reason, row.holds) == ("failed", "not_sent", False)


@pytest.mark.parametrize("reason, want", [(None, "stopped"), ("connection_lost", "unknown")])
async def test_a_second_end_beside_the_first_still_says_stopped(monkeypatch, reason, want):
    _chat_row, host, window = await _ready()
    row = await _run_row(host, window, state="unknown", reason=reason, stop_asked_at=NOW, pid=7, pid_started=8)

    async def end(*_a):
        return True

    monkeypatch.setattr(device_exec, "end", end)
    async with _s() as session:
        await chat_devices.end_use(session, host.id, "locked")
    row = await _row(DeviceRun, row.id)
    assert (row.state, row.holds) == (want, False)
