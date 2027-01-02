"""The ``devices`` view of a chat's state document, and the one place that
says when an ask or a window changes (docs/specs/chat-devices.md, "In the
chat's state document").

Reads MC's own rows only: ``device_visits``, ``device_runs`` and the slug of
the host. Never a device, never a key. ``why`` and ``command`` are stored
masked already and leave here as they are; no field beyond the contract is
sent.

Whoever changes an ask or a window calls :func:`changed` in the same
transaction, before commit: the document's revision moves and the open
streams wake up (the wake-up is ``signal.mark_changed``).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_device import DeviceRun, DeviceVisit
from app.models.host import Host
from app.utils import ensure_aware, utcnow

_ASK_WANTS = ("access", "more")


def _iso(at: datetime | None) -> str | None:
    if at is None:
        return None
    at = ensure_aware(at).astimezone(timezone.utc)
    return at.isoformat(timespec="microseconds")


async def open_asks(
    session: AsyncSession, *, now: datetime | None = None,
) -> dict[uuid.UUID, datetime]:
    """All open asks of all chats: chat id -> the earliest time one was asked.
    One query; an ask whose 24 hours are over is no open ask."""
    now = ensure_aware(now) if now is not None else utcnow()
    rows = (
        await session.exec(
            select(DeviceVisit.chat_id, DeviceVisit.asked_at, DeviceVisit.ask_until)
            .where(DeviceVisit.state == "asked", DeviceVisit.chat_id.is_not(None))
        )
    ).all()
    out: dict[uuid.UUID, datetime] = {}
    for chat_id, asked_at, ask_until in rows:
        if chat_id is None or ask_until is None or ensure_aware(ask_until) <= now:
            continue
        at = asked_at or ask_until
        if chat_id not in out or ensure_aware(at) < ensure_aware(out[chat_id]):
            out[chat_id] = at
    return out


async def devices_of(
    session: AsyncSession, chat_id: uuid.UUID, *, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """The devices of one chat's state document. Empty: the field is not sent.

    One query. The rows are those with an open ask, an open window, or a run
    that still holds the device: there is one per device at most, however many
    ran. Not its word decides, a run whose end nobody saw stays ``unknown``
    for good, also when the device is free again. A window or ask whose time
    is over counts as lapsed, not open."""
    now = ensure_aware(now) if now is not None else utcnow()
    rows = (
        await session.exec(
            select(DeviceVisit, Host.slug, DeviceRun.state, DeviceRun.started_at)
            .outerjoin(Host, Host.id == DeviceVisit.host_id)
            .outerjoin(DeviceRun, and_(DeviceRun.visit_id == DeviceVisit.id, DeviceRun.holds.is_(True)))
            .where(DeviceVisit.chat_id == chat_id)
            .where(or_(
                DeviceVisit.state.in_(("asked", "open")),
                DeviceRun.id.is_not(None),
            ))
        )
    ).all()

    devices: dict[Any, dict[str, Any]] = {}
    for visit, slug, run_state, run_started in rows:
        key = visit.host_id if visit.host_id is not None else ("name", visit.host_name)
        found = devices.setdefault(key, {"slug": slug, "visits": {}, "runs": []})
        found["visits"][visit.id] = visit
        if slug:
            found["slug"] = slug
        if run_state is not None:
            found["runs"].append((visit.id, run_state, run_started))

    out: list[dict[str, Any]] = []
    for found in devices.values():
        visits = found["visits"]
        open_ask = next((
            v for v in visits.values()
            if v.state == "asked" and v.ask_until is not None and ensure_aware(v.ask_until) > now
        ), None)
        open_window = next((
            v for v in visits.values()
            if v.state == "open" and v.until is not None and ensure_aware(v.until) > now
        ), None)
        runs = found["runs"]
        # Only an access that is over can have an end that is not confirmed.
        # In an open window a command runs, or its connection broke: the next
        # one still goes without a question, and the person can end it.
        ending = None
        if runs and open_window is None:
            ending = "unsure" if any(state == "unknown" for _v, state, _s in runs) else "running"
        if open_window is not None:
            base = open_window
        elif open_ask is not None:
            base = open_ask
        elif runs:
            _vid, _state, started = max(
                runs, key=lambda r: ensure_aware(r[2]) if r[2] is not None else datetime.min.replace(tzinfo=timezone.utc),
            )
            base = visits[_vid]
        else:
            continue
        ask = None
        if open_ask is not None:
            ask = {
                "visit": str(open_ask.id),
                "wants": open_ask.wants if open_ask.wants in _ASK_WANTS else "access",
                "why": open_ask.why,
                "command": open_ask.command,
                "at": _iso(open_ask.asked_at),
            }
        out.append({
            "id": str(base.host_id) if base.host_id is not None else None,
            "name": found["slug"] or base.host_name,
            "visit": str(base.id),
            "from": _iso(base.opened_at),
            "until": _iso(base.until),
            "ending": ending,
            "ask": ask,
        })
    out.sort(key=lambda d: (d["name"] or "", d["id"] or "", d["visit"]))
    return out


async def changed(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """An ask or a window of ``chat_id`` changed. Call in the same transaction
    as the change, before commit: it takes a number of the chat's change
    counter, sets ``chats.state_rev`` and calls ``signal.mark_changed``. (That
    is what ``write.say_again`` does for a state change no journal says.)"""
    from app.services.chat_core import signal, write

    # The caller's rows first, the chat last: a new row written only at the commit would be locked after the chat,
    # and whoever ends a run locks the other way round.
    await session.flush()
    await write.say_again(session, chat_id)
    signal.mark_changed(session, chat_id)
