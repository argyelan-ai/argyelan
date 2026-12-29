"""One-off cleanup: usage rows booked before the harvester counted per answer.

Until ADR-123 every transcript line of a Claude Code answer became a row of
its own. This removes the surplus rows, in two ways:

  transcript  the transcript still exists: rows with the same answer key
              (``token_harvester.message_key``) are one answer. The kept row
              gets the key, so the harvester finds it when the file is read
              again.
  window      the transcript is gone: rows of the same file and model with the
              same input, cache read and cache write tokens, each at most
              ``WINDOW_SECONDS`` after the one before, are one answer. Measured
              on 195,332 rows whose transcript exists: 1 of 105,445 answers
              merged wrongly, 1.2 % left double, cost off by 0.01 %.
              Rows without any input and cache tokens are left alone: "the same
              numbers" says nothing there, and they carry no cost.

The row with the highest output stays (on a tie the latest), its numbers are
not changed. Every removed row is first copied to
``model_usage_events_removed``, in the transaction that deletes it, and the
harvester never books its uuid again. A run that stops half way has finished
whole answers only; the next run does the rest. A finished cleanup finds
nothing to do.
"""
from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, delete, func, insert, update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.model_usage import (
    ModelPrice,
    ModelUsageEvent,
    ModelUsageHarvestState,
    ModelUsageRemoved,
)
from app.services.token_harvester import (
    HOST_CLI_HARNESS,
    OPERATOR_SESSION_HARNESS,
    _compute_cost_usd,
    match_price,
    parse_transcript_line,
    request_tokens,
)
from app.utils import ensure_aware, utcnow

# The sources that read Claude Code transcripts and for which both rules were
# measured. Every other source books one row per answer already.
HARNESSES = (OPERATOR_SESSION_HARNESS, HOST_CLI_HARNESS, "cli-bridge", "head-claude")
WINDOW_SECONDS = 600
_READ_BATCH = 20_000
_WRITE_BATCH = 2_000

_events = ModelUsageEvent.__table__
_removed = ModelUsageRemoved.__table__


class CleanupMismatch(RuntimeError):
    """The table is not what the plan was made from; the batch is rolled back."""


@dataclass(slots=True)
class Row:
    id: UUID
    message_uuid: str
    message_id: str | None
    source_file: str
    harness: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float | None
    ts: datetime
    cache_write_1h_tokens: int | None = None

    @property
    def in_scope(self) -> bool:
        return self.harness in HARNESSES and "<synthetic>" not in self.model


@dataclass(slots=True)
class Answer:
    kept: Row
    surplus: list[Row]
    reason: str  # "transcript" | "window"
    key: str | None = None

    @property
    def needs_key(self) -> bool:
        return self.key is not None and self.kept.message_id is None


@dataclass
class Plan:
    rows: list[Row]
    answers: list[Answer] = field(default_factory=list)  # only those with work
    with_transcript: set[UUID] = field(default_factory=set)

    @property
    def surplus_ids(self) -> set[UUID]:
        return {row.id for answer in self.answers for row in answer.surplus}


async def load_rows(session: AsyncSession) -> list[Row]:
    columns = [_events.c[name] for name in Row.__slots__]
    rows: list[Row] = []
    while True:
        query = select(*columns).order_by(_events.c.id).limit(_READ_BATCH)
        if rows:
            query = query.where(_events.c.id > rows[-1].id)
        chunk = (await session.exec(query)).all()
        if not chunk:
            return rows
        for values in chunk:
            row = Row(*values)
            row.source_file = sys.intern(row.source_file)
            row.ts = ensure_aware(row.ts)
            rows.append(row)


async def transcript_paths(session: AsyncSession) -> list[str]:
    """Every transcript the usage rows came from or the harvester has read."""
    paths = set(
        (
            await session.exec(
                select(ModelUsageEvent.source_file)
                .where(ModelUsageEvent.harness.in_(HARNESSES))
                .distinct()
            )
        ).all()
    )
    paths.update((await session.exec(select(ModelUsageHarvestState.file_path))).all())
    return sorted(p for p in paths if p.endswith(".jsonl") and "/omp-sessions/" not in p)


def read_answer_keys(paths: Iterable[str]) -> dict[str, str | None]:
    """{line uuid: answer key} of the transcripts that still exist (key None:
    the line has no message.id)."""
    keys: dict[str, str | None] = {}
    for path in paths:
        if not Path(path).is_file():
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                rec = parse_transcript_line(line)
                if rec is not None and rec["harness"] == "claude":
                    keys[rec["uuid"]] = rec["message_key"]
    return keys


def _best(rows: list[Row]) -> Row:
    return max(rows, key=lambda r: (r.output_tokens, r.ts, r.message_uuid))


def _window_groups(rows: list[Row]) -> Iterator[list[Row]]:
    def same(r: Row) -> tuple:
        return (r.source_file, r.model, r.input_tokens, r.cache_read_tokens, r.cache_write_tokens)

    group: list[Row] = []
    for row in sorted(rows, key=lambda r: (*same(r), r.ts, r.message_uuid)):
        if group and (
            same(row) != same(group[-1])
            or row.ts - group[-1].ts > timedelta(seconds=WINDOW_SECONDS)
        ):
            yield group
            group = []
        group.append(row)
    if group:
        yield group


def make_plan(rows: list[Row], keys: dict[str, str | None]) -> Plan:
    plan = Plan(rows)
    by_key: dict[str, list[Row]] = defaultdict(list)
    without: list[Row] = []
    for row in rows:
        if not row.in_scope:
            continue
        key = row.message_id or keys.get(row.message_uuid)
        if key is not None:
            by_key[key].append(row)
        elif row.message_uuid not in keys:
            if row.input_tokens or row.cache_read_tokens or row.cache_write_tokens:
                without.append(row)
            continue
        plan.with_transcript.add(row.id)

    found = [(group, "transcript", key) for key, group in by_key.items()]
    found += [(group, "window", None) for group in _window_groups(without)]
    for group, reason, key in found:
        kept = _best(group)
        answer = Answer(kept, [r for r in group if r is not kept], reason, key)
        if answer.surplus or answer.needs_key:
            plan.answers.append(answer)
    return plan


def _batches(answers: list[Answer]) -> Iterator[list[Answer]]:
    batch: list[Answer] = []
    size = 0
    for answer in answers:
        batch.append(answer)
        size += 1 + len(answer.surplus)
        if size >= _WRITE_BATCH:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


async def _apply_batch(session: AsyncSession, batch: list[Answer]) -> None:
    """Copy, delete, set keys: one transaction, checked before the commit."""
    conn = await session.connection()
    kept = {a.kept.id: a.kept for a in batch}
    surplus = {r.id: (r, a) for a in batch for r in a.surplus}

    current = (
        await conn.execute(
            _events.select().where(_events.c.id.in_([*kept, *surplus])).with_for_update()
        )
    ).mappings().all()
    if len(current) != len(kept) + len(surplus):
        raise CleanupMismatch(f"{len(kept) + len(surplus)} rows planned, {len(current)} found")
    for row in current:
        planned = kept.get(row["id"]) or surplus[row["id"]][0]
        if (row["message_id"], row["output_tokens"], ensure_aware(row["ts"])) != (
            planned.message_id,
            planned.output_tokens,
            planned.ts,
        ):
            raise CleanupMismatch(f"row {row['id']} changed since the plan (is the harvester off?)")

    if surplus:
        now = utcnow()
        copies = [
            {**row, "removed_at": now, "reason": answer.reason, "kept_id": answer.kept.id}
            for row in current
            if row["id"] in surplus
            for answer in [surplus[row["id"]][1]]
        ]
        await conn.execute(insert(_removed), copies)
        saved = (
            await conn.execute(
                select(func.count()).select_from(_removed).where(_removed.c.id.in_(list(surplus)))
            )
        ).scalar_one()
        deleted = (
            await conn.execute(delete(_events).where(_events.c.id.in_(list(surplus))))
        ).rowcount
        if not saved == deleted == len(surplus):
            raise CleanupMismatch(f"{len(surplus)} planned, {saved} saved, {deleted} deleted")

    new_keys = [{"row_id": a.kept.id, "key": a.key} for a in batch if a.needs_key]
    if new_keys:
        await conn.execute(
            update(_events)
            .where(_events.c.id == bindparam("row_id"))
            .values(message_id=bindparam("key")),
            new_keys,
        )
    await session.commit()


async def apply_plan(session: AsyncSession, plan: Plan) -> int:
    """Carries the plan out in batches; returns the number of removed rows."""
    removed = 0
    for batch in _batches(plan.answers):
        try:
            await _apply_batch(session, batch)
        except BaseException:
            await session.rollback()
            raise
        removed += sum(len(a.surplus) for a in batch)
    return removed


@dataclass
class Week:
    start: date
    rows: int = 0
    answers: int = 0
    usd_booked: float = 0.0  # as stored now
    usd_once: float = 0.0  # each answer once, stored prices
    usd_priced: float = 0.0  # each answer once, current price table
    unpriced: int = 0  # answers without a price
    in_scope: int = 0
    with_transcript: int = 0


def weekly(plan: Plan, prices: list[ModelPrice], zone: tzinfo = timezone.utc) -> list[Week]:
    """All usage rows per week: booked, counted once, counted once and priced."""
    weeks: dict[date, Week] = {}
    surplus = plan.surplus_ids
    for row in plan.rows:
        day = row.ts.astimezone(zone).date()
        start = day - timedelta(days=day.weekday())
        week = weeks.setdefault(start, Week(start))
        week.rows += 1
        week.usd_booked += row.cost_usd or 0.0
        if row.in_scope:
            week.in_scope += 1
            week.with_transcript += row.id in plan.with_transcript
        if row.id in surplus:
            continue
        week.answers += 1
        week.usd_once += row.cost_usd or 0.0
        read = request_tokens(row.harness, row.input_tokens, row.cache_read_tokens, row.cache_write_tokens)
        price = match_price(row.model, row.ts, prices, read)
        if price is not None:
            week.usd_priced += _compute_cost_usd(
                price,
                row.input_tokens,
                row.output_tokens,
                row.cache_read_tokens,
                row.cache_write_tokens,
                row.cache_write_1h_tokens,
            )
        elif row.cost_usd:
            week.usd_priced += row.cost_usd  # kept as is, see recompute_event_costs
        else:
            week.unpriced += 1
    return [weeks[start] for start in sorted(weeks)]


def per_harness(plan: Plan) -> dict[str, dict[str, int]]:
    """Rows, surplus by rule and keys to fill in, per source."""
    out: dict[str, dict[str, int]] = defaultdict(
        lambda: {"rows": 0, "transcript": 0, "window": 0, "keys": 0}
    )
    for row in plan.rows:
        out[row.harness]["rows"] += 1
    for answer in plan.answers:
        for row in answer.surplus:
            out[row.harness][answer.reason] += 1
        out[answer.kept.harness]["keys"] += answer.needs_key
    return dict(sorted(out.items()))


async def load_prices(session: AsyncSession) -> list[Any]:
    return list((await session.exec(select(ModelPrice))).all())
