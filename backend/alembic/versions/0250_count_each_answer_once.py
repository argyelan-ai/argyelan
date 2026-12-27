"""Usage: one row per answer, prices for the newest Claude models (ADR-123).

1. ``model_usage_events.message_id`` (nullable, unique): the answer a row
   stands for. Existing rows stay NULL; ``scripts/count_answers_once.py`` fills
   them where the transcript still exists and removes the surplus rows.
2. ``model_usage_events_removed``: full copies of the rows that script removes.
   The harvester never books a uuid that stands there again.
3. List prices, USD per million tokens
   (https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-27):

     model        input  output  cache read  cache write (5m)
     Opus 5.6      4.00   20.00     0.20         5.00
     Fable 5.2     8.00   40.00     0.20        10.00
     Sonnet 5.6    2.00   10.00     0.10         2.50
     Sonnet 5.5    2.00   10.00     0.10         2.50
     Haiku 5.5     0.10    0.50     0.01         0.125   (prompts up to 100,000
                                                          tokens; above that
                                                          0.50/2.50/0.05/0.625)

   Before, they fell to the family rows of the older model (Opus 5, Fable 5,
   Sonnet 5) or, Haiku 5.5, to the ``*`` row at 0. Each pattern matches its own
   model only and is valid from the day before that model was first seen in the
   usage data, so the cost of older models does not move. A pattern that
   already has a row (priced by hand in Settings) is left alone.

The ``*`` row stays in the table; at 0 USD it no longer counts as a price
(``token_harvester.match_price``).

Way back: ``downgrade`` puts the removed rows back into the usage table (one
row per ``message_uuid``), then drops the table, the column and the price rows
it added. It does not bring back the amounts from before a recompute: those
come only from the database backup.

Revision ID: 0250_count_each_answer_once
Revises: 0249_places_renewed_at
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0250_count_each_answer_once"
down_revision = "0249_places_renewed_at"
branch_labels = None
depends_on = None

_SOURCE = "platform.claude.com/docs/en/about-claude/pricing, read 2026-12-27"


def _day(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


# (pattern, input, output, cache_read, cache_write_5m, priority, valid_from, note)
PRICES = [
    ("claude-opus-5-6*", 4.0, 20.0, 0.20, 5.0, 90, _day(2026, 12, 21),
     f"Anthropic Opus 5.6 - API list price 4/20, cache read 0.05x ({_SOURCE})."),
    ("claude-fable-5-2*", 8.0, 40.0, 0.20, 10.0, 80, _day(2026, 11, 11),
     f"Anthropic Fable 5.2 - API list price 8/40, cache read 0.025x ({_SOURCE})."),
    ("claude-sonnet-5-5*", 2.0, 10.0, 0.10, 2.5, 90, _day(2026, 10, 23),
     f"Anthropic Sonnet 5.5 - API list price 2/10, cache read 0.05x ({_SOURCE})."),
    # Not seen in the data yet: same start as Opus 5.6.
    ("claude-sonnet-5-6*", 2.0, 10.0, 0.10, 2.5, 90, _day(2026, 12, 21),
     f"Anthropic Sonnet 5.6 - API list price 2/10, cache read 0.05x ({_SOURCE})."),
    ("claude-haiku-5-5*", 0.10, 0.50, 0.01, 0.125, 90, _day(2026, 12, 21),
     "Anthropic Haiku 5.5 - API list price 0.10/0.50 for prompts up to 100,000 tokens. "
     "Longer prompts cost 0.50/2.50 (cache 0.05/0.625) and are counted too low here "
     f"({_SOURCE})."),
]

_ROW_COLUMNS = [
    ("id", sa.Uuid, False),
    ("agent_id", sa.Uuid, True),
    ("task_id", sa.Uuid, True),
    ("harness", sa.String, False),
    ("head_run_id", sa.String, True),
    ("locality", sa.String, True),
    ("model", sa.String, False),
    ("provider", sa.String, True),
    ("session_id", sa.String, False),
    ("message_uuid", sa.String, False),
    ("input_tokens", sa.Integer, False),
    ("output_tokens", sa.Integer, False),
    ("cache_read_tokens", sa.Integer, False),
    ("cache_write_tokens", sa.Integer, False),
    ("cost_usd", sa.Float, True),
    ("ts", lambda: sa.DateTime(timezone=True), False),
    ("harvested_at", lambda: sa.DateTime(timezone=True), True),
    ("source_file", sa.String, False),
]


def _prices_table() -> sa.TableClause:
    return sa.table(
        "model_prices",
        sa.column("id", sa.Uuid()),
        sa.column("model_pattern", sa.String()),
        sa.column("input_per_mtok", sa.Float()),
        sa.column("output_per_mtok", sa.Float()),
        sa.column("cache_read_per_mtok", sa.Float()),
        sa.column("cache_write_per_mtok", sa.Float()),
        sa.column("currency", sa.String()),
        sa.column("valid_from", sa.DateTime(timezone=True)),
        sa.column("priority", sa.Integer()),
        sa.column("note", sa.String()),
    )


def upgrade() -> None:
    op.add_column("model_usage_events", sa.Column("message_id", sa.String(), nullable=True))
    op.create_index(
        "uq_model_usage_events_message_id", "model_usage_events", ["message_id"], unique=True
    )

    op.create_table(
        "model_usage_events_removed",
        *[
            sa.Column(name, type_(), primary_key=name == "id", nullable=nullable)
            for name, type_, nullable in _ROW_COLUMNS
        ],
        sa.Column("message_id", sa.String(), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("kept_id", sa.Uuid(), nullable=False),
    )
    op.create_index(
        "ix_model_usage_events_removed_message_uuid", "model_usage_events_removed", ["message_uuid"]
    )

    prices = _prices_table()
    bind = op.get_bind()
    known = {row[0] for row in bind.execute(sa.select(prices.c.model_pattern))}
    for pattern, inp, out, cache_read, cache_write, priority, valid_from, note in PRICES:
        if pattern in known:
            continue
        bind.execute(
            prices.insert().values(
                id=uuid.uuid4(),
                model_pattern=pattern,
                input_per_mtok=inp,
                output_per_mtok=out,
                cache_read_per_mtok=cache_read,
                cache_write_per_mtok=cache_write,
                currency="USD",
                valid_from=valid_from,
                priority=priority,
                note=note,
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    prices = _prices_table()
    for pattern, *_, note in PRICES:
        bind.execute(
            prices.delete().where(prices.c.model_pattern == pattern, prices.c.note == note)
        )

    # The removed rows go back. An agent or task deleted since then is dropped
    # from its row, as deleting it would have done. A line can stand there
    # twice (booked again by an older version, then removed again): the first
    # copy goes back, message_uuid is unique.
    columns = [name for name, _, _ in _ROW_COLUMNS]
    values = [
        f"(SELECT p.id FROM {parent} p WHERE p.id = r.{name})" if parent else f"r.{name}"
        for name in columns
        for parent in [{"agent_id": "agents", "task_id": "tasks"}.get(name)]
    ]
    op.execute(
        f"INSERT INTO model_usage_events ({', '.join(columns)}) "
        f"SELECT {', '.join(values)} FROM (SELECT c.*, row_number() OVER "
        "(PARTITION BY c.message_uuid ORDER BY c.removed_at, c.id) AS copy_no "
        "FROM model_usage_events_removed c) r "
        "WHERE r.copy_no = 1 AND NOT EXISTS (SELECT 1 FROM model_usage_events e WHERE e.message_uuid = r.message_uuid)"
    )
    op.drop_index(
        "ix_model_usage_events_removed_message_uuid", table_name="model_usage_events_removed"
    )
    op.drop_table("model_usage_events_removed")

    op.drop_index("uq_model_usage_events_message_id", table_name="model_usage_events")
    op.drop_column("model_usage_events", "message_id")
