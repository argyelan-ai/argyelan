"""What an answer cost, by kind of token, and two price fields.

1. ``model_usage_events`` (and the removed copy, same columns):
   ``cache_write_1h_tokens`` (the part of ``cache_write_tokens`` kept for one
   hour; NULL = not known, 0 = known to be none) and the split of ``cost_usd``:
   ``cost_fresh_usd``, ``cost_cache_read_usd``, ``cost_cache_write_5m_usd``,
   ``cost_cache_write_1h_usd``. The written answer is ``cost_usd`` minus these
   four; all NULL = split unknown. Existing rows stay NULL here: the harvester
   fills their split in pieces (services/usage_cost_parts.py) and never
   changes ``cost_usd``.
2. ``model_prices.cache_write_1h_per_mtok`` (NULL = same as
   ``cache_write_per_mtok``): every Claude row gets twice its own input price,
   the rule of the price page for every model on it. Nothing else of a row
   changes, so edited prices stay.
3. ``model_prices.prompt_over_tokens`` (the row holds for requests that read
   more than this) and one row for Haiku 5.5 over 100,000 tokens, with the
   priority and the start of its base row. No base row (deleted): no new row.

Prices: https://platform.claude.com/docs/en/about-claude/pricing.md, read
2026-12-29.

Way back: the columns go, and with them every row for long prompts, which the
older code would take as the price for all sizes. ``cost_usd`` stays as booked.

Revision ID: 0254_cost_by_kind
Revises: 0253_usage_reads
"""
from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

revision = "0254_cost_by_kind"
down_revision = "0253_usage_reads"
branch_labels = None
depends_on = None

_USAGE_TABLES = ("model_usage_events", "model_usage_events_removed")
_COSTS = ("cost_fresh_usd", "cost_cache_read_usd", "cost_cache_write_5m_usd", "cost_cache_write_1h_usd")

_SOURCE = "platform.claude.com/docs/en/about-claude/pricing"
_HAIKU = "claude-haiku-5-5*"
_HAIKU_LONG_NOTE = (
    "Anthropic Haiku 5.5 - API list price 0.50/2.50 for prompts over 100,000 tokens, "
    f"cache read 0.1x ({_SOURCE}, read 2026-12-29)."
)
# The note 0250 gave the base row says long prompts are counted too low; that ends here.
_HAIKU_NOTE_0250 = (
    "Anthropic Haiku 5.5 - API list price 0.10/0.50 for prompts up to 100,000 tokens. "
    "Longer prompts cost 0.50/2.50 (cache 0.05/0.625) and are counted too low here "
    f"({_SOURCE}, read 2026-12-27)."
)
_HAIKU_NOTE = (
    "Anthropic Haiku 5.5 - API list price 0.10/0.50 for prompts up to 100,000 tokens "
    f"({_SOURCE}, read 2026-12-29)."
)


def _set_note(old: str, new: str) -> None:
    op.get_bind().execute(sa.text("UPDATE model_prices SET note = :new WHERE note = :old"), {"old": old, "new": new})


def upgrade() -> None:
    for table in _USAGE_TABLES:
        op.add_column(table, sa.Column("cache_write_1h_tokens", sa.Integer(), nullable=True))
        for name in _COSTS:
            op.add_column(table, sa.Column(name, sa.Float(), nullable=True))
    op.add_column("model_prices", sa.Column("cache_write_1h_per_mtok", sa.Float(), nullable=True))
    op.add_column("model_prices", sa.Column("prompt_over_tokens", sa.Integer(), nullable=False, server_default="0"))

    conn = op.get_bind()
    conn.execute(sa.text(
        "UPDATE model_prices SET cache_write_1h_per_mtok = 2 * input_per_mtok WHERE model_pattern LIKE '%claude%'"))
    # The oldest base row: a newer one somebody added is meant for every size.
    conn.execute(
        sa.text(
            "INSERT INTO model_prices (id, model_pattern, input_per_mtok, output_per_mtok, cache_read_per_mtok, "
            "cache_write_per_mtok, cache_write_1h_per_mtok, prompt_over_tokens, currency, valid_from, priority, note) "
            "SELECT :id, model_pattern, 0.5, 2.5, 0.05, 0.625, 1.0, 100000, currency, valid_from, priority, :note "
            "FROM model_prices WHERE model_pattern = :pattern ORDER BY valid_from, id LIMIT 1"
        ).bindparams(sa.bindparam("id", type_=sa.Uuid())),
        {"id": uuid.uuid4(), "note": _HAIKU_LONG_NOTE, "pattern": _HAIKU},
    )
    _set_note(_HAIKU_NOTE_0250, _HAIKU_NOTE)


def downgrade() -> None:
    _set_note(_HAIKU_NOTE, _HAIKU_NOTE_0250)
    op.execute("DELETE FROM model_prices WHERE prompt_over_tokens > 0")
    op.drop_column("model_prices", "prompt_over_tokens")
    op.drop_column("model_prices", "cache_write_1h_per_mtok")
    for table in _USAGE_TABLES:
        for name in reversed(_COSTS):
            op.drop_column(table, name)
        op.drop_column(table, "cache_write_1h_tokens")
    # How far the split was filled in: after a second upgrade it starts anew.
    op.execute("DELETE FROM usage_reads WHERE reader = 'cost_parts'")
