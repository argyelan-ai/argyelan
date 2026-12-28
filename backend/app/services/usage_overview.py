"""The Insights overview: one answer for the whole page.

``GET /api/v1/intelligence/overview`` (shapes: frontend-v2/src/lib/insights.ts).

Scope. ``argyelan`` holds the rows with ``origin`` ``chat`` and ``service``;
``machine`` adds ``terminal`` (the operator's sessions on this machine, Grok
and Hermes included) and the boxes. The router picks ``machine`` only for an
admin while the usage-scope switch is on (ADR-125); everyone else gets
``argyelan``. A row without an origin counts as ``chat``, as the 0252
backfill placed every row it could not name.

One measure. ``tokens`` are the written ones (output) everywhere, so the head,
the map and the lists can never disagree. ``list_usd`` is the stored list
price of the row (input, cache and output), ``null`` when none of the rows in
it has a price, otherwise the sum of the ones that do. Paid money
(``paid_usd``, ``paid_week_usd``: the live voice today) is never part of it.

Boxes. What a box wrote that Argyelan did not book itself: the box's own
counter (``runtime_token_hours.generated_tokens``) minus every local row that
ran on it (chat, terminal and service alike), per UTC hour, never below 0.
Which box a row ran on: the runtimes table ties a model id to a host; a row
counts against a box when it is local and its model is served by a runtime on
that box. Boxes that serve the same model are one pool. Rows on a box without
a counter (nothing reads it) are never taken from another one. Counting starts
at the hour the box was first seen; nothing before is subtracted.

The hour edge. The ledger books a delta in the hour it was read in, a row
carries the time of its answer, so one answer can land in two neighbouring
hours (row 08:59, box reading 09:00, or the box read part of a long answer
before the row was written). A shortfall in one hour (rows above the counter)
first takes back what the hour before showed as box-only, then is carried
into the next hour, but never more than that hour's own rows: one hour of
slack each way, no older shortfall eats later traffic. Box traffic has no
model in the ledger: it is listed as model ``unknown`` (local, no price).

The sums add up: the sources (``services`` included) = the days of this week
= the models, for cloud and local, tokens and list price; and the running
week in ``weeks`` = those days. Days end at midnight in ``tz``; the query
groups by UTC hour (see usage_baseline), so a clock change moves a whole hour.

Fresh. ``measured_at`` is the last successful reading, also one that found
nothing new (``usage_reads`` for chats and the terminal, the ledger state for
the boxes). ``stale``: a reader that should have answered and missed three
rounds. A box whose host or every runtime is switched off is not expected to
answer; a reader behind the switch is not part of the ``argyelan`` answer.

Never in the answer: a title, a folder, a session id or a source file.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.model_usage import ModelUsageEvent
from app.models.runtime import Runtime
from app.models.runtime_token import RuntimeTokenCounter, RuntimeTokenHour
from app.models.secret import Secret
from app.models.usage_read import UsageRead
from app.models.voice_live_call import VoiceLiveCall
from app.services.usage_baseline import (
    MAX_DAYS,
    MAX_WEEKS,
    _hour_at,
    _hour_bucket,
    _local_midnight,
    _model_locality,
    iso_week_label,
    week_starts,
    zone,
)
from app.services.usage_scope import ORIGIN_BOX, ORIGIN_CHAT, ORIGIN_SERVICE, ORIGIN_TERMINAL
from app.utils import ensure_aware, utcnow

SCOPES = ("argyelan", "machine")
ARGYELAN_ORIGINS = frozenset({ORIGIN_CHAT, ORIGIN_SERVICE})
SOURCE_OF_ORIGIN = {ORIGIN_CHAT: "chats", ORIGIN_TERMINAL: "terminal", ORIGIN_BOX: "boxes",
                    ORIGIN_SERVICE: "services"}
SOURCES = {"argyelan": ("chats", "services"), "machine": ("chats", "terminal", "boxes", "services")}

#: The harvester runs every fifth watchdog round (30 s): one pass per 150 s.
HARVEST_EVERY_S = 150
MISSED_ROUNDS = 3
BOX_MODEL = "unknown"

_SIDES = ("cloud", "local")


def _slice() -> dict[str, Any]:
    return {"tokens": 0, "list_usd": None}


def _pair() -> dict[str, dict[str, Any]]:
    return {"cloud": _slice(), "local": _slice()}


def _put(target: dict, tokens: int, usd: float | None) -> None:
    target["tokens"] += tokens
    if usd is not None:
        target["list_usd"] = (target["list_usd"] or 0.0) + usd


def _rounded(pair: dict) -> dict:
    return {side: {"tokens": s["tokens"],
                   "list_usd": round(s["list_usd"], 6) if s["list_usd"] is not None else None}
            for side, s in pair.items()}


def _as_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_aware(value)
    return ensure_aware(datetime.fromisoformat(str(value)))


def _first_full_day(at: datetime, tzinfo) -> date:
    local = at.astimezone(tzinfo)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return local.date() if local == midnight else local.date() + timedelta(days=1)


# ── rows ──────────────────────────────────────────────────────────────────


async def _rows(session: AsyncSession, start: datetime):
    """Rows since ``start`` per UTC hour × origin × locality × model."""
    hour = _hour_bucket(session)
    return (
        await session.exec(
            select(
                hour,
                ModelUsageEvent.origin,
                ModelUsageEvent.locality,
                ModelUsageEvent.model,
                func.sum(ModelUsageEvent.output_tokens).label("out"),
                func.sum(ModelUsageEvent.cost_usd).label("cost"),
                func.count(ModelUsageEvent.cost_usd).label("priced"),
                func.max(ModelUsageEvent.ts).label("last_ts"),
            )
            .where(ModelUsageEvent.ts >= start)
            .group_by(hour, ModelUsageEvent.origin, ModelUsageEvent.locality, ModelUsageEvent.model)
        )
    ).all()


# ── boxes ─────────────────────────────────────────────────────────────────


def net_hours(box: list[int], rows: list[int]) -> list[int]:
    """Box-only tokens per hour from the counter and the rows of consecutive
    hours (see the module docstring, "The hour edge")."""
    out: list[int] = []
    carry = 0
    for b, r in zip(box, rows):
        x = b - r + carry
        if x < 0 and out and out[-1] > 0:
            take = min(out[-1], -x)
            out[-1] -= take
            x += take
        out.append(max(0, x))
        carry = max(min(0, x), -r)
    return out


async def _box_only(session: AsyncSession, rows, local_of, start: datetime, now: datetime
                    ) -> dict[datetime, int]:
    """UTC hour → tokens only the boxes saw (summed over all pools)."""
    counters = (await session.exec(select(RuntimeTokenCounter))).all()
    if not counters:
        return {}
    first_seen: dict = {}
    for c in counters:
        seen = ensure_aware(c.first_seen_at)
        first_seen[c.host_id] = min(first_seen.get(c.host_id, seen), seen)

    # model id → the counted boxes that serve it; boxes sharing a model are one pool
    serving: dict[str, set] = {}
    for rt in (await session.exec(select(Runtime).where(Runtime.host_id.is_not(None)))).all():
        if rt.host_id not in first_seen:
            continue
        for ident in (rt.model_identifier, rt.lms_identifier):
            if ident:
                serving.setdefault(ident.lower(), set()).add(rt.host_id)
    pool_of = {h: h for h in first_seen}

    def root(h):
        while pool_of[h] != h:
            h = pool_of[h]
        return h

    for hosts in serving.values():
        first, *rest = sorted(hosts, key=str)
        for h in rest:
            pool_of[root(h)] = root(first)
    pool_start = {}
    for h, seen in first_seen.items():
        p = root(h)
        hour = seen.replace(minute=0, second=0, microsecond=0)
        pool_start[p] = min(pool_start.get(p, hour), hour)

    box: dict = {}
    for row in (await session.exec(
        select(RuntimeTokenHour.host_id, RuntimeTokenHour.hour,
               func.sum(RuntimeTokenHour.generated_tokens))
        .where(RuntimeTokenHour.hour >= start)
        .group_by(RuntimeTokenHour.host_id, RuntimeTokenHour.hour)
    )).all():
        if row[0] in pool_of:
            key = (root(row[0]), _hour_at(row[1]))
            box[key] = box.get(key, 0) + int(row[2] or 0)

    taken: dict = {}
    for r in rows:
        if not local_of(r):
            continue
        hosts = serving.get(r.model.lower())
        if not hosts:
            continue
        p = root(next(iter(hosts)))
        at = _hour_at(r.hour)
        taken[(p, at)] = taken.get((p, at), 0) + int(r.out or 0)

    now_hour = now.replace(minute=0, second=0, microsecond=0)
    out: dict[datetime, int] = {}
    for p, begin in pool_start.items():
        # Nothing before the pool's first reading is taken from it.
        hour = max(begin, start.replace(minute=0, second=0, microsecond=0))
        hours = []
        while hour <= now_hour:
            hours.append(hour)
            hour += timedelta(hours=1)
        only = net_hours([box.get((p, h), 0) for h in hours], [taken.get((p, h), 0) for h in hours])
        for h, v in zip(hours, only):
            if v:
                out[h] = out.get(h, 0) + v
    return out


async def _box_reading(session: AsyncSession, now: datetime) -> tuple[datetime | None, bool]:
    """(measured_at, stale) of the boxes. A box is expected to answer while
    its host and at least one of its runtimes are on."""
    from app.config import settings

    counters = (await session.exec(select(RuntimeTokenCounter))).all()
    if not counters:
        return None, False
    hosts_on = {h.id for h in (await session.exec(select(Host).where(Host.enabled.is_(True)))).all()}
    serving = {rt.host_id for rt in (await session.exec(
        select(Runtime).where(Runtime.enabled.is_(True), Runtime.host_id.is_not(None)))).all()}
    last: dict = {}
    for c in counters:
        at = ensure_aware(c.updated_at)
        last[c.host_id] = max(last.get(c.host_id, at), at)
    expected = [at for h, at in last.items() if h in hosts_on and h in serving]
    if not expected:
        return max(last.values()), False
    oldest = min(expected)
    limit = MISSED_ROUNDS * max(1, int(settings.runtime_token_flush_interval or 300))
    return oldest, (now - oldest).total_seconds() > limit


async def _read_at(session: AsyncSession, reader: str, now: datetime) -> tuple[datetime | None, bool]:
    row = await session.get(UsageRead, reader)
    at = _as_dt(row.measured_at) if row is not None else None
    stale = at is None or (now - at).total_seconds() > MISSED_ROUNDS * HARVEST_EVERY_S
    return at, stale


# ── services ──────────────────────────────────────────────────────────────


def _unmeasured(sid: str, name: str) -> dict:
    return {"id": sid, "name": name, "measured": False, "measured_at": None,
            "tokens": None, "list_usd": None, "paid_usd": None}


async def _services(session: AsyncSession, week_start: datetime, now: datetime,
                    bench: dict | None) -> tuple[list[dict], float | None]:
    """The services of this week, and the money they billed (None: none measured)."""
    from app.config import settings
    from app.services.ai_provider_config import insights_provider_key

    out: list[dict] = []
    paid: float | None = None

    calls = (await session.exec(
        select(VoiceLiveCall).where(VoiceLiveCall.started_at >= week_start,
                                    VoiceLiveCall.started_at <= now)
    )).all()
    if settings.voice_live_enabled or calls:
        paid = round(sum(float(c.cost_usd or 0.0) for c in calls), 4)
        seen = [_as_dt(c.last_seen_at) for c in calls if c.last_seen_at is not None]
        out.append({"id": "voice", "name": "Live voice", "measured": True,
                    "measured_at": max(seen).isoformat() if seen else None,
                    "tokens": None, "list_usd": None, "paid_usd": paid})

    if bench is not None:
        tokens = bench["cloud"]["tokens"] + bench["local"]["tokens"]
        usd = None
        for side in _SIDES:
            if bench[side]["list_usd"] is not None:
                usd = (usd or 0.0) + bench[side]["list_usd"]
        out.append({"id": "bench", "name": "Benchmarks", "measured": True,
                    "measured_at": bench["last"].isoformat() if bench["last"] else None,
                    "tokens": tokens, "list_usd": round(usd, 6) if usd is not None else None,
                    "paid_usd": None})

    has_dictation_key = (await session.exec(
        select(Secret.id).where(Secret.key == "elevenlabs_api_key"))).first() is not None
    if has_dictation_key:
        out.append(_unmeasured("dictation", "Dictation"))
    if insights_provider_key() == "ollama_cloud":
        out.append(_unmeasured("ollama_cloud", "Ollama Cloud"))
    return out, paid


# ── the answer ────────────────────────────────────────────────────────────


async def compute_overview(
    session: AsyncSession,
    *,
    scope: str,
    days: int = 371,
    weeks: int = 12,
    tz: str | None = None,
    now: datetime | None = None,
) -> dict:
    """The whole page (module docstring). ``tz`` unknown → ValueError."""
    from app.services import model_catalog

    if scope not in SCOPES:
        raise ValueError(f"unknown scope: {scope}")
    machine = scope == "machine"
    tzinfo = zone(tz)
    now = ensure_aware(now) if now is not None else utcnow()
    days = max(1, min(int(days), MAX_DAYS))
    today = now.astimezone(tzinfo).date()
    first_day = today - timedelta(days=days - 1)
    mondays = week_starts(weeks, now, tzinfo)
    monday = today - timedelta(days=today.weekday())
    start = _local_midnight(min(first_day, mondays[0]), tzinfo)
    week_start = _local_midnight(monday, tzinfo)

    day_pairs: dict[date, dict] = {}
    week_pairs = {m: _pair() for m in mondays}
    sources = {sid: _pair() for sid in SOURCES[scope]}
    models: dict[tuple[str, str], dict] = {}
    bench: dict | None = None

    def book(day: date, side: str, tokens: int, usd: float | None, source: str, model: str,
             last: datetime | None = None) -> None:
        nonlocal bench
        _put(day_pairs.setdefault(day, _pair())[side], tokens, usd)
        m = day - timedelta(days=day.weekday())
        if m in week_pairs:
            _put(week_pairs[m][side], tokens, usd)
        if monday <= day <= today:
            _put(sources[source][side], tokens, usd)
            _put(models.setdefault((model, side), _slice()), tokens, usd)
            if source == "services":
                if bench is None:
                    bench = {**_pair(), "last": None}
                _put(bench[side], tokens, usd)
                if last is not None and (bench["last"] is None or last > bench["last"]):
                    bench["last"] = last

    local_models = await _model_locality(session)

    def local_of(r) -> bool:
        if r.locality in _SIDES:
            return r.locality == "local"
        return r.model.lower() in local_models

    rows = await _rows(session, start)
    for r in rows:
        origin = r.origin or ORIGIN_CHAT
        if not machine and origin not in ARGYELAN_ORIGINS:
            continue
        day = _hour_at(r.hour).astimezone(tzinfo).date()
        usd = float(r.cost or 0.0) if int(r.priced or 0) > 0 else None
        book(day, "local" if local_of(r) else "cloud", int(r.out or 0), usd,
             SOURCE_OF_ORIGIN.get(origin, "chats"), r.model, _as_dt(r.last_ts))

    if machine:
        for hour, tokens in (await _box_only(session, rows, local_of, start, now)).items():
            book(hour.astimezone(tzinfo).date(), "local", tokens, None, "boxes", BOX_MODEL)

    services, paid = await _services(session, week_start, now, bench)

    readings = {"chats": await _read_at(session, "chats", now), "services": (None, False)}
    if machine:
        readings["terminal"] = await _read_at(session, "terminal", now)
        readings["boxes"] = await _box_reading(session, now)

    complete_since = None
    if machine:
        began = [
            _as_dt((await session.exec(select(func.min(ModelUsageEvent.ts))
                                       .where(ModelUsageEvent.origin == ORIGIN_TERMINAL))).first()),
            _as_dt((await session.exec(select(func.min(RuntimeTokenCounter.first_seen_at)))).first()),
        ]
        began = [b for b in began if b is not None]
        if began:
            complete_since = _first_full_day(max(began), tzinfo).isoformat()

    names = await model_catalog.known_display_names()
    model_list = [
        {"model": model, "name": names.get(model), "where": side, "tokens": s["tokens"],
         "list_usd": round(s["list_usd"], 6) if s["list_usd"] is not None else None}
        for (model, side), s in models.items()
    ]
    model_list.sort(key=lambda m: (-m["tokens"], m["model"], m["where"]))

    return {
        "generated_at": now.isoformat(),
        "tz": tz or "UTC",
        "scope": scope,
        "complete_since": complete_since,
        "paid_week_usd": paid,
        "days": [{"date": (first_day + timedelta(days=i)).isoformat(),
                  **_rounded(day_pairs.get(first_day + timedelta(days=i), _pair()))}
                 for i in range(days)],
        "weeks": [{"week": iso_week_label(m), "week_start": m.isoformat(), **_rounded(week_pairs[m])}
                  for m in mondays],
        "sources": [{"id": sid, **_rounded(pair), "measured_at":
                     readings[sid][0].isoformat() if readings[sid][0] else None,
                     "stale": readings[sid][1]}
                    for sid, pair in sources.items()],
        "services": services,
        "models": model_list,
    }
