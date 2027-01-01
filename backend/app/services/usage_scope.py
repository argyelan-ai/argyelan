"""What the usage count reads: only Argyelan's own traffic, or everything on
this machine (the "count everything on this machine" switch).

Default (no row, or any value but ``"true"``): **only Argyelan's own
traffic** is read — its chats and agents, head runs and its own services.
Nothing outside Argyelan is opened: not the host's Claude Code transcripts
(``~/.claude/projects``), not Grok's log, not the Hermes ledger, and the box
token ledger books no hours. An install someone downloads counts what it did
itself and nothing else.

On (an admin's decision, ``PUT /api/v1/intelligence/usage-scope``): those
sources are read too, every line of them, and booked with
``origin = "terminal"`` — also what is already on disk and was not read
yet, including what was written while the switch was off. Only numbers are
stored, never content; folder
names, file paths and session ids of these sources never reach a row, the
harvest state or a log line — a keyed hash (:func:`private_key`) stands in.

Off again: reading stops. What was booked stays in the table; the views
decide what they show for the current scope.

``_should_attribute_boss_path`` (token_harvester) is NOT part of this switch:
it stays the content gate of the lead chat (transcript_chat.transcript_allowed).

Origins (``model_usage_events.origin``):
  chat      Argyelan itself: its chats and agents, head runs
  terminal  sessions on this machine outside Argyelan (Claude Code, Grok, Hermes)
  box       reserved: box traffic outside Argyelan (the box ledger keeps its
            own hourly table; nothing writes this value yet)
  service   Argyelan's own service calls (bench studio)
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.app_setting import AppSetting
from app.utils import ensure_aware

logger = logging.getLogger(__name__)

MACHINE_KEY = "usage_count_machine"
ENDED_KEY = "usage_ended_sources"

#: Keys this module owns in app_settings (channel_config skips them quietly).
USAGE_SCOPE_SETTING_FIELDS = frozenset({MACHINE_KEY, ENDED_KEY})

#: Optional source a person may end on the Insights warning. Chats are the
#: app's own core source and never end; services has no staleness warning;
#: boxes stay live because one dead box of several must always warn.
ENDABLE_SOURCES = frozenset({"terminal"})

ORIGIN_CHAT = "chat"
ORIGIN_TERMINAL = "terminal"
ORIGIN_BOX = "box"
ORIGIN_SERVICE = "service"
ORIGINS = (ORIGIN_CHAT, ORIGIN_TERMINAL, ORIGIN_BOX, ORIGIN_SERVICE)

#: Prefix of the stand-in for a private source's file path.
TERMINAL_KEY_PREFIX = "terminal:"


async def machine_enabled(session: AsyncSession) -> bool:
    """True only when an admin switched it on. Fails closed: a missing or
    unreadable row means off."""
    row = (
        await session.exec(select(AppSetting).where(AppSetting.key == MACHINE_KEY))
    ).one_or_none()
    return row is not None and (row.value or "").strip().lower() == "true"


async def scope_for(session: AsyncSession, *, admin: bool) -> str:
    """What an account may see: ``machine`` only for an admin while the
    switch is on, else ``argyelan`` (ADR-126). The one place that decides it."""
    return "machine" if admin and await machine_enabled(session) else "argyelan"


async def set_machine(session: AsyncSession, enabled: bool) -> bool:
    from datetime import timezone

    value = "true" if enabled else "false"
    if enabled and not await machine_enabled(session):
        await _arm(session, "terminal", datetime.now(timezone.utc))
    row = (
        await session.exec(select(AppSetting).where(AppSetting.key == MACHINE_KEY))
    ).one_or_none()
    if row is None:
        session.add(AppSetting(key=MACHINE_KEY, value=value))
    else:
        row.value = value
        session.add(row)
    await session.commit()
    return enabled


async def ended_sources(session: AsyncSession) -> dict[str, datetime]:
    """The optional sources a person ended, and when. One setting, one map."""
    row = (
        await session.exec(select(AppSetting).where(AppSetting.key == ENDED_KEY))
    ).one_or_none()
    if row is None or not row.value:
        return {}
    try:
        raw = json.loads(row.value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, datetime] = {}
    for source, at in raw.items():
        if source not in ENDABLE_SOURCES:
            continue
        try:
            out[source] = ensure_aware(datetime.fromisoformat(str(at)))
        except ValueError:
            continue
    return out


async def set_source_ended(session: AsyncSession, source: str, ended: bool,
                           at: datetime | None = None) -> datetime | None:
    """End an optional source at ``at``, or clear its end. Returns the stored end."""
    if source not in ENDABLE_SOURCES:
        raise ValueError(f"source cannot be ended: {source}")
    values = {name: stamp.isoformat() for name, stamp in (await ended_sources(session)).items()}
    stored: datetime | None = None
    if ended:
        stored = ensure_aware(at or datetime.now(timezone.utc))
        values[source] = stored.isoformat()
    else:
        values.pop(source, None)
    row = (
        await session.exec(select(AppSetting).where(AppSetting.key == ENDED_KEY))
    ).one_or_none()
    if row is None:
        session.add(AppSetting(key=ENDED_KEY, value=json.dumps(values)))
    else:
        row.value = json.dumps(values)
        session.add(row)
    await session.commit()
    return stored


async def mark_read(session: AsyncSession, reader: str, at: datetime) -> None:
    """A reader (``chats``, ``terminal``) finished a pass, also one that found
    nothing new: the Insights overview tells a quiet day from a broken reader
    by this, and judges "stale" by the last three intervals (``usage_reads``)."""
    from app.models.usage_read import UsageRead
    from app.utils import ensure_aware

    row = await session.get(UsageRead, reader)
    if row is None:
        row = UsageRead(reader=reader)
    elif row.measured_at is not None and at > ensure_aware(row.measured_at):
        row.prev2_gap_s = row.prev_gap_s
        row.prev_gap_s = row.gap_s
        row.gap_s = (at - ensure_aware(row.measured_at)).total_seconds()
    row.measured_at = at
    session.add(row)
    await session.commit()


async def _arm(session: AsyncSession, reader: str, at: datetime) -> None:
    """The switch went on: ``reader`` is due from now, not stale before its
    first due pass."""
    from app.models.usage_read import UsageRead

    row = await session.get(UsageRead, reader) or UsageRead(reader=reader)
    row.armed_at = at
    session.add(row)


def model_key(model: str | None) -> str:
    """One spelling per model: no case, no ``org/`` prefix. The same rule is
    in migration 0253 (SQL) and in the Insights overview."""
    return (model or "").rsplit("/", 1)[-1].lower()


#: Providers of an engine on an own box. A row is booked as local when its
#: locality says so, or when it has no locality and one of these (or none) as
#: provider; only such rows get a box. Same list in migration 0253 (a test
#: keeps both equal).
LOCAL_PROVIDERS = frozenset({"mc-openai", "lmstudio", "lm-studio", "vllm", "local", "custom", "unknown",
                             "sglang", "llamacpp"})
#: Providers known to run in the cloud. A row whose provider is in neither
#: list and whose model is on a box gets no box, but it is counted in the
#: warning of place_boxes.
CLOUD_PROVIDERS = frozenset({"anthropic", "openai", "xai", "openrouter", "ollama-cloud", "google", "gemini"})


def booked_local(provider: str | None, locality: str | None) -> bool:
    if locality is not None:
        return locality == "local"
    return provider is None or provider in LOCAL_PROVIDERS


async def box_map(session: AsyncSession) -> dict[str, object]:
    return (await _box_rules(session))[0]


async def _box_rules(session: AsyncSession) -> tuple[dict[str, object], set[str], set[str]]:
    """model key → the one box (hosts.id) that serves it. The enabled
    runtimes decide; a model no enabled runtime serves falls back to the
    disabled ones (an old recipe stays disabled when a box moves). A model on
    two boxes, or also on a cloud runtime, has no box: it cannot be known
    where an answer ran. Also returns every model key some box serves, and
    every model key some runtime serves."""
    from app.models.runtime import Runtime

    seen: dict[bool, dict[str, tuple[set, bool]]] = {True: {}, False: {}}
    for rt in (await session.exec(select(Runtime))).all():
        for ident in (rt.model_identifier, rt.lms_identifier):
            if not ident:
                continue
            hosts, cloud = seen[bool(rt.enabled)].get(model_key(ident), (set(), False))
            if rt.host_id is None:
                cloud = True
            else:
                hosts.add(rt.host_id)
            seen[bool(rt.enabled)][model_key(ident)] = (hosts, cloud)
    decided = {**seen[False], **seen[True]}
    on_a_box = {k for k, (h, _) in decided.items() if h}
    return ({k: next(iter(h)) for k, (h, cloud) in decided.items() if len(h) == 1 and not cloud}, on_a_box,
            set(decided))


async def box_for(session: AsyncSession, model: str | None, *, provider: str | None,
                  locality: str | None) -> object | None:
    """The box of one row being booked now (bench writers): the same rule as
    place_boxes."""
    if not booked_local(provider, locality):
        return None
    return (await box_map(session)).get(model_key(model))


def _hour_of(at: datetime) -> datetime:
    from app.utils import ensure_aware

    return ensure_aware(at).replace(minute=0, second=0, microsecond=0)


async def _booked_by_ledger(session: AsyncSession, hours: set[datetime]) -> dict[tuple, set]:
    """(UTC hour, model key) → the boxes whose ledger booked that model in
    that hour."""
    from app.models.runtime_token import RuntimeTokenHour

    out: dict[tuple, set] = {}
    wanted = sorted(hours)
    for i in range(0, len(wanted), 500):
        for host, at, model in (await session.exec(
            select(RuntimeTokenHour.host_id, RuntimeTokenHour.hour, RuntimeTokenHour.model).where(
                RuntimeTokenHour.hour.in_(wanted[i:i + 500]), RuntimeTokenHour.model.is_not(None))
        )).all():
            out.setdefault((_hour_of(at), model_key(model)), set()).add(host)
    return out


async def place_boxes(session: AsyncSession, since: datetime) -> int:
    """Fix the box of the rows booked since ``since`` (``box_host_id``), from
    the runtimes of this moment; a model no runtime serves any more (the box
    changed recipes since the answer) takes the one box whose ledger booked
    that model in the row's hour. Only rows booked as local; rows already
    placed are never touched, so a later change to a runtime changes nothing
    in the past. Local rows left without a box are counted in the log (no
    names): they are not taken from any box counter, so a box that served
    them shows them twice. Returns how many rows got a box."""
    from sqlalchemy import update

    from app.models.model_usage import ModelUsageEvent

    where, on_a_box, served = await _box_rules(session)
    rows = (await session.exec(
        select(ModelUsageEvent.id, ModelUsageEvent.model, ModelUsageEvent.provider,
               ModelUsageEvent.locality, ModelUsageEvent.ts).where(
            ModelUsageEvent.box_host_id.is_(None),
            ModelUsageEvent.harvested_at >= since,
        )
    )).all()
    booked = await _booked_by_ledger(session, {
        _hour_of(ts) for _id, model, provider, locality, ts in rows
        if booked_local(provider, locality) and model_key(model) not in served})
    by_box: dict[object, list] = {}
    unplaced = 0
    for row_id, model, provider, locality, ts in rows:
        if not booked_local(provider, locality):
            if locality is None and provider not in CLOUD_PROVIDERS and model_key(model) in on_a_box:
                unplaced += 1
            continue
        host = where.get(model_key(model))
        if host is None and model_key(model) not in served:
            hosts = booked.get((_hour_of(ts), model_key(model)), set())
            host = next(iter(hosts)) if len(hosts) == 1 else None
        if host is None:
            if locality == "local" or model_key(model) in on_a_box:
                unplaced += 1
            continue
        by_box.setdefault(host, []).append(row_id)
    placed = 0
    for host, ids in by_box.items():
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            await session.exec(
                update(ModelUsageEvent).where(ModelUsageEvent.id.in_(chunk)).values(box_host_id=host)
            )
            placed += len(chunk)
    await session.commit()
    if unplaced:
        logger.warning("place_boxes: %d local row(s) without a box; no box counter subtracts them", unplaced)
    return placed


def private_key(kind: str, value: str) -> str:
    """A stable stand-in for a path or session id of a source outside
    Argyelan: HMAC with the installation's server secret, so a folder name
    cannot be recovered by guessing and hashing candidates."""
    from app.services.browser_access import derive

    return derive(f"mc-usage-{kind}:{value}".encode())


def file_key(path: str) -> str:
    """``terminal:<hmac>`` — the harvest-state key and ``source_file`` of a
    file outside Argyelan. Never ends in ``.jsonl``: the count-once cleanup
    (usage_count_once.transcript_paths) does not try to open it."""
    return TERMINAL_KEY_PREFIX + private_key("file", path)


def session_key(session_id: str) -> str:
    return private_key("session", session_id)


def line_key(line_id: str) -> str:
    """Stand-in for a line key that carries a session id (Grok
    ``grok:<sid>:...``, Hermes ``hermes:<sid>``). Rows booked before keep
    their plain key; the harvester checks both, so nothing is booked twice."""
    return TERMINAL_KEY_PREFIX + private_key("line", line_id)


def _readable(path: str, *, directory: bool) -> bool:
    p = Path(path)
    ok = p.is_dir() if directory else p.is_file()
    return ok and os.access(p, os.R_OK)


async def readers(session: AsyncSession) -> list[dict[str, object]]:
    """Which outside sources this install could read when switched on.
    ``readable`` is false when the folder is not mounted into the backend —
    the normal case on a fresh install; a switch that is on would then count
    nothing from that source, and the page must say so."""
    from app.models.host import Host
    from app.models.runtime import Runtime
    from app.services.token_harvester import outside_source_paths

    paths = outside_source_paths()
    boxes = (
        await session.exec(
            select(Runtime.id)
            .join(Host, Host.id == Runtime.host_id)
            .where(
                Runtime.is_slot.is_(True),
                Runtime.host_id.isnot(None),
                Runtime.enabled.is_(True),
                Host.enabled.is_(True),
            )
            .limit(1)
        )
    ).first()
    return [
        {"id": "claude", "readable": any(_readable(p, directory=True) for p in paths["claude"])},
        {"id": "grok", "readable": _readable(paths["grok"], directory=False)},
        {"id": "hermes", "readable": _readable(paths["hermes"], directory=False)},
        {"id": "boxes", "readable": boxes is not None},
    ]
