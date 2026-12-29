"""Fills in the split by kind of the costs booked before it was stored.

Rows from before migration 0254 have a ``cost_usd`` but no split (ADR-127).
The harvester calls :func:`fill_cost_parts` on every pass, which does a bounded
piece, newest rows first (the page shows the running week). A split is written
only when the kinds, at the prices of now, add up to the cost that is booked:
``cost_usd`` never changes, and a row whose price has changed since keeps an
unknown split until somebody recomputes the costs. The tokens kept for one hour stay
unknown (NULL): these rows were booked at the 5-minute price for every write,
and that is what their split says.

``usage_reads`` (reader ``cost_parts``) holds how far back the work has come,
saved in the same transaction as the rows, so a restart goes on from there and
rows that do not add up are not looked at again. New rows carry their split
from the start.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from sqlalchemy import bindparam, update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.model_usage import ModelPrice, ModelUsageEvent
from app.models.usage_read import UsageRead
from app.services.token_harvester import COST_COLUMNS, cost_columns, match_price, request_tokens

READER = "cost_parts"
BATCH = 5_000
BATCHES_PER_PASS = 5
_TOLERANCE = 1e-6
_THE_BEGINNING = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SPLIT = tuple(name for name in COST_COLUMNS if name != "cost_usd")

_events = ModelUsageEvent.__table__


def split_of_booked_cost(row, prices: list[ModelPrice]) -> dict[str, float | None] | None:
    """The split of ``row.cost_usd`` at the prices of now, None when it does
    not add up. Long prompts were booked at the price for every size before
    there was another one, so that price is tried as well."""
    tokens = (row.input_tokens, row.cache_read_tokens, row.cache_write_tokens)
    for read in (request_tokens(row.harness, *tokens), None):
        cost = cost_columns(
            match_price(row.model, row.ts, prices, read),
            row.input_tokens,
            row.output_tokens,
            row.cache_read_tokens,
            row.cache_write_tokens,
            row.cache_write_1h_tokens,
        )
        if cost["cost_usd"] is not None and math.isclose(cost["cost_usd"], row.cost_usd, rel_tol=_TOLERANCE):
            return {name: cost[name] for name in _SPLIT}
    return None


async def fill_cost_parts(session: AsyncSession, *, batch: int = BATCH, batches: int = BATCHES_PER_PASS) -> int:
    """Does up to ``batches`` pieces, each its own transaction; returns how
    many rows got their split."""
    filled = 0
    for _ in range(batches):
        state = await session.get(UsageRead, READER, populate_existing=True)
        before = state.measured_at if state is not None else None
        open_rows = [ModelUsageEvent.cost_usd.is_not(None), ModelUsageEvent.cost_fresh_usd.is_(None)]
        if before is not None:
            open_rows.append(ModelUsageEvent.ts < before)
        newest = ModelUsageEvent.ts.desc()
        # A piece ends at a time, never between two rows of the same time.
        end = (
            await session.exec(select(ModelUsageEvent.ts).where(*open_rows).order_by(newest).offset(batch - 1).limit(1))
        ).first()
        query = select(
            ModelUsageEvent.id,
            ModelUsageEvent.harness,
            ModelUsageEvent.model,
            ModelUsageEvent.ts,
            ModelUsageEvent.input_tokens,
            ModelUsageEvent.output_tokens,
            ModelUsageEvent.cache_read_tokens,
            ModelUsageEvent.cache_write_tokens,
            ModelUsageEvent.cache_write_1h_tokens,
            ModelUsageEvent.cost_usd,
        ).where(*open_rows)
        if end is not None:
            query = query.where(ModelUsageEvent.ts >= end)
        rows = (await session.exec(query)).all()
        prices = list((await session.exec(select(ModelPrice))).all()) if rows else []
        updates = []
        for row in rows:
            split = split_of_booked_cost(row, prices)
            if split is not None:
                updates.append({
                    "row_id": row.id,
                    "booked": row.cost_usd,
                    **{f"new_{name}": value for name, value in split.items()},
                })
        if updates:
            # Raised or priced anew in the meantime: that run wrote the split itself.
            await (await session.connection()).execute(
                update(_events)
                .where(
                    _events.c.id == bindparam("row_id"),
                    _events.c.cost_fresh_usd.is_(None),
                    _events.c.cost_usd == bindparam("booked"),
                )
                .values({name: bindparam(f"new_{name}") for name in _SPLIT}),
                updates,
            )
        if state is None:
            state = UsageRead(reader=READER)
        state.measured_at = end if end is not None else _THE_BEGINNING
        session.add(state)
        await session.commit()
        filled += len(updates)
        if end is None:
            break
    return filled
