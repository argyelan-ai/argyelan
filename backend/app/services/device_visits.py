"""Devices a chat may use, part 4: visits, windows, runs and their ends
(``docs/specs/chat-devices.md``).

One row lock order is used everywhere: ``device_access`` (``host_id``), then
``device_visits`` (``id`` ascending), then ``device_runs`` (``id`` ascending),
then ``chats`` (``id``, taken by ``chat_devices_state.changed``). No path takes
them in another order, so two changes never wait for each other.

Nothing here logs or returns a script, output, key or address. Log lines carry
ids, states and seconds only. The device gets the script as it came; the record
gets it masked.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, case, delete, event, or_, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, SessionTransaction
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.database import release_session
from app.config import settings
from app.device_names import valid_slug
from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit, RUN_LIMIT_S
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSentMessage
from app.models.credential import Credential
from app.models.host import Host
from app.services import chat_devices, chat_devices_state, device_exec, place_control
from app.services.chat_devices import Refused as _BaseRefused
from app.services.chat_messages import WITHDRAWN
from app.services.device_exec import Ended, Target
from app.services.heads.redact import mask_text
from app.utils import ensure_aware, utcnow

logger = logging.getLogger("mc.device_visits")

CODE_STATUS = {
    "bad_request": 422,
    "too_long": 422,
    "has_redaction": 422,
    "devices_off": 409,
    "device_unknown": 404,
    "run_unknown": 404,
    "id_conflict": 409,
    "visit_over": 409,
    "asked": 409,
    "declined": 409,
    "window_over": 409,
    "locked": 409,
    "busy": 409,
    "not_ready": 409,
    "no_key": 409,
    "unreachable": 503,
}

ASK_TTL = timedelta(hours=24)
KEEP = timedelta(days=90)
WHY_MAX = 200
SCRIPT_MAX = 5600
MASK = re.compile("<redacted>", re.IGNORECASE)
END_WAIT_S = 5.0
ROUND_IDLE_S = 30.0
ORPHAN_S = 10.0


class Refused(_BaseRefused):
    def __init__(self, reason: str, status: int | None = None, **more: Any) -> None:
        super().__init__(reason, status if status is not None else CODE_STATUS.get(reason, 409), **more)


# ── the run's in-process life ───────────────────────────────────────────────


@dataclass
class _Active:
    #: None from just before the run is written until its task exists.
    task: asyncio.Task | None
    stop: asyncio.Event
    lock: asyncio.Lock
    #: Under ``lock``: somebody was told that the run exists (``answered``), or it does not (``refusal``).
    result: dict[str, Any]


_active: dict[uuid.UUID, _Active] = {}
_background: set[asyncio.Task] = set()
_wake_event: asyncio.Event | None = None
_wake_loop: asyncio.AbstractEventLoop | None = None


def _wake_event_now() -> asyncio.Event:
    global _wake_event, _wake_loop
    loop = asyncio.get_running_loop()
    if _wake_event is None or _wake_loop is not loop:
        _wake_event, _wake_loop = asyncio.Event(), loop
    return _wake_event


def wake() -> None:
    try:
        _wake_event_now().set()
    except RuntimeError:
        pass


# ── small helpers ───────────────────────────────────────────────────────────


def _mask(text: str | None) -> str | None:
    return mask_text(text) if isinstance(text, str) else text


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            raise Refused("bad_request", 422) from None
    raise Refused("bad_request", 422)


def _parse_uuid(value: object) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        raise Refused("bad_request", 422)
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError):
        raise Refused("bad_request", 422) from None


def _chat_id(chat: object) -> uuid.UUID:
    if isinstance(chat, uuid.UUID):
        return chat
    if isinstance(chat, str):
        return _parse_uuid(chat)
    value = getattr(chat, "id", None)
    if isinstance(value, (uuid.UUID, str)):
        return _parse_uuid(value)
    raise Refused("bad_request", 422)


def _tz(tz: object, *, required: bool) -> ZoneInfo | None:
    if tz is None:
        if required:
            raise Refused("bad_request", 422)
        return None
    if not isinstance(tz, str) or not tz.strip():
        raise Refused("bad_request", 422)
    try:
        return ZoneInfo(tz.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise Refused("bad_request", 422) from None


def _until(now: datetime, span: str, tz: ZoneInfo | None) -> datetime:
    now = ensure_aware(now)
    hour = now + timedelta(hours=1)
    if span == "hour":
        return hour
    assert tz is not None
    local = now.astimezone(tz)
    tomorrow = local.date() + timedelta(days=1)
    midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, tzinfo=tz)
    midnight = ensure_aware(midnight.astimezone(timezone.utc))
    return max(midnight, hour)


def _found_host(host: Host | None) -> Host:
    if host is None:
        raise Refused("device_unknown", 404)
    return host


def _person_id(value: object) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError):
        return None


async def _host_by_slug(session: AsyncSession, device: object) -> Host:
    if not isinstance(device, str) or not device:
        raise Refused("bad_request", 422)
    return _found_host((await session.exec(select(Host).where(Host.slug == device))).first())


async def _host_for_person(session: AsyncSession, device: object) -> Host:
    if not isinstance(device, str) or not device:
        raise Refused("bad_request", 422)
    host = (await session.exec(select(Host).where(Host.slug == device))).first()
    if host is None:
        try:
            ident = uuid.UUID(device)
        except (ValueError, AttributeError):
            ident = None
        if ident is not None:
            host = await session.get(Host, ident)
    host = _found_host(host)
    if host.devices_hidden:
        raise Refused("device_unknown", 404)
    return host


async def _lock_visits(session: AsyncSession, host_id: uuid.UUID, chat_id: uuid.UUID) -> list[DeviceVisit]:
    return list((await session.exec(
        select(DeviceVisit)
        .where(DeviceVisit.host_id == host_id, DeviceVisit.chat_id == chat_id)
        .order_by(DeviceVisit.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).all())


async def _locked(session: AsyncSession, host: Host,
                  chat_id: uuid.UUID | None = None) -> tuple[DeviceAccess | None, list[DeviceVisit]]:
    """The one place that locks a device: access first, then its visits (id)."""
    access = await session.get(DeviceAccess, host.id, with_for_update=True, populate_existing=True)
    if access is None:
        await session.exec(select(Host).where(Host.id == host.id).with_for_update())
    rows = await _lock_visits(session, host.id, chat_id) if chat_id is not None else []
    return access, rows


async def _key_ok(session: AsyncSession, access: DeviceAccess) -> bool:
    if not access.host_key:
        return False
    credential = await session.get(Credential, access.credential_id)
    public, _private = chat_devices._credential_key(credential)
    return public is not None


def _run_view(run: DeviceRun, device: str) -> dict[str, Any]:
    seconds = None
    if run.started_at is not None and run.ended_at is not None:
        seconds = max(0, int((ensure_aware(run.ended_at) - ensure_aware(run.started_at)).total_seconds()))
    return {
        "id": str(run.id),
        "device": device,
        "state": run.state,
        "reason": run.reason,
        "exitCode": run.exit_code,
        "seconds": seconds,
        "output": _mask(run.output),
        "cut": run.output_cut,
        "masked": run.masked,
    }


async def _run_by_id(session: AsyncSession, rid: uuid.UUID, chat_id: uuid.UUID,
                     host_id: uuid.UUID, command: str, device: str) -> dict[str, Any] | None:
    existing = await session.get(DeviceRun, rid, populate_existing=True)
    if existing is None:
        return None
    view = _run_view(existing, device)
    visit = await session.get(DeviceVisit, existing.visit_id)
    if (existing.host_id != host_id or existing.command != command
            or visit is None or visit.chat_id != chat_id):
        raise Refused("id_conflict")
    return view


# ── what the device's end says ──────────────────────────────────────────────


async def _run_changed(session: AsyncSession, statement) -> bool:
    """One run UPDATE, its chat told in the same transaction, then commit."""
    hit = (await session.execute(
        statement.execution_options(synchronize_session=False).returning(DeviceRun.visit_id)
    )).first()
    if hit is None:
        await session.rollback()
        return False
    chat_id = (await session.exec(
        select(DeviceVisit.chat_id).where(DeviceVisit.id == hit[0])
    )).first()
    if chat_id is not None:
        await chat_devices_state.changed(session, chat_id)
    await session.commit()
    return True


async def _again(work: Callable[[AsyncSession], Awaitable[bool]]) -> bool:
    """One write in a session of its own, again when the database breaks it off: what the device said would be lost
    for good, and the write only hits the state it names."""
    for wait in (0.1, 0.4, 1.6, None):
        try:
            async with database.async_session_maker() as session:
                return await work(session)
        except DBAPIError as exc:
            if wait is None:
                raise
            logger.warning("device run write again kind=%s", type(exc.orig).__name__)
            await asyncio.sleep(wait)
    return False


async def _write_run(statement) -> bool:
    return await _again(lambda session: _run_changed(session, statement))


def _ended_values(ended: Ended, *, stop_asked: bool, purged: bool) -> dict[str, Any]:
    now, word = utcnow(), ended.word
    values: dict[str, Any] = {
        "output": None if purged else ended.output,
        "output_cut": bool(ended.cut),
        "masked": int(ended.masked),
    }
    if word == "done":
        failed = ended.exit_code != 0
        values |= {"state": "failed" if failed else "ok", "reason": None,
                   "exit_code": ended.exit_code, "ended_at": now, "holds": False}
    elif word == "not_sent":
        word_after = "stopped" if stop_asked else "failed"
        values |= {"state": word_after, "reason": "stopped" if stop_asked else "not_sent",
                   "exit_code": None, "ended_at": now, "holds": False}
    elif word in ("stopped", "time_limit", "no_job"):
        values |= {"state": "failed" if word == "no_job" else "stopped", "reason": _mask(word),
                   "exit_code": None, "ended_at": now, "holds": False}
    else:
        values |= {"state": "unknown", "reason": _mask(word)}
    return values


async def _apply_end(session: AsyncSession, run_id: uuid.UUID, ended: Ended) -> bool:
    row = (await session.exec(
        select(DeviceRun)
        .where(DeviceRun.id == run_id, DeviceRun.state.in_(("running", "unknown")))
        .with_for_update()
        .execution_options(populate_existing=True)
    )).first()
    if row is None:
        await session.rollback()
        return False
    visit = await session.get(DeviceVisit, row.visit_id)
    chat = await session.get(Chat, visit.chat_id) if visit is not None and visit.chat_id is not None else None
    purged = visit is None or visit.chat_id is None or chat is None or chat.purged_at is not None
    values = _ended_values(ended, stop_asked=row.stop_asked_at is not None, purged=purged)
    for name, value in values.items():
        setattr(row, name, value)
    if chat is not None:
        await chat_devices_state.changed(session, chat.id)
    await session.commit()
    return True


async def _finish_run(run_id: uuid.UUID, ended: Ended) -> None:
    """What the run's own connection said, atomically on the locked run row.
    An end line counts also when somebody had asked for the stop meanwhile
    (``unknown`` by then); nothing else ever makes an ``unknown`` run look like
    done. A chat deleted for good keeps no output that arrives afterwards."""
    await _again(lambda session: _apply_end(session, run_id, ended))
    logger.info("device run %s ended word=%s", run_id, ended.word)


async def _look_once(run_id: uuid.UUID, target: Target, pid: int | None, pid_started: int | None) -> None:
    """Ends/proves a starter from a second connection; unknown stays unknown."""
    if pid is None or pid_started is None:
        return
    try:
        gone = await device_exec.end(target, pid, pid_started)
    except Exception as exc:  # noqa: BLE001 — proof fails closed
        logger.warning("device run %s end look failed kind=%s", run_id, type(exc).__name__)
        return
    if not gone:
        return
    await _write_run(update(DeviceRun)
                     .where(DeviceRun.id == run_id, DeviceRun.state == "unknown")
                     .values(holds=False))
    logger.info("device run %s device freed, state=unknown", run_id)
    chat_devices.wake_removal()


def _task_done(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("device visit task failed kind=%s", type(task.exception()).__name__)


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_task_done)
    return task


async def _prove_stop(run_id: uuid.UUID, target: Target, pid: int, pid_started: int) -> None:
    """One second connection ended the starter and saw it gone: stopped."""
    try:
        gone = await device_exec.end(target, pid, pid_started)
    except Exception as exc:  # noqa: BLE001 — a failed look proves nothing
        logger.warning("device run %s stop proof failed kind=%s", run_id, type(exc).__name__)
        return
    if not gone:
        return
    await _write_run(update(DeviceRun)
                     .where(DeviceRun.id == run_id, DeviceRun.state.in_(("running", "unknown")),
                            DeviceRun.holds.is_(True))
                     .values(state="stopped", reason="stopped", holds=False, ended_at=utcnow()))
    logger.info("device run %s stopped, holds=false", run_id)
    chat_devices.wake_removal()


@dataclass
class _RunEnds:
    #: run id, host id, pid, pid started
    stopped: list[tuple[uuid.UUID, uuid.UUID | None, int | None, int | None]]
    lost: set[uuid.UUID]
    affected: set[uuid.UUID]
    targets: dict[uuid.UUID | None, Target | None]


async def _lock_ends(session: AsyncSession, *, now: datetime, why: str | None = None,
                     end_visits: bool = False, host_id: uuid.UUID | None = None,
                     chat_id: uuid.UUID | None = None, chat_ids: set[uuid.UUID] | None = None,
                     run_id: uuid.UUID | None = None) -> _RunEnds:
    """The one lock-ordered place that ends visits and/or marks runs to stop.
    Order: device_access (host_id), device_visits (id), device_runs (id),
    chats (id, through changed)."""
    ids = set(chat_ids or ())
    if chat_id is not None:
        ids.add(chat_id)
    host_ids: set[uuid.UUID] = {host_id} if host_id is not None else set()
    if not host_ids:
        hq = select(DeviceVisit.host_id).where(DeviceVisit.host_id.is_not(None))
        if ids:
            hq = hq.where(DeviceVisit.chat_id.in_(ids))
        host_ids.update(h for h in (await session.exec(hq)).all() if h is not None)
    accesses: dict[uuid.UUID, DeviceAccess] = {}
    if host_ids:
        rows = (await session.exec(
            select(DeviceAccess).where(DeviceAccess.host_id.in_(sorted(host_ids)))
            .order_by(DeviceAccess.host_id).with_for_update()
            .execution_options(populate_existing=True)
        )).all()
        accesses = {a.host_id: a for a in rows}

    # Only what can change: open ones, and those of a command that may still run.
    visit_q = select(DeviceVisit).where(or_(
        DeviceVisit.state.in_(("open", "asked")),
        DeviceVisit.id.in_(select(DeviceRun.visit_id).where(
            or_(DeviceRun.state == "running", DeviceRun.holds.is_(True)))),
    ))
    if ids:
        visit_q = visit_q.where(DeviceVisit.chat_id.in_(ids))
    if host_id is not None:
        visit_q = visit_q.where(DeviceVisit.host_id == host_id)
    visits = list((await session.exec(
        visit_q.order_by(DeviceVisit.id).with_for_update()
        .execution_options(populate_existing=True)
    )).all())
    visit_map = {v.id: v for v in visits}

    affected: set[uuid.UUID] = set()
    if end_visits:
        for v in visits:
            if v.state in ("open", "asked"):
                v.state, v.ended_why, v.ended_at = "ended", why, now
                if v.chat_id is not None:
                    affected.add(v.chat_id)

    run_q = select(DeviceRun)
    if run_id is not None:
        run_q = run_q.where(DeviceRun.id == run_id)
    if ids:
        run_q = run_q.where(DeviceRun.visit_id.in_(
            select(DeviceVisit.id).where(DeviceVisit.chat_id.in_(ids))))
    if host_id is not None:
        run_q = run_q.where(DeviceRun.host_id == host_id)
    if run_id is None and not ids and host_id is None:
        runs = []
    else:
        run_q = run_q.where(or_(
            DeviceRun.state == "running",
            and_(DeviceRun.state == "unknown", DeviceRun.holds.is_(True)),
        ))
        runs = list((await session.exec(
            run_q.order_by(DeviceRun.id).with_for_update()
            .execution_options(populate_existing=True)
        )).all())

    stopped: list[tuple[uuid.UUID, uuid.UUID | None, int | None, int | None]] = []
    lost: set[uuid.UUID] = set()
    for run in runs:
        visit = visit_map.get(run.visit_id)
        run.stop_asked_at = now
        if run.state == "running":
            run.state = "unknown"
        elif run.reason is not None:  # without one another end is proving it right now: both may say "stopped"
            lost.add(run.id)
        stopped.append((run.id, run.host_id, run.pid, run.pid_started))
        if visit is not None and visit.chat_id is not None:
            affected.add(visit.chat_id)

    if affected:
        from app.services import chat_devices_state as state

        for cid in sorted(affected):
            await state.changed(session, cid)
    targets = {
        hid: (chat_devices._target_of(access) if access is not None and access.host_key else None)
        for hid, access in accesses.items()
    }
    return _RunEnds(stopped=stopped, lost=lost, affected=affected, targets=targets)


async def _prove_ends(ends: _RunEnds) -> None:
    """Called outside the transaction after the end was committed: stop the
    tasks this process owns, wait at most END_WAIT_S, then end by a second
    connection. The caller never waits longer than END_WAIT_S. ``lost``: runs
    that were ``unknown`` before; seen gone, the device is free, and the word
    stays, because nobody knows how far the script came."""
    if not ends.stopped:
        return
    deadline = time.monotonic() + END_WAIT_S
    active_tasks: list[asyncio.Task] = []
    for run_id, _host_id, _pid, _pid_started in ends.stopped:
        entry = _active.get(run_id)
        if entry is not None:
            entry.stop.set()
            if entry.task is not None:
                active_tasks.append(entry.task)
    if active_tasks:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining > 0:
            await asyncio.wait(set(active_tasks), timeout=remaining)
    if not active_tasks and all(pid is None and ps is None for _r, _h, pid, ps in ends.stopped):
        chat_devices.wake_removal()
        return
    ids = [rid for rid, _h, _p, _s in ends.stopped]
    remaining_runs: list[tuple[uuid.UUID, Target, int, int]] = []
    async with database.async_session_maker() as session:
        rows = list((await session.exec(
            select(DeviceRun).where(DeviceRun.id.in_(ids))
        )).all())
        for row in rows:
            host_id = row.host_id
            if host_id is None:
                visit = await session.get(DeviceVisit, row.visit_id)
                host_id = visit.host_id if visit is not None else None
            target = ends.targets.get(host_id)
            if target is not None and row.state in ("running", "unknown") and row.holds \
                    and row.pid is not None and row.pid_started is not None:
                remaining_runs.append((row.id, target, row.pid, row.pid_started))
    if not remaining_runs:
        chat_devices.wake_removal()
        return
    tasks = {_spawn((_look_once if rid in ends.lost else _prove_stop)(rid, target, pid, ps))
             for rid, target, pid, ps in remaining_runs}
    timeout = max(0.0, deadline - time.monotonic())
    if timeout > 0:
        await asyncio.wait(tasks, timeout=timeout)
    chat_devices.wake_removal()


_PENDING_PROOF = "device_visits_pending_proof"


def _queue_proof_after_commit(session: AsyncSession, ends: _RunEnds) -> None:
    here = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    session.info.setdefault(_PENDING_PROOF, []).append((here, ends))


def _within(inner: SessionTransaction | None, outer: SessionTransaction | None) -> bool:
    while inner is not None and inner is not outer:
        inner = inner.parent
    return inner is not None


@event.listens_for(Session, "after_commit")
def _prove_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    root = session.get_transaction()
    for here, ends in session.info.pop(_PENDING_PROOF, ()):
        if _within(here, root):  # not of an earlier transaction that was closed without a commit
            _spawn(_prove_ends(ends))


@event.listens_for(Session, "after_soft_rollback")
def _drop_proof_after_rollback(session: Session, over: SessionTransaction) -> None:
    """Only what was asked inside the part that was taken back; the rest is still committed."""
    if waiting := session.info.get(_PENDING_PROOF):
        session.info[_PENDING_PROOF] = [item for item in waiting if not _within(item[0], over)]


async def end_use_in_session(session: AsyncSession, host_id: uuid.UUID, why: str, *,
                             chat_id: uuid.UUID | None = None) -> None:
    """Shuts windows/asks on one device and marks its runs to stop, commits,
    then proves their end outside the transaction."""
    await session.flush()
    ends = await _lock_ends(session, now=utcnow(), host_id=host_id, chat_id=chat_id,
                            why=why, end_visits=True)
    await session.commit()
    if ends.stopped:
        await _prove_ends(ends)


async def stop_runs(chat: object, run: object = None) -> bool:
    """Ends every running command of ``chat`` on every device (or one run),
    keeping its windows open, and proves their end. True: at least one run was
    marked to stop."""
    chat_id = _chat_id(chat)
    if run is not None and not isinstance(run, (str, uuid.UUID)) and hasattr(run, "id"):
        run = run.id
    run_id = _parse_uuid(run) if run is not None else None
    async with database.async_session_maker() as session:
        ends = await _lock_ends(session, now=utcnow(), chat_id=chat_id, run_id=run_id)
        await session.commit()
    if ends.stopped:
        await _prove_ends(ends)
    return bool(ends.stopped)


async def end_chat_deleted_in_session(session: AsyncSession, chat_ids: object) -> None:
    """For a chat hard/soft delete: ends its windows and asks with
    ``chat_deleted`` in the caller's transaction and queues proof of its runs
    after the commit, in the lock order access, visits, runs, chats."""
    ids = {cid for cid in chat_ids if cid is not None}
    if not ids:
        return
    ends = await _lock_ends(session, now=utcnow(), chat_ids=ids, why="chat_deleted", end_visits=True)
    if ends.stopped:
        _queue_proof_after_commit(session, ends)


async def forget_chat_devices(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """Purge: clears why, commands, outputs and the chat's title from the
    chat's visits and runs, before its row goes. Device, times, state and
    how it ended stay. A run that still holds its device keeps its numbers."""
    host_ids = set((await session.exec(
        select(DeviceVisit.host_id).where(DeviceVisit.chat_id == chat_id, DeviceVisit.host_id.is_not(None))
    )).all())
    if host_ids:
        (await session.exec(
            select(DeviceAccess).where(DeviceAccess.host_id.in_(sorted(host_ids)))
            .order_by(DeviceAccess.host_id).with_for_update()
            .execution_options(populate_existing=True)
        )).all()
    visits = list((await session.exec(
        select(DeviceVisit).where(DeviceVisit.chat_id == chat_id)
        .order_by(DeviceVisit.id).with_for_update()
        .execution_options(populate_existing=True)
    )).all())
    runs = list((await session.exec(
        select(DeviceRun)
        .where(DeviceRun.visit_id.in_(select(DeviceVisit.id).where(DeviceVisit.chat_id == chat_id)))
        .order_by(DeviceRun.id).with_for_update()
        .execution_options(populate_existing=True)
    )).all())
    for visit in visits:
        visit.why = None
        visit.command = None
        visit.chat_title = None
    for run in runs:
        run.command = None
        run.output = None


# ── the run ─────────────────────────────────────────────────────────────────


async def _started(run_id: uuid.UUID, target: Target, stop: asyncio.Event,
                   pid: int, pid_started: int) -> bool:
    """Stores both numbers, then looks once more at window, lock, access
    state, pinned key and stop wish in the same transaction."""
    async with database.async_session_maker() as session:
        seen = await session.get(DeviceRun, run_id)
        if seen is None:
            return False
        host_id, visit_id = seen.host_id, seen.visit_id
        access = await session.get(DeviceAccess, host_id, with_for_update=True, populate_existing=True) \
            if host_id is not None else None
        visit = await session.get(DeviceVisit, visit_id, with_for_update=True, populate_existing=True)
        run = await session.get(DeviceRun, run_id, with_for_update=True, populate_existing=True)
        if run is None:
            return False
        now = utcnow()
        reason: str | None = None
        if visit is None:
            reason = "window_over"
        elif visit.state == "open":
            if visit.until is None or ensure_aware(visit.until) <= now:
                reason = "window_over"
                visit.state, visit.ended_at, visit.ended_why = "lapsed", now, "time"
        elif visit.state == "lapsed" and visit.ended_why == "time":
            reason = "window_over"
        elif visit.ended_why == "locked":
            reason = "locked"
        else:
            reason = "stopped"
        if reason is None:
            if access is not None and access.locked:
                reason = "locked"
            elif (access is None or access.state != "ready"
                  or access.host_key != target.host_key
                  or run.stop_asked_at is not None or stop.is_set()):
                reason = "stopped"
        if reason is not None:
            await _run_changed(session, update(DeviceRun)
                               .where(DeviceRun.id == run_id, DeviceRun.state.in_(("running", "unknown")))
                               .values(pid=pid, pid_started=pid_started, state="stopped", reason=reason,
                                       holds=False, ended_at=now))
            return False
        hit = (await session.execute(
            update(DeviceRun)
            .where(DeviceRun.id == run_id, DeviceRun.state.in_(("running", "unknown")))
            .values(pid=pid, pid_started=pid_started)
            .execution_options(synchronize_session=False).returning(DeviceRun.id)
        )).first()
        await session.commit()
        return hit is not None


async def _run_task(run_id: uuid.UUID, host_id: uuid.UUID, device: str, target: Target,
                    script: str, stop: asyncio.Event, lock: asyncio.Lock,
                    result: dict[str, Any]) -> None:
    async def started(pid: int, pid_started: int) -> bool:
        try:
            return await _started(run_id, target, stop, pid, pid_started)
        except Exception as exc:  # noqa: BLE001 — without a yes nothing is sent, so the device is free at once
            logger.warning("device run %s not started kind=%s", run_id, type(exc).__name__)
            return False

    began = time.monotonic()
    try:
        ended = await device_exec.run(target, script, RUN_LIMIT_S, started=started, stop=stop)
    except (device_exec.NoKey, device_exec.Unreachable) as exc:
        refusal = Refused("no_key", 409) if isinstance(exc, device_exec.NoKey) \
            else Refused("unreachable", 503, why=exc.why)
        async with lock:
            if not result.get("answered"):
                async with database.async_session_maker() as session:
                    hit = (await session.execute(
                        delete(DeviceRun)
                        .where(DeviceRun.id == run_id, DeviceRun.state == "running", DeviceRun.pid.is_(None))
                        .execution_options(synchronize_session=False).returning(DeviceRun.visit_id)
                    )).first()
                    if hit is not None:
                        chat_id = (await session.exec(
                            select(DeviceVisit.chat_id).where(DeviceVisit.id == hit[0])
                        )).first()
                        if chat_id is not None:
                            await chat_devices_state.changed(session, chat_id)
                        await session.commit()
                    else:
                        await session.rollback()
                if hit is not None:
                    result["refusal"] = refusal
                    return
                # Ended while the device was called: the run stays and was stopped, nothing was sent.
        await _finish_run(run_id, Ended("not_sent"))
        return
    except ValueError:
        await _finish_run(run_id, Ended("not_sent"))
        return
    except Exception as exc:  # noqa: BLE001 — never leak the text
        logger.warning("device run %s failed kind=%s", run_id, type(exc).__name__)
        await _finish_run(run_id, Ended("connection_lost"))
        return
    await _finish_run(run_id, ended)
    if ended.word == "connection_lost":
        async with database.async_session_maker() as session:
            row = await session.get(DeviceRun, run_id)
            stop_asked = row is not None and row.stop_asked_at is not None
            pid, pid_started = (row.pid, row.pid_started) if row else (None, None)
        if not stop_asked and pid is not None and pid_started is not None:
            await _look_once(run_id, target, pid, pid_started)
    logger.info("device run %s done state=%s in %.1fs", run_id, ended.word, time.monotonic() - began)


async def ask_or_run(chat: object, run_id: object, device: object, why: object, script: object) -> dict[str, Any]:
    # 1 bad_request
    chat_id = _chat_id(chat)
    rid = _parse_uuid(run_id)
    if not isinstance(device, str) or not valid_slug(device):
        raise Refused("bad_request", 422)
    why_text = _text(why)
    script_text = _text(script)
    # 2 too_long
    if len(why_text.encode("utf-8")) > WHY_MAX or len(script_text.encode("utf-8")) > SCRIPT_MAX:
        raise Refused("too_long", 422)
    masked_script = _mask(script_text)
    # 3 devices_off
    if not settings.chat_devices:
        raise Refused("devices_off")

    async with database.async_session_maker() as session:
        chat_row = await session.get(Chat, chat_id)
        if chat_row is not None and chat_row.deleted_at is not None:
            raise Refused("device_unknown", 404)
        # 4 device_unknown
        host = await _host_by_slug(session, device)
        if host.devices_hidden:
            raise Refused("device_unknown", 404)
        access, visits = await _locked(session, host, chat_id)
        if access is None:
            raise Refused("device_unknown", 404)
        host_id = host.id

        # 5 id_conflict / the same run again
        view = await _run_by_id(session, rid, chat_id, host.id, masked_script, device)
        if view is not None:
            await session.rollback()
            return await _seen_again(rid, view)

        # 6 not_ready, 7 no_key, 8 locked, 9 has_redaction
        if access.state != "ready":
            raise Refused("not_ready")
        if not await _key_ok(session, access):
            raise Refused("no_key")
        if access.locked:
            raise Refused("locked")
        if MASK.search(script_text):
            raise Refused("has_redaction")

        now = utcnow()
        # 10 declined
        if await _is_declined(session, visits, chat_id, now):
            raise Refused("declined")

        # 11 an open window (the chat may run), else an open ask or no/over window
        active_windows = [v for v in visits if v.state == "open"
                          and v.until is not None and ensure_aware(v.until) > now]
        open_asks = [v for v in visits if v.state == "asked"
                     and v.ask_until is not None and ensure_aware(v.ask_until) > now]
        expired_windows = [v for v in visits if v.state == "open"
                           and v.until is not None and ensure_aware(v.until) <= now]
        expired_asks = [v for v in visits if v.state == "asked"
                        and v.ask_until is not None and ensure_aware(v.ask_until) <= now]
        windows_seen = [v for v in visits if v.opened_at is not None]
        latest_window = max(
            windows_seen,
            key=lambda v: (ensure_aware(v.opened_at), ensure_aware(v.created_at) if v.created_at else now),
        ) if windows_seen else None
        time_over = bool(expired_windows) or (
            latest_window is not None and latest_window.state == "lapsed" and latest_window.ended_why == "time"
        )
        if active_windows:
            window = active_windows[0]
            if expired_asks:
                for old in expired_asks:
                    old.state, old.ended_at, old.ended_why = "lapsed", now, "unanswered"
                await chat_devices_state.changed(session, chat_id)
        else:
            if open_asks:
                raise Refused("asked")
            for old in expired_windows:
                old.state, old.ended_at, old.ended_why = "lapsed", now, "time"
            for old in expired_asks:
                old.state, old.ended_at, old.ended_why = "lapsed", now, "unanswered"
            wants = "more" if time_over else "access"
            session.add(DeviceVisit(
                id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat_id,
                chat_title=chat_row.title if chat_row is not None else None, state="asked",
                wants=wants, why=_mask(why_text), command=masked_script, asked_at=now,
                ask_until=now + ASK_TTL, created_at=now,
            ))
            try:
                await chat_devices_state.changed(session, chat_id)
                await session.commit()
            except IntegrityError:
                await session.rollback()
                # Someone filed the ask first: the open ask never changes.
                current = (await session.exec(
                    select(DeviceVisit).where(
                        DeviceVisit.host_id == host_id, DeviceVisit.chat_id == chat_id,
                        DeviceVisit.ask_until.is_not(None),
                    ).order_by(DeviceVisit.created_at.desc())
                )).first()
                if current is not None and current.state == "asked" and current.ask_until \
                        and ensure_aware(current.ask_until) > now:
                    raise Refused("asked")
                if time_over:
                    raise Refused("window_over", asked=True)
                raise Refused("asked")
            await release_session(session, route="device_visits.ask_or_run")
            if time_over:
                raise Refused("window_over", asked=True)
            raise Refused("asked")

        # 12 busy (the unique index, not a look before)
        run = DeviceRun(
            id=rid, visit_id=window.id, host_id=host.id, command=masked_script,
            limit_s=RUN_LIMIT_S, state="running", holds=True,
            holds_until=now + timedelta(seconds=RUN_LIMIT_S + 60),
            started_at=now, created_at=now,
        )
        session.add(run)
        # Known before anybody can read the row: who hears of it meanwhile keeps it, and the round
        # never takes it for a run without a task.
        active = _Active(None, asyncio.Event(), asyncio.Lock(), {})
        mine = _active.setdefault(rid, active) is active
        try:
            await chat_devices_state.changed(session, chat_id)
            await session.commit()
        except IntegrityError:
            if mine:
                _forget(rid, active)
            await session.rollback()
            async with database.async_session_maker() as fresh:
                view = await _run_by_id(fresh, rid, chat_id, host_id, masked_script, device)
            if view is not None:
                return await _seen_again(rid, view)
            raise Refused("busy")
        except BaseException:
            _forget(rid, active)
            raise
        _active[rid] = active
        try:
            target = chat_devices._target_of(access)
            await release_session(session, route="device_visits.ask_or_run")
        except BaseException:
            _forget(rid, active)
            raise

    # The run row is committed; no DB connection is held while the device is asked.
    result = active.result
    task = asyncio.create_task(
        _run_task(rid, host_id, device, target, script_text, active.stop, active.lock, result))
    active.task = task

    def _run_done(t: asyncio.Task) -> None:
        _forget(rid, active)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("device run %s task failed kind=%s", rid, type(t.exception()).__name__)

    task.add_done_callback(_run_done)
    done, _pending = await asyncio.wait({task}, timeout=END_WAIT_S)
    if not done:
        async with active.lock:
            if result.get("refusal") is not None:
                raise result["refusal"]
            result["answered"] = True
    elif result.get("refusal") is not None:
        raise result["refusal"]
    async with database.async_session_maker() as session:
        row = await session.get(DeviceRun, rid, populate_existing=True)
        if row is not None:
            return _run_view(row, device)
    if not done:
        return {
            "id": str(rid), "device": device, "state": "running", "reason": None,
            "exitCode": None, "seconds": None, "output": None, "cut": False, "masked": 0,
        }
    raise Refused("run_unknown", 404)


def _forget(rid: uuid.UUID, active: _Active) -> None:
    if _active.get(rid) is active:
        del _active[rid]


async def _seen_again(rid: uuid.UUID, view: dict[str, Any]) -> dict[str, Any]:
    """The same number a second time. What is told once exists from then on: a device that does not answer makes the
    run ``failed`` and no longer takes it away."""
    entry = _active.get(rid)
    if entry is not None:
        async with entry.lock:
            if entry.result.get("refusal") is not None:
                raise entry.result["refusal"]
            entry.result["answered"] = True
    return view


def _iso_utc(at: datetime | None) -> str | None:
    if at is None:
        return None
    return ensure_aware(at).astimezone(timezone.utc).isoformat(timespec="microseconds")


async def _run_device(session: AsyncSession, run: DeviceRun, visit: DeviceVisit) -> str:
    host = await session.get(Host, run.host_id) if run.host_id is not None else None
    if host is not None and host.slug:
        return host.slug
    return visit.host_name if isinstance(visit.host_name, str) else ""


async def devices_for_chat(chat: object) -> list[dict[str, Any]]:
    """Ready devices with this chat's open window (or open ask), by slug."""
    chat_id = _chat_id(chat)
    if not settings.chat_devices:
        raise Refused("devices_off")
    now = utcnow()
    async with database.async_session_maker() as session:
        hosts = list((await session.exec(
            select(Host, DeviceAccess)
            .join(DeviceAccess, DeviceAccess.host_id == Host.id)
            .where(Host.devices_hidden == False, DeviceAccess.state == "ready")  # noqa: E712
            .order_by(Host.ui_order, Host.slug)
        )).all())
        out: list[dict[str, Any]] = []
        for host, _access in hosts:
            visits = list((await session.exec(
                select(DeviceVisit).where(
                    DeviceVisit.host_id == host.id, DeviceVisit.chat_id == chat_id,
                    DeviceVisit.state.in_(("open", "asked")),
                ).order_by(DeviceVisit.created_at.desc())
            )).all())
            window = next((v for v in visits if v.state == "open"
                           and v.until is not None and ensure_aware(v.until) > now), None)
            ask = next((v for v in visits if v.state == "asked"
                        and v.ask_until is not None and ensure_aware(v.ask_until) > now), None)
            chosen = window or ask
            out.append({
                "name": host.slug,
                "state": chosen.state if chosen is not None else None,
                "until": _iso_utc(window.until) if window is not None else None,
            })
        return out


async def run_for_chat(chat: object, run_id: object) -> dict[str, Any]:
    """One run of this chat; another chat's run is ``run_unknown``."""
    chat_id = _chat_id(chat)
    rid = _parse_uuid(run_id)
    if not settings.chat_devices:
        raise Refused("devices_off")
    async with database.async_session_maker() as session:
        run = await session.get(DeviceRun, rid, populate_existing=True)
        if run is None:
            raise Refused("run_unknown", 404)
        visit = await session.get(DeviceVisit, run.visit_id, populate_existing=True)
        if visit is None or visit.chat_id != chat_id:
            raise Refused("run_unknown", 404)
        device = await _run_device(session, run, visit)
        return _run_view(run, device)


async def stop_run(chat: object, run_id: object) -> dict[str, Any]:
    """Ask one run of this chat to end; answer its view after at most 5 s."""
    await run_for_chat(chat, run_id)  # not this chat's: ``run_unknown``, and nothing is touched
    await stop_runs(chat, run_id)
    return await run_for_chat(chat, run_id)


async def _is_declined(session: AsyncSession, visits: list[DeviceVisit], chat_id: uuid.UUID,
                       now: datetime) -> bool:
    """After a no or a person-ended window, until a person wrote or opened one."""
    if any(v.state == "open" and v.until is not None and ensure_aware(v.until) > now for v in visits):
        return False  # an open window still lets the chat work, no ask needed
    ended_at: datetime | None = None
    for v in visits:
        if v.ended_at is None:
            continue
        if v.state == "declined" or (v.state == "ended" and v.ended_why == "person"):
            at = ensure_aware(v.ended_at)
            if ended_at is None or at > ended_at:
                ended_at = at
    if ended_at is None:
        return False
    wrote = (await session.exec(
        select(ChatSentMessage.id).where(
            ChatSentMessage.chat_id == chat_id,
            ChatSentMessage.by_mc.is_(False),
            ChatSentMessage.origin == "operator",
            or_(ChatSentMessage.state.is_(None), ChatSentMessage.state != WITHDRAWN),
            ChatSentMessage.accepted_at > ended_at,
        ).limit(1)
    )).first()
    if wrote is not None:
        return False
    return not any(
        v.opened_at is not None and ensure_aware(v.opened_at) >= ended_at
        and v.state != "declined" and v.ended_why != "person"  # that one said no itself
        for v in visits
    )


# ── what the person says ────────────────────────────────────────────────────


async def allow(chat: object, device: object, visit: object, span: object, tz: object,
                user_id: object = None) -> dict[str, Any] | None:
    chat_id = _chat_id(chat)
    if span not in ("hour", "today"):
        raise Refused("bad_request", 422)
    vid = _parse_uuid(visit)
    zone = _tz(tz, required=(span == "today"))
    person = _person_id(user_id)
    if not settings.chat_devices:
        raise Refused("devices_off")

    tell_id: uuid.UUID | None = None
    async with database.async_session_maker() as session:
        chat_row = await session.get(Chat, chat_id)
        host = await _host_for_person(session, device)
        access, rows = await _locked(session, host, chat_id)
        if access is None or access.state != "ready":
            raise Refused("not_ready")
        if access.locked:  # else the next command would run without a question once it is unlocked
            raise Refused("locked")
        by_id = {v.id: v for v in rows}
        now = utcnow()
        open_window = next((v for v in rows if v.state == "open"
                            and v.until is not None and ensure_aware(v.until) > now), None)
        expired_windows = [v for v in rows if v.state == "open"
                           and v.until is not None and ensure_aware(v.until) <= now]
        open_ask = next((v for v in rows if v.state == "asked"
                         and v.ask_until is not None and ensure_aware(v.ask_until) > now), None)
        expired_asks = [v for v in rows if v.state == "asked"
                        and v.ask_until is not None and ensure_aware(v.ask_until) <= now]
        title = chat_row.title if chat_row is not None else None
        changed = False

        async def close_old() -> None:
            nonlocal changed
            for old in expired_windows:
                old.state, old.ended_at, old.ended_why = "lapsed", now, "time"
                changed = True
            for old in expired_asks:
                old.state, old.ended_at, old.ended_why = "lapsed", now, "unanswered"
                changed = True
            if changed:
                await session.flush()

        row = by_id.get(vid)
        if row is None:
            if await session.get(DeviceVisit, vid, populate_existing=True) is not None:
                raise Refused("visit_over")
            if open_window is not None:
                raise Refused("visit_over")
            await close_old()
            if open_ask is not None:
                open_ask.state, open_ask.ended_at, open_ask.ended_why = "ended", now, "person"
                changed = True
            until = _until(now, span, zone)
            session.add(DeviceVisit(
                id=vid, host_id=host.id, host_name=host.slug, chat_id=chat_id, chat_title=title,
                state="open", wants="access", span=span, opened_at=now, until=until,
                opened_by=person, created_at=now,
            ))
            changed = True
            tell_id = vid
        elif row.state == "asked":
            if row.ask_until is None or ensure_aware(row.ask_until) <= now:
                raise Refused("visit_over")
            until = _until(now, span, zone)
            if open_window is not None:
                if open_window.until is None or ensure_aware(open_window.until) <= now:
                    raise Refused("visit_over")
                if until > ensure_aware(open_window.until):
                    open_window.until = until
                open_window.opened_by = person
                row.state, row.ended_at, row.ended_why, row.opened_by = "ended", now, "lengthened", person
            else:
                await close_old()
                row.state, row.wants, row.span = "open", "access", span
                row.opened_at, row.until, row.opened_by = now, until, person
                row.ended_at, row.ended_why = None, None
            changed = True
            tell_id = row.id
        elif row.state == "open":
            if row.until is None or ensure_aware(row.until) <= now:
                raise Refused("visit_over")
            until = _until(now, span, zone)
            if until > ensure_aware(row.until):
                row.until = until
            row.opened_by = person
            changed = True
            tell_id = row.id
        else:
            raise Refused("visit_over")

        try:
            if changed:
                await chat_devices_state.changed(session, chat_id)  # locks the chat
                if (await session.exec(select(Chat.deleted_at).where(Chat.id == chat_id))).first() is not None:
                    await session.rollback()
                    raise Refused("visit_over")
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise Refused("visit_over") from None

    if tell_id is not None:
        # Not before the answer: the chat's computer may have to wake up first. The round makes up for it.
        _spawn(_tell_visit(tell_id, tz=zone))
    return {"visit": str(tell_id)} if tell_id is not None else None


async def decline(chat: object, device: object, visit: object, user_id: object = None) -> dict[str, Any] | None:
    chat_id = _chat_id(chat)
    vid = _parse_uuid(visit)
    if not settings.chat_devices:
        raise Refused("devices_off")
    async with database.async_session_maker() as session:
        host = await _host_for_person(session, device)
        _access, rows = await _locked(session, host, chat_id)
        seen = next((v for v in rows if v.id == vid), None)
        if seen is None:
            if await session.get(DeviceVisit, vid, populate_existing=True) is not None:
                raise Refused("visit_over")
            raise Refused("visit_over")
        now = utcnow()
        if seen.state != "asked" or seen.ask_until is None or ensure_aware(seen.ask_until) <= now:
            raise Refused("visit_over")
        seen.state, seen.ended_at, seen.ended_why = "declined", now, None
        await chat_devices_state.changed(session, chat_id)
        await session.commit()
        return {"visit": str(vid)}


async def end(chat: object, device: object, user_id: object = None) -> None:
    chat_id = _chat_id(chat)
    if not settings.chat_devices:
        raise Refused("devices_off")
    async with database.async_session_maker() as session:
        host = await _host_for_person(session, device)
        await _locked(session, host)
        await chat_devices.end_use(session, host.id, "person", chat_id=chat_id)


# ── the chat is told once ───────────────────────────────────────────────────


async def _tell_visit(visit_id: uuid.UUID, *, tz: ZoneInfo | None = None) -> bool:
    """Tells the chat once while the window is open; then sets told_at only
    when that worked. No person known: nothing said, told_at set, one line."""
    now = utcnow()
    has_place = False
    row_image = None
    async with database.async_session_maker() as session:
        visit = await session.get(DeviceVisit, visit_id)
        if visit is None or visit.told_at is not None:
            return False
        if visit.state == "open":
            if visit.until is None or ensure_aware(visit.until) <= now:
                return False
            until = visit.until
        elif visit.state == "ended" and visit.ended_why == "lengthened":
            window = (await session.exec(
                select(DeviceVisit).where(
                    DeviceVisit.chat_id == visit.chat_id,
                    DeviceVisit.host_id == visit.host_id,
                    DeviceVisit.state == "open",
                    DeviceVisit.until > now,
                    DeviceVisit.opened_at <= visit.ended_at,
                ).order_by(DeviceVisit.opened_at.desc())
            )).first()
            if window is None or window.until is None:
                return False
            until = window.until
        else:
            return False
        person = visit.opened_by
        if person is None:
            logger.info("device visit %s told=skipped no person", visit_id)
        else:
            chat = await session.get(Chat, visit.chat_id) if visit.chat_id is not None else None
            if chat is None:
                return False
            name, user_id = visit.host_name, str(person)
            message_id = str(uuid.uuid5(visit.id, "open"))
            place_id, chat_id = chat.place_id, chat.id
            if place_id is not None:
                place_row = await session.get(ChatPlace, place_id)
                if place_row is not None:
                    has_place, row_image = True, place_row.image
            if tz is None:
                text_key, when = "open_now", None
            else:
                text_key, when = "open", ensure_aware(until).astimezone(tz).strftime("%H:%M")

    if person is not None:
        if has_place:
            from app.services import places

            manager = places.manager()
            try:
                current = await manager._image_id()
                if not isinstance(current, str) or not current:
                    return False
                if row_image != current:
                    # Never in a running turn: refused busy leaves told_at
                    # empty for the round to try after the turn.
                    outcome = await manager.turn_off(place_id, wait=False, switched=True)
                    if outcome.status not in ("done", "gone"):
                        logger.info("device visit %s place off=%s waited", visit_id, outcome.status)
                        return False
            except Exception as exc:  # noqa: BLE001 — the round tries again
                logger.warning("device visit %s image check failed kind=%s", visit_id, type(exc).__name__)
                return False
        try:
            lang = await place_control.language_of(user_id)
            template = place_control.TEXTS[text_key].get(lang, place_control.TEXTS[text_key]["en"])
            text = template.format(name=name) if when is None else template.format(name=name, until=when)
            await place_control.say_as_person(
                place_id=place_id, chat_id=chat_id, user_id=user_id,
                message_id=message_id, text=text,
            )
        except Exception as exc:  # noqa: BLE001 — the round tries again, same id
            logger.warning("device visit %s tell failed kind=%s", visit_id, type(exc).__name__)
            return False
    now = utcnow()
    async with database.async_session_maker() as session:
        hit = (await session.execute(
            update(DeviceVisit)
            .where(DeviceVisit.id == visit_id, DeviceVisit.told_at.is_(None))
            .values(told_at=now)
            .execution_options(synchronize_session=False).returning(DeviceVisit.chat_id)
        )).first()
        if hit is not None and hit[0] is not None:
            await chat_devices_state.changed(session, hit[0])
            await session.commit()
        else:
            await session.rollback()
    return True


# ── one round, and the start of the app ────────────────────────────────────


async def _orphans() -> None:
    """Runs that still say ``running`` although no task of this process (the only one that runs any) has them: the
    database was away when their end was to be written. Without a process number nothing was ever sent, and the
    device is free; with one nobody saw the end, and the device is asked once. Somebody may have asked for the
    stop before this round: then the word is ``unknown`` without a reason (a restored backup gives one, and there
    a missing number proves nothing)."""
    stopped_unsent = and_(DeviceRun.state == "unknown", DeviceRun.reason.is_(None), DeviceRun.pid.is_(None))
    async with database.async_session_maker() as session:
        rows = (await session.exec(
            select(DeviceRun, DeviceAccess)
            .outerjoin(DeviceAccess, DeviceAccess.host_id == DeviceRun.host_id)
            .where(or_(DeviceRun.state == "running", stopped_unsent), DeviceRun.holds.is_(True),
                   DeviceRun.started_at <= utcnow() - timedelta(seconds=ORPHAN_S))
        )).all()
        found = [(run.id, run.pid, run.pid_started,
                  chat_devices._target_of(access) if access is not None and access.host_key else None)
                 for run, access in rows]
    for run_id, pid, pid_started, target in found:
        if run_id in _active:
            continue
        still = update(DeviceRun).where(DeviceRun.id == run_id, DeviceRun.state == "running")
        if pid is None:
            await _write_run(still.where(DeviceRun.pid.is_(None))
                             .values(state="failed", reason="not_sent", holds=False, ended_at=utcnow()))
            await _write_run(update(DeviceRun).where(DeviceRun.id == run_id, stopped_unsent, DeviceRun.holds.is_(True))
                             .values(state="stopped", reason="stopped", holds=False, ended_at=utcnow()))
        elif await _write_run(still.values(state="unknown", reason="connection_lost")) and target is not None:
            _spawn(_look_once(run_id, target, pid, pid_started))
        logger.warning("device run %s had no task any more", run_id)


async def _lapse(session: AsyncSession, condition, why: str, now: datetime,
                 state: str = "lapsed") -> set[uuid.UUID]:
    """Closes what is over; returns the chats. In the order of the ids, and a
    row somebody holds waits for the next round."""
    ids = list((await session.exec(
        select(DeviceVisit.id).where(condition).order_by(DeviceVisit.id).with_for_update(skip_locked=True)
    )).all())
    rows = (await session.execute(
        update(DeviceVisit).where(DeviceVisit.id.in_(ids), condition)
        .values(state=state, ended_at=now, ended_why=why)
        .execution_options(synchronize_session=False).returning(DeviceVisit.chat_id)
    )).all() if ids else []
    return {row[0] for row in rows if row[0] is not None}


async def round_once() -> None:
    """Lapsed windows and asks, released runs, untold messages, old records."""
    if not settings.chat_devices:
        return
    now = utcnow()
    async with database.async_session_maker() as session:
        affected = await _lapse(session, and_(DeviceVisit.state == "open", DeviceVisit.until <= now), "time", now)
        affected |= await _lapse(session, and_(DeviceVisit.state == "asked", DeviceVisit.ask_until <= now),
                                 "unanswered", now)
        # A yes to a chat nobody had let in yet can cross with its deleting: neither sees the other.
        affected |= await _lapse(session, and_(
            DeviceVisit.state.in_(("open", "asked")),
            DeviceVisit.chat_id.in_(select(Chat.id).where(Chat.deleted_at.is_not(None))),
        ), "chat_deleted", now, state="ended")
        over = (await session.execute(
            update(DeviceRun)
            .where(DeviceRun.holds.is_(True), DeviceRun.holds_until <= now)
            .values(holds=False,
                    state=case((DeviceRun.state == "running", "unknown"), else_=DeviceRun.state))
            .execution_options(synchronize_session=False).returning(DeviceRun.visit_id)
        )).all()
        if over:
            chat_ids = (await session.exec(
                select(DeviceVisit.chat_id).where(DeviceVisit.id.in_([r[0] for r in over]))
            )).all()
            affected.update(c for c in chat_ids if c is not None)
        cutoff = now - KEEP
        old_ids = list((await session.exec(
            select(DeviceVisit.id).where(DeviceVisit.created_at < cutoff)
        )).all())
        for i in range(0, len(old_ids), 500):
            part = old_ids[i:i + 500]
            await session.exec(delete(DeviceVisit).where(DeviceVisit.id.in_(part))
                               .execution_options(synchronize_session=False))
            await session.exec(delete(DeviceRun).where(DeviceRun.visit_id.in_(part))
                               .execution_options(synchronize_session=False))
        old_runs = list((await session.exec(
            select(DeviceRun.id).where(DeviceRun.created_at < cutoff)
        )).all())
        for i in range(0, len(old_runs), 500):
            await session.exec(delete(DeviceRun).where(DeviceRun.id.in_(old_runs[i:i + 500]))
                               .execution_options(synchronize_session=False))
        for cid in sorted(affected):
            await chat_devices_state.changed(session, cid)
        await session.commit()

    await _orphans()

    # messages not told yet: only while the window they belong to is open
    async with database.async_session_maker() as session:
        now = utcnow()
        open_rows = list((await session.exec(
            select(DeviceVisit).where(
                DeviceVisit.told_at.is_(None),
                DeviceVisit.state == "open",
                DeviceVisit.until > now,
            )
        )).all())
        open_pairs = set((await session.exec(
            select(DeviceVisit.chat_id, DeviceVisit.host_id).where(
                DeviceVisit.state == "open", DeviceVisit.until > now,
            )
        )).all())
        lengthened = list((await session.exec(
            select(DeviceVisit.id, DeviceVisit.chat_id, DeviceVisit.host_id).where(
                DeviceVisit.told_at.is_(None),
                DeviceVisit.state == "ended",
                DeviceVisit.ended_why == "lengthened",
            )
        )).all())
    candidates = [v.id for v in open_rows]
    candidates += [vid for vid, chat_id, host_id in lengthened if (chat_id, host_id) in open_pairs]
    for visit_id in candidates:
        await _tell_visit(visit_id)


async def _look_all(items: list[tuple[uuid.UUID, Target, int | None, int | None]]) -> None:
    await asyncio.gather(*(_look_once(*item) for item in items))


async def startup() -> None:
    """At the start: the tables are written now, the looking is a background
    task. Switch off: everything open is ended, nothing is asked."""
    now = utcnow()
    to_check: list[tuple[uuid.UUID, Target, int | None, int | None]] = []
    try:
        async with database.async_session_maker() as session:
            affected: set[uuid.UUID] = set()
            if settings.chat_devices:
                rows = list((await session.exec(
                    select(DeviceRun).where(DeviceRun.state == "running")
                )).all())
                for run in rows:
                    run.state, run.reason = "unknown", "restarted"
                    visit = await session.get(DeviceVisit, run.visit_id)
                    if visit is not None and visit.chat_id is not None:
                        affected.add(visit.chat_id)
                    if run.host_id is not None and run.pid is not None and run.pid_started is not None:
                        access = await session.get(DeviceAccess, run.host_id)
                        if access is not None:
                            to_check.append((run.id, chat_devices._target_of(access),
                                             run.pid, run.pid_started))
            else:
                visits = list((await session.exec(
                    select(DeviceVisit).where(DeviceVisit.state.in_(("asked", "open")))
                )).all())
                for v in visits:
                    v.state, v.ended_at, v.ended_why = "ended", now, "switched_off"
                    if v.chat_id is not None:
                        affected.add(v.chat_id)
                runs = list((await session.exec(
                    select(DeviceRun).where(DeviceRun.state == "running")
                )).all())
                for run in runs:
                    run.state, run.reason = "unknown", "restarted"
                    visit = await session.get(DeviceVisit, run.visit_id)
                    if visit is not None and visit.chat_id is not None:
                        affected.add(visit.chat_id)
            for cid in sorted(affected):
                await chat_devices_state.changed(session, cid)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 — never blocks boot
        logger.error("device visits startup failed kind=%s", type(exc).__name__)
        return
    if to_check:
        _spawn(_look_all(to_check))


async def round_loop(tick_s: float | None = None) -> None:
    while True:
        event = _wake_event_now()
        event.clear()
        try:
            await round_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("device visits round failed kind=%s", type(exc).__name__)
        timeout = tick_s if tick_s is not None else ROUND_IDLE_S
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            pass
