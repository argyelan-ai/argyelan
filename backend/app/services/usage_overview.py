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
counter (``runtime_token_hours.generated_tokens``) minus every row that ran on
it (chat, terminal and service alike), per UTC hour, never below 0. Which box
a row ran on is fixed on the row when it is booked (``box_host_id``,
usage_scope.place_boxes); this module reads only that, so renaming, moving or
deleting a runtime later changes nothing in the past. A row without a box is
never taken from a counter. Counting starts at the hour the box was first
seen.

The hour edge. The ledger books a delta in the hour it was read in, a row
carries the time of its answer, so one answer can land in two neighbouring
hours. Rule: an hour's own shortfall (its rows above its counter) is used
once — first against the box-only tokens of the hour before, the rest against
the next hour — and an inherited shortfall is never carried further. An
hour the box counted only in part (it worked while the switch was off:
``runtime_token_hours.uncounted``; or the hour of its first reading) keeps
its rows from its own count, but its shortfall is dropped: it is the
uncounted part, not an answer across the edge. Box
traffic is listed under the model the box booked in that hour
(``runtime_token_hours.model``). The rows on a box are taken first from the
box's count of their own model in that hour; only what is left of them is
taken from what is left of the box (by the hour-edge rule), shared over its
models in proportion. Fields: the whole prompt (box minus rows), its cached
part (never more than the prompt left) and the written tokens; no money
without tokens. List price: ``match_price`` valid at that hour (also under
the name without its ``org/`` prefix), (prompt − cached) × input + cached ×
cache read + written × output. An hour whose cache counter is 0 although
prompts came takes the box's cache ratio of that UTC week, else of the
nearest week that has one; a box that never had a cache counter has no
price there (not the full one). No model, or a price whose fields are all 0
("no marginal cost" is not what the work is worth): ``list_usd`` stays null
for that part, and so does a local row stored at 0.

``sources[boxes].estimate`` (always present on ``boxes``) is null, or, for
this week, ``inferred_usd`` (list price of box parts whose model was taken
from the chats nearby), ``cache_guessed_usd`` (of parts with a week's cache
ratio) and ``unpriced_tokens`` (prompt and written tokens of parts without a
price), all three set. The two amounts overlap (one part can be both), so
they are never added up. ``box_models_known_since`` (top level, machine
scope) is the first whole day on which every box hour has a model read when
booking (engine or slot runtime); box amounts before it are estimated, and
nothing is promised for the days after it (the page says "model known
since", never "measured"). Null = no such day yet.

``models[].parts``: what a model's ``list_usd`` is made of, one entry per kind
of token that occurred (``PART_KINDS``; writes to the cache have two prices).
The kinds are read from the split stored on each row (ADR-127,
token_harvester.cost_columns) and, for a box, from its three fields; nothing is
priced here. They add up to ``list_usd`` exactly: what rounding leaves over goes to the
largest. ``usd_per_million`` only when every row paid the same rate, never an
average. ``parts`` is left out when the split of one priced row is not known,
or a box never had a cache counter.

No path is ever shown as a model name: the answer keeps the last part of a
name that looks like a path (``/…``, ``~…``, ``.…``, ``C:\…``, or more than
one ``/``), for box hours and chat rows alike.
Without a model the traffic is listed as ``unknown``.

The sums add up: the sources (``services`` included) = the days of this week
= the models, for cloud and local, tokens and list price; and the running
week in ``weeks`` = those days. Days end at midnight in ``tz``; the query
groups by UTC hour (see usage_baseline), so a clock change moves a whole hour.

Period. With ``from`` and ``to`` (calendar days in ``tz``, both included)
``sources``, ``models``, ``services`` and ``paid_week_usd`` speak of those
days instead of the running week; ``days``, ``weeks``, ``complete_since``,
``box_models_known_since`` and each source's ``measured_at`` and ``stale``
are not touched (they speak of now). ``period`` names the asked days, or is
null without them. A box hour is worked out over the same fixed range, so a
day's box numbers never depend on the asked period. A model's spelling is
chosen by the most tokens over the whole window, with or without a period, so
a day and its week always name the same model alike.

Fresh. ``measured_at`` is the last successful reading, also one that found
nothing new (``usage_reads`` for chats and the terminal, the ledger state for
the boxes). ``stale``: three passes missed, measured in the source's own
rhythm (the median of its last three intervals; the terminal is judged by the
chats' rhythm, both are read in the same pass; a box never faster than
``runtime_token_flush_interval``). Without a known rhythm nothing is stale. A source just switched on counts from that moment. A box whose host or
every runtime is switched off is not expected to answer; a reader behind the
switch is not part of the ``argyelan`` answer.

Days end at midnight in ``tz`` to the hour: rows and box hours are grouped by
UTC hour, so in a zone with a half or quarter hour offset (Kolkata, Kathmandu)
the first 30 or 45 minutes after midnight still count to the day before.

Who sees money. Paid amounts and the service entries ``voice``,
``dictation`` and ``ollama_cloud`` only for an admin; for every other account
they are left out and ``paid_week_usd`` is null.

Never in the answer: a title, a folder, a session id or a source file.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func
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
from app.services.usage_scope import ORIGIN_BOX, ORIGIN_CHAT, ORIGIN_SERVICE, ORIGIN_TERMINAL, ended_sources, model_key
from app.utils import ensure_aware, utcnow

SCOPES = ("argyelan", "machine")
ARGYELAN_ORIGINS = frozenset({ORIGIN_CHAT, ORIGIN_SERVICE})
SOURCE_OF_ORIGIN = {ORIGIN_CHAT: "chats", ORIGIN_TERMINAL: "terminal", ORIGIN_BOX: "boxes",
                    ORIGIN_SERVICE: "services"}
SOURCES = {"argyelan": ("chats", "services"), "machine": ("chats", "terminal", "boxes", "services")}

MISSED_ROUNDS = 3
BOX_MODEL = "unknown"

_SIDES = ("cloud", "local")

#: The kinds of tokens a provider prices apart (``PartKind`` in insights.ts).
PART_KINDS = ("answer", "fresh", "cache_read", "cache_write_1h", "cache_write_5m")
#: Two rates (USD per token) closer than this are one: 0.000001 USD per million.
_SAME_RATE = 1e-12


class PeriodError(ValueError):
    """The asked period is not one range inside the days window."""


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


@dataclass
class _Kind:
    """One kind of token of a model (or of a group of its rows)."""
    tokens: int
    usd: float | None        # None: none of it has a price
    low: float | None = None   # lowest and highest rate paid, USD per token
    high: float | None = None
    unpriced: bool = False   # some of it has no price

    def add(self, other: _Kind) -> None:
        self.tokens += other.tokens
        if other.usd is not None:
            self.usd = (self.usd or 0.0) + other.usd
        self.low = min((v for v in (self.low, other.low) if v is not None), default=None)
        self.high = max((v for v in (self.high, other.high) if v is not None), default=None)
        self.unpriced = self.unpriced or other.unpriced

    @property
    def usd_per_million(self) -> float | None:
        """The one rate all of it was paid at; None: no price or more than one."""
        if self.unpriced or self.low is None or self.high is None:
            return None
        if self.high - self.low > max(_SAME_RATE, 1e-6 * self.high):
            return None
        return round(max(0.0, self.high) * 1_000_000, 6)


def _parts(kinds: dict[str, _Kind], list_usd: float | None) -> list[dict[str, Any]]:
    """The parts of the answer; their money adds up to the rounded
    ``list_usd`` to the last digit (counted in millionths of a dollar)."""
    kinds = {kind: kinds[kind] for kind in PART_KINDS if kind in kinds and kinds[kind].tokens > 0}
    # The hair above keeps 1.30 at 1.30 when the sum came out as 1.2999999999.
    micros = {kind: int(max(0.0, k.usd) * 1_000_000 + 1e-3) for kind, k in kinds.items() if k.usd is not None}
    if micros and list_usd is not None:
        micros[max(micros, key=micros.__getitem__)] += round(list_usd * 1_000_000) - sum(micros.values())
    return [{"kind": kind, "tokens": k.tokens, "usd_per_million": k.usd_per_million,
             "list_usd": micros[kind] / 1_000_000 if kind in micros else None}
            for kind, k in kinds.items()]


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


def _kind_columns() -> list:
    """Per kind of token: its tokens, its money, the lowest and the highest rate."""
    e = ModelUsageEvent
    one_hour = func.coalesce(e.cache_write_1h_tokens, 0)
    kinds = {
        "answer": (e.output_tokens, e.cost_usd - e.cost_fresh_usd - e.cost_cache_read_usd
                   - e.cost_cache_write_5m_usd - e.cost_cache_write_1h_usd),
        "fresh": (e.input_tokens, e.cost_fresh_usd),
        "cache_read": (e.cache_read_tokens, e.cost_cache_read_usd),
        "cache_write_1h": (one_hour, e.cost_cache_write_1h_usd),
        "cache_write_5m": (e.cache_write_tokens - one_hour, e.cost_cache_write_5m_usd),
    }
    columns = []
    for kind, (tokens, usd) in kinds.items():
        rate = case((tokens > 0, usd / tokens))
        columns += [func.sum(tokens).label(f"{kind}_tokens"), func.sum(usd).label(f"{kind}_usd"),
                    func.min(rate).label(f"{kind}_low"), func.max(rate).label(f"{kind}_high")]
    return columns


def _row_kinds(r, usd: float | None) -> dict[str, _Kind] | None:
    """The kinds of one group of rows; None: the split of a priced row is not known."""
    if usd is not None and r.priced > r.split:
        return None
    kinds = {}
    for kind in PART_KINDS:
        tokens = int(getattr(r, f"{kind}_tokens") or 0)
        if tokens <= 0:
            continue
        money = getattr(r, f"{kind}_usd")
        if usd is None or money is None:
            kinds[kind] = _Kind(tokens, None, unpriced=True)
        else:
            kinds[kind] = _Kind(tokens, float(money), getattr(r, f"{kind}_low"), getattr(r, f"{kind}_high"),
                                unpriced=r.n > r.priced)
    return kinds


async def _rows(session: AsyncSession, start: datetime, now: datetime):
    """Rows from ``start`` up to ``now`` per UTC hour × origin × locality ×
    model × box. A row dated after ``now`` is in no day and no week."""
    hour = _hour_bucket(session)
    return (
        await session.exec(
            select(
                hour,
                ModelUsageEvent.origin,
                ModelUsageEvent.locality,
                ModelUsageEvent.model,
                ModelUsageEvent.box_host_id,
                func.sum(ModelUsageEvent.output_tokens).label("out"),
                func.sum(ModelUsageEvent.input_tokens + ModelUsageEvent.cache_write_tokens).label("uncached"),
                func.sum(ModelUsageEvent.cache_read_tokens).label("cached"),
                func.sum(ModelUsageEvent.cost_usd).label("cost"),
                func.count(ModelUsageEvent.cost_usd).label("priced"),
                func.count(case((ModelUsageEvent.cost_usd > 0, 1))).label("priced_above_0"),
                func.count(ModelUsageEvent.cost_fresh_usd).label("split"),
                func.count().label("n"),
                func.max(ModelUsageEvent.ts).label("last_ts"),
                *_kind_columns(),
            )
            .where(ModelUsageEvent.ts >= start, ModelUsageEvent.ts <= now)
            .group_by(hour, ModelUsageEvent.origin, ModelUsageEvent.locality, ModelUsageEvent.model,
                      ModelUsageEvent.box_host_id)
        )
    ).all()


# ── boxes ─────────────────────────────────────────────────────────────────


def net_hours(box: list[int], rows: list[int], cut: list[bool] | None = None) -> list[int]:
    """Box-only tokens per hour from the counter and the rows of consecutive
    hours (module docstring, "The hour edge"): an hour's own shortfall is used
    once, back then forward; an inherited one goes no further. The shortfall
    of an hour the box counted only in part (``cut``) is dropped."""
    out: list[int] = []
    carry = 0
    for k, (b, r) in enumerate(zip(box, rows)):
        surplus = max(0, b - r)
        own = 0 if cut and cut[k] else max(0, r - b)
        surplus -= min(carry, surplus)
        if own and out and out[-1] > 0:
            take = min(out[-1], own)
            out[-1] -= take
            own -= take
        out.append(surplus)
        carry = own
    return out


#: How a box hour's model is known: read when booking, or taken once from
#: the chats on that box (migration 0253) — the latter is an estimate.
MEASURED_SOURCES = frozenset({"engine", "runtime"})


@dataclass
class BoxPart:
    """One model's share of a box hour, after the rows on the box are taken off."""
    hour: datetime
    model: str | None
    tokens: int          # written tokens only the box saw
    prompt: int          # prompt tokens (cached part included) only the box saw
    usd: float | None    # list price of the three fields; None = no model, no price or no cache share known
    inferred: bool       # model taken from the chats nearby
    cache_guessed: bool  # the hour had no cache counter: a week's ratio was used
    kinds: dict[str, _Kind] | None  # None: no cache share known, so no split either


def _list_price(model: str | None, at: datetime, prices) -> dict | None:
    """The price valid at ``at`` (also under the name without its ``org/``
    prefix); one whose fields are all 0 is no list price ("Lokal …" rows say
    "no marginal cost", not what the work is worth)."""
    from app.services.token_harvester import match_price

    if not model:
        return None
    price = match_price(model, at, prices) or match_price(shown_model(model), at, prices)
    if not price and "/" in model:
        price = match_price(model.rsplit("/", 1)[-1], at, prices)
    if not price or not (price["input_per_mtok"] or price["output_per_mtok"] or price["cache_read_per_mtok"]):
        return None
    return price


def shown_model(model: str | None) -> str | None:
    """A name that looks like a file path keeps its last part (no folders in
    the answer): ``/a/b/M``, ``~/M``, ``./M``, ``C:\\a\\M`` or ``x/y/M``. An
    ``org/model`` id stays as it is."""
    if not model:
        return model
    if "\\" in model or model.startswith(("/", "~", ".")) or model.count("/") > 1 or (
            len(model) > 1 and model[1] == ":"):
        return model.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or model
    return model


def _week_of(at: datetime) -> datetime:
    day = at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def _split(total: int, weights: list[int]) -> list[int]:
    """``total`` over ``weights`` in proportion, summing exactly to ``total``."""
    whole = sum(weights)
    if not whole:
        return [total] + [0] * (len(weights) - 1) if weights else []
    parts = [total * w // whole for w in weights]
    parts[-1] += total - sum(parts)
    return parts


def _cache_ratio(ratios: dict, host, week: datetime) -> float | None:
    """The box's cache share of that UTC week; a week without any cache counter
    takes the nearest week that has one (the earlier on a tie); never one: None."""
    own = ratios.get((host, week))
    if own:
        return own[0] / own[1]
    near = sorted((abs((w - week).days), w) for (h, w) in ratios if h == host)
    if not near:
        return None
    c, p = ratios[(host, near[0][1])]
    return c / p


async def _box_parts(session: AsyncSession, rows, start: datetime, now: datetime) -> list[BoxPart]:
    """What only the boxes saw, per hour and model, with its list price
    (module docstring, "Boxes"). Per counted box and hour, the rows are first
    taken from the box's count of their own model; what is left of the rows
    is then taken from what is left of the box (``net_hours``, across hours),
    shared over its models in proportion. Fields: the whole prompt, the
    cached part (never more than the prompt left) and the written tokens."""
    from app.models.model_usage import ModelPrice

    first_seen: dict = {}
    partly: set = set()  # (host, hour) the box counted only in part
    for c in (await session.exec(select(RuntimeTokenCounter))).all():
        at = ensure_aware(c.first_seen_at)
        seen = at.replace(minute=0, second=0, microsecond=0)
        first_seen[c.host_id] = min(first_seen.get(c.host_id, seen), seen)
        if at != seen:
            partly.add((c.host_id, seen))
    if not first_seen:
        return []
    partly |= {(host, _hour_at(at)) for host, at in (await session.exec(
        select(RuntimeTokenHour.host_id, RuntimeTokenHour.hour).where(RuntimeTokenHour.uncounted.is_(True))
    )).all()}

    # host → hour → model key → [model, measured, prompt, cached, generated]
    booked: dict = {}
    ratios: dict = {}  # (host, UTC week) → [cached, prompt] of hours with a cache counter
    counted = [(host, _hour_at(at), model, source, int(p or 0), int(c or 0), int(g or 0))
               for host, at, model, source, p, c, g in (await session.exec(
                   select(RuntimeTokenHour.host_id, RuntimeTokenHour.hour, RuntimeTokenHour.model,
                          RuntimeTokenHour.model_source, func.sum(RuntimeTokenHour.prompt_tokens),
                          func.sum(RuntimeTokenHour.cached_tokens), func.sum(RuntimeTokenHour.generated_tokens))
                   .group_by(RuntimeTokenHour.host_id, RuntimeTokenHour.hour, RuntimeTokenHour.model,
                             RuntimeTokenHour.model_source)
               )).all() if host in first_seen]
    for host, at, _m, _s, p, c, _g in counted:
        if p and c:
            w = ratios.setdefault((host, _week_of(at)), [0, 0])
            w[0] += c
            w[1] += p
    for host, at, model, source, p, c, g in counted:
        if at < start.replace(minute=0, second=0, microsecond=0):
            continue
        key = model_key(model) if model else None
        part = booked.setdefault(host, {}).setdefault(at, {}).setdefault(key, [model, True, 0, 0, 0, False, False])
        part[1] = part[1] and source in MEASURED_SOURCES
        # cache counter 0 in spite of prompts: a week's ratio, marked; none at all: no price
        if p and not c:
            ratio = _cache_ratio(ratios, host, _week_of(at)) if ratios else None
            if ratio is None:
                part[6] = True
            else:
                c = min(p, round(p * ratio))
                part[5] = True
        part[2] += p
        part[3] += c
        part[4] += g

    taken: dict = {}  # (host, hour) → model key → [prompt, cached, written]
    for r in rows:
        if r.box_host_id in first_seen:
            t = taken.setdefault((r.box_host_id, _hour_at(r.hour)), {}).setdefault(
                model_key(r.model) if r.model else None, [0, 0, 0])
            cached = int(r.cached or 0)
            t[0] += int(r.uncached or 0) + cached
            t[1] += cached
            t[2] += int(r.out or 0)

    prices = (await session.exec(select(ModelPrice))).all()
    now_hour = now.replace(minute=0, second=0, microsecond=0)
    out: list[BoxPart] = []
    for host, begin in first_seen.items():
        # Nothing before the box's first reading is taken from it.
        hour = max(begin, start.replace(minute=0, second=0, microsecond=0))
        hours = []
        while hour <= now_hour:
            hours.append(hour)
            hour += timedelta(hours=1)
        mine = booked.get(host, {})
        left_box, left_rows, rest = [], [], []
        for h in hours:
            parts = mine.get(h, {})
            rws = {k: list(v) for k, v in taken.get((host, h), {}).items()}
            remain = {}
            for key, part in parts.items():
                own = rws.get(key) if key is not None else None
                got = [part[2], part[3], part[4]]
                if own:
                    for f in range(3):
                        a = min(got[f], own[f])
                        got[f] -= a
                        own[f] -= a
                remain[key] = got
            rest.append(remain)
            left_box.append([sum(v[f] for v in remain.values()) for f in range(3)])
            # Cache the rows report above the box's own count of their model
            # is dropped: never taken from another model or the next hour.
            left_rows.append([sum(v[0] for v in rws.values()), 0, sum(v[2] for v in rws.values())])
        cut = [(host, h) in partly for h in hours]
        nets = [net_hours([b[f] for b in left_box], [r[f] for r in left_rows], cut) for f in range(3)]
        for k, h in enumerate(hours):
            parts = mine.get(h)
            if not parts:
                continue
            keys = list(parts)
            shares = [_split(nets[f][k], [rest[k][key][f] for key in keys]) for f in range(3)]
            for n, key in enumerate(keys):
                model, measured, _p, _c, _g, guessed, no_cache = parts[key]
                prompt, written = shares[0][n], shares[2][n]
                if not (prompt or written):
                    continue
                cached = min(shares[1][n], prompt)
                price = None if no_cache else _list_price(model, h, prices)
                usd = None if price is None else (
                    (prompt - cached) * price["input_per_mtok"] + cached * price["cache_read_per_mtok"]
                    + written * price["output_per_mtok"]) / 1_000_000
                kinds = None if no_cache else {
                    kind: _Kind(n_tokens, None, unpriced=True) if price is None else _Kind(
                        n_tokens, n_tokens * price[field] / 1_000_000, price[field] / 1_000_000, price[field] / 1_000_000)
                    for kind, n_tokens, field in (("answer", written, "output_per_mtok"),
                                                  ("fresh", prompt - cached, "input_per_mtok"),
                                                  ("cache_read", cached, "cache_read_per_mtok"))
                    if n_tokens
                }
                out.append(BoxPart(hour=h, model=model, tokens=written, prompt=prompt, usd=usd,
                                   inferred=bool(model) and not measured, cache_guessed=guessed, kinds=kinds))
    return out


async def _box_only(session: AsyncSession, rows, start: datetime, now: datetime) -> dict[datetime, int]:
    """UTC hour → written tokens only the boxes saw (summed over all boxes)."""
    out: dict[datetime, int] = {}
    for part in await _box_parts(session, rows, start, now):
        if part.tokens:
            out[part.hour] = out.get(part.hour, 0) + part.tokens
    return out


def _rhythm(*gaps: float | None) -> float | None:
    """The source's own pass length: the median of its last three intervals,
    so one odd interval (a pause of hours, a quick extra pass) moves nothing."""
    known = [g for g in gaps if g]
    return statistics.median(known) if known else None


def _stale(last: datetime | None, rhythm: float | None, now: datetime) -> bool:
    if last is None or rhythm is None:
        return False
    return (now - last).total_seconds() > MISSED_ROUNDS * rhythm


async def _box_reading(session: AsyncSession, now: datetime) -> tuple[datetime | None, bool]:
    """(measured_at, stale) of the boxes. A box is expected to answer while
    its host and at least one of its runtimes are on; stale after three of
    its own intervals without a reading."""
    from app.config import settings

    flush = int(settings.runtime_token_flush_interval or 0)
    counters = (await session.exec(select(RuntimeTokenCounter))).all()
    if not counters:
        return None, False
    hosts_on = {h.id for h in (await session.exec(select(Host).where(Host.enabled.is_(True)))).all()}
    serving = {rt.host_id for rt in (await session.exec(
        select(Runtime).where(Runtime.enabled.is_(True), Runtime.host_id.is_not(None)))).all()}
    last: dict = {}
    for c in counters:
        at = ensure_aware(c.updated_at)
        if c.host_id not in last or at > last[c.host_id][0]:
            rhythm = _rhythm(c.gap_s, c.prev_gap_s, c.prev2_gap_s)
            # never below the configured interval (a start just before the
            # full hour books twice within seconds)
            last[c.host_id] = (at, max(rhythm or 0.0, float(flush)) or None)
    expected = [v for h, v in last.items() if h in hosts_on and h in serving]
    if not expected:
        return max(at for at, _ in last.values()), False
    at, rhythm = min(expected, key=lambda v: v[0])
    return at, _stale(at, rhythm, now)


async def _readings(session: AsyncSession, now: datetime, machine: bool) -> dict:
    chats = await session.get(UsageRead, "chats")
    chats_at = _as_dt(chats.measured_at) if chats is not None else None
    chats_rhythm = _rhythm(chats.gap_s, chats.prev_gap_s, chats.prev2_gap_s) if chats is not None else None
    placed = await session.get(UsageRead, "placed")  # set on every pass, also without an agent folder
    pass_rhythm = chats_rhythm or (_rhythm(placed.gap_s, placed.prev_gap_s, placed.prev2_gap_s) if placed else None)
    out = {"chats": (chats_at, _stale(chats_at, chats_rhythm, now)), "services": (None, False)}
    if machine:
        term = await session.get(UsageRead, "terminal")
        at = _as_dt(term.measured_at) if term is not None else None
        armed = _as_dt(term.armed_at) if term is not None else None
        since = max((t for t in (at, armed) if t is not None), default=None)
        # Read in the same pass as the chats: their rhythm is its rhythm (its
        # own intervals stretch over every time the switch was off).
        out["terminal"] = (at, _stale(since, pass_rhythm, now))
        out["boxes"] = await _box_reading(session, now)
    return out


async def _still_ended(session: AsyncSession, now: datetime) -> dict[str, datetime]:
    """Ended sources that have not brought new data after their end yet."""
    ended = await ended_sources(session)
    if "terminal" in ended:
        hit = (await session.exec(
            select(ModelUsageEvent.id)
            .where(ModelUsageEvent.origin == ORIGIN_TERMINAL,
                   ModelUsageEvent.ts > ended["terminal"], ModelUsageEvent.ts <= now)
            .limit(1)
        )).first()
        if hit is not None:
            ended.pop("terminal")
    return ended


# ── services ──────────────────────────────────────────────────────────────


def _unmeasured(sid: str, name: str) -> dict:
    return {"id": sid, "name": name, "measured": False, "measured_at": None,
            "tokens": None, "list_usd": None, "paid_usd": None}


async def _services(session: AsyncSession, start: datetime, end_midnight: datetime, now: datetime,
                    bench: dict | None, admin: bool) -> tuple[list[dict], float | None]:
    """The services of the asked range, and the money they billed (None: none
    measured). Money and which accounts are set up: admins only. A call at the
    next local midnight is not part of the day before."""
    from app.config import settings
    from app.services.ai_provider_config import insights_provider_key

    out: list[dict] = []
    paid: float | None = None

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
    if not admin:
        return out, None

    calls_stmt = select(VoiceLiveCall).where(VoiceLiveCall.started_at >= start)
    if end_midnight <= now:
        calls_stmt = calls_stmt.where(VoiceLiveCall.started_at < end_midnight)
    else:
        calls_stmt = calls_stmt.where(VoiceLiveCall.started_at <= now)
    calls = (await session.exec(calls_stmt)).all()
    if settings.voice_live_enabled or calls:
        paid = round(sum(float(c.cost_usd or 0.0) for c in calls), 4)
        seen = [_as_dt(c.last_seen_at) for c in calls if c.last_seen_at is not None]
        out.append({"id": "voice", "name": "Live voice", "measured": True,
                    "measured_at": max(seen).isoformat() if seen else None,
                    "tokens": None, "list_usd": None, "paid_usd": paid})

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
    date_from: date | None = None,
    date_to: date | None = None,
    now: datetime | None = None,
    admin: bool = False,
) -> dict:
    """The whole page (module docstring). ``tz`` unknown → ValueError.
    ``from`` and ``to`` (both or neither) select calendar days in ``tz``;
    an invalid range raises PeriodError (a ValueError).
    ``admin``: the money and the services set up (module docstring)."""
    from app.services import model_catalog

    if scope not in SCOPES:
        raise ValueError(f"unknown scope: {scope}")
    machine = scope == "machine"
    tzinfo = zone(tz)
    now = ensure_aware(now) if now is not None else utcnow()
    days = max(1, min(int(days), MAX_DAYS))
    today = now.astimezone(tzinfo).date()
    first_day = today - timedelta(days=days - 1)
    if (date_from is None) != (date_to is None):
        raise PeriodError("from and to must be given together")
    period: dict[str, str] | None = None
    if date_from is not None:
        if date_from > date_to:
            raise PeriodError("from is after to")
        if date_to > today:
            raise PeriodError("to is after today")
        if date_from < first_day:
            raise PeriodError("from is before the first day of the window")
        period = {"from": date_from.isoformat(), "to": date_to.isoformat()}
    mondays = week_starts(weeks, now, tzinfo)
    monday = today - timedelta(days=today.weekday())
    start = _local_midnight(min(first_day, mondays[0]), tzinfo)
    week_start = _local_midnight(monday, tzinfo)

    if period is not None:
        def in_scope(day: date) -> bool:
            return date_from <= day <= date_to
        services_start = _local_midnight(date_from, tzinfo)
        services_end_midnight = _local_midnight(date_to + timedelta(days=1), tzinfo)
    else:
        def in_scope(day: date) -> bool:
            return monday <= day <= today
        services_start = week_start
        services_end_midnight = _local_midnight(today + timedelta(days=1), tzinfo)

    day_pairs: dict[date, dict] = {}
    week_pairs = {m: _pair() for m in mondays}
    sources = {sid: _pair() for sid in SOURCES[scope]}
    models: dict[tuple[str, str], dict] = {}
    model_kinds: dict[tuple[str, str], dict[str, _Kind] | None] = {}  # None: a split is missing
    spelling: dict[str, dict[str, int]] = {}  # model key → spelling → tokens
    bench: dict | None = None

    def book(day: date, side: str, tokens: int, usd: float | None, source: str, raw_model: str,
             kinds: dict[str, _Kind] | None, last: datetime | None = None) -> None:
        nonlocal bench
        model = shown_model(raw_model)
        _put(day_pairs.setdefault(day, _pair())[side], tokens, usd)
        m = day - timedelta(days=day.weekday())
        if m in week_pairs:
            _put(week_pairs[m][side], tokens, usd)
        key = model_key(model)
        # One spelling for a model over the whole window, with or without a
        # period: a day and its week never call the same model differently.
        spelled = spelling.setdefault(key, {})
        spelled[model] = spelled.get(model, 0) + tokens
        if in_scope(day):
            _put(sources[source][side], tokens, usd)
            _put(models.setdefault((key, side), _slice()), tokens, usd)
            known = model_kinds.setdefault((key, side), {})
            if kinds is None:
                model_kinds[(key, side)] = None
            elif known is not None:
                for kind, k in kinds.items():
                    known.setdefault(kind, _Kind(0, None)).add(k)
            if source == "services":
                if bench is None:
                    bench = {**_pair(), "last": None}
                _put(bench[side], tokens, usd)
                if last is not None and (bench["last"] is None or last > bench["last"]):
                    bench["last"] = last

    local_models = {model_key(m) for m in await _model_locality(session)}

    def local_of(r) -> bool:
        if r.box_host_id is not None:
            return True
        if r.locality in _SIDES:
            return r.locality == "local"
        return model_key(r.model) in local_models

    rows = await _rows(session, start, now)
    for r in rows:
        origin = r.origin or ORIGIN_CHAT
        if not machine and origin not in ARGYELAN_ORIGINS:
            continue
        day = _hour_at(r.hour).astimezone(tzinfo).date()
        local = local_of(r)
        # A stored 0 for a local model is "no list price known", not a price.
        usd = float(r.cost or 0.0) if int((r.priced_above_0 if local else r.priced) or 0) > 0 else None
        book(day, "local" if local else "cloud", int(r.out or 0), usd,
             SOURCE_OF_ORIGIN.get(origin, "chats"), r.model, _row_kinds(r, usd), _as_dt(r.last_ts))

    estimate = {"inferred_usd": 0.0, "cache_guessed_usd": 0.0, "unpriced_tokens": 0}
    if machine:
        for part in await _box_parts(session, rows, start, now):
            day = part.hour.astimezone(tzinfo).date()
            book(day, "local", part.tokens, part.usd, "boxes", part.model or BOX_MODEL, part.kinds)
            if in_scope(day):
                if part.usd is None:
                    estimate["unpriced_tokens"] += part.prompt + part.tokens
                else:
                    estimate["inferred_usd"] += part.usd if part.inferred else 0.0
                    estimate["cache_guessed_usd"] += part.usd if part.cache_guessed else 0.0

    services, paid = await _services(session, services_start, services_end_midnight, now, bench, admin)
    readings = await _readings(session, now, machine)
    ended = await _still_ended(session, now) if machine else {}
    for sid in ended:
        if sid in readings:
            at, _ = readings[sid]
            readings[sid] = (at, False)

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

    known_since = None
    if machine:
        first = (await session.exec(select(func.min(RuntimeTokenHour.hour))
                                    .where(RuntimeTokenHour.model_source.in_(MEASURED_SOURCES)))).first()
        if first is not None:
            # The first whole day in ``tz`` on which every box hour has a model
            # read when booking; nothing is promised for the days after it.
            unknown_days = {
                _hour_at(h).astimezone(tzinfo).date()
                for h, src in (await session.exec(
                    select(RuntimeTokenHour.hour, RuntimeTokenHour.model_source)
                    .where(RuntimeTokenHour.hour >= first))).all()
                if src not in MEASURED_SOURCES
            }
            day = _first_full_day(_hour_at(first), tzinfo)
            while day <= today and day in unknown_days:
                day += timedelta(days=1)
            known_since = day.isoformat() if day <= today else None

    names = await model_catalog.known_display_names()
    def spelled(key: str) -> str:
        # The spelling with the most tokens; ties by name, so the answer is stable.
        return max(spelling[key].items(), key=lambda kv: (kv[1], kv[0]))[0]

    model_list = []
    for (key, side), m in models.items():
        model = spelled(key)
        list_usd = round(m["list_usd"], 6) if m["list_usd"] is not None else None
        kinds = model_kinds[(key, side)]
        model_list.append({"model": model, "name": names.get(model), "where": side, "tokens": m["tokens"],
                           "list_usd": list_usd,
                           **({"parts": _parts(kinds, list_usd)} if kinds is not None else {})})
    model_list.sort(key=lambda m: (-m["tokens"], m["model"], m["where"]))

    return {
        "generated_at": now.isoformat(),
        "tz": tz or "UTC",
        "scope": scope,
        "complete_since": complete_since,
        "paid_week_usd": paid,
        "box_models_known_since": known_since,
        "days": [{"date": (first_day + timedelta(days=i)).isoformat(),
                  **_rounded(day_pairs.get(first_day + timedelta(days=i), _pair()))}
                 for i in range(days)],
        "weeks": [{"week": iso_week_label(m), "week_start": m.isoformat(), **_rounded(week_pairs[m])}
                  for m in mondays],
        "sources": [{"id": sid, **_rounded(pair), "measured_at":
                     readings[sid][0].isoformat() if readings[sid][0] else None,
                     "stale": readings[sid][1],
                     **({"ended_at": ended[sid].isoformat()} if sid in ended else {}),
                     **({"estimate": {k: round(v, 6) if isinstance(v, float) else v for k, v in estimate.items()}
                         if any(estimate.values()) else None} if sid == "boxes" else {})}
                    for sid, pair in sources.items()],
        "services": services,
        "models": model_list,
        "period": period,
    }
