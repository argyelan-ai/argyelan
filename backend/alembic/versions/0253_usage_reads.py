"""Usage readings and the box of each answer.

1. ``usage_reads``: one row per reader (``chats``, ``terminal``) with the time
   of its last successful pass (also an empty one), the last two intervals
   between passes (the real rhythm) and, for ``terminal``, when the switch was
   last turned on. The Insights overview reads it for ``measured_at`` and
   ``stale`` (services/usage_overview.py).
2. ``runtime_token_counters.gap_s`` / ``prev_gap_s``: the same two intervals
   for the box ledger.
3. ``model_usage_events.box_host_id`` (and on the removed copy): the box an
   answer ran on, fixed when it is booked. Existing rows are placed once here
   from today's runtimes, the disabled ones included: a model id (compared
   without case and without an ``org/`` prefix) served by exactly one box and
   by no cloud runtime places its rows on that box, except rows booked as
   cloud. Everything else stays NULL and is never taken from a box counter.

No path, no name: reader ids, times, a host id.

Way back: the table and the columns go; nothing else reads them.

Revision ID: 0253_usage_reads
Revises: 0252_usage_origin
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0253_usage_reads"
down_revision = "0252_usage_origin"
branch_labels = None
depends_on = None

# One spelling per model: no case, no "org/" prefix (usage_scope.model_key).
_KEY = "lower(regexp_replace({col}, '^.*/', ''))"

_PLACE = f"""
WITH idents AS (
    SELECT {_KEY.format(col="v.ident")} AS k, r.host_id
    FROM runtimes r
    CROSS JOIN LATERAL (VALUES (r.model_identifier), (r.lms_identifier)) AS v(ident)
    WHERE v.ident IS NOT NULL AND v.ident <> ''
), placed AS (
    SELECT k, (array_agg(host_id))[1] AS host
    FROM idents
    GROUP BY k
    HAVING count(DISTINCT host_id) = 1 AND bool_and(host_id IS NOT NULL)
)
UPDATE {{table}} e SET box_host_id = p.host
FROM placed p
WHERE {_KEY.format(col="e.model")} = p.k
  AND e.box_host_id IS NULL
  AND (e.locality IS NULL OR e.locality <> 'cloud')
"""


def upgrade() -> None:
    op.create_table(
        "usage_reads",
        sa.Column("reader", sa.String(length=16), primary_key=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gap_s", sa.Float(), nullable=True),
        sa.Column("prev_gap_s", sa.Float(), nullable=True),
        sa.Column("armed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("runtime_token_counters", sa.Column("gap_s", sa.Float(), nullable=True))
    op.add_column("runtime_token_counters", sa.Column("prev_gap_s", sa.Float(), nullable=True))
    for table in ("model_usage_events", "model_usage_events_removed"):
        op.add_column(table, sa.Column("box_host_id", sa.Uuid(), nullable=True))
        op.execute(_PLACE.format(table=table))


def downgrade() -> None:
    for table in ("model_usage_events", "model_usage_events_removed"):
        op.drop_column(table, "box_host_id")
    op.drop_column("runtime_token_counters", "prev_gap_s")
    op.drop_column("runtime_token_counters", "gap_s")
    op.drop_table("usage_reads")
