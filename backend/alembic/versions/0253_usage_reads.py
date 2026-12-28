"""Usage readings and the box of each answer.

1. ``usage_reads``: one row per reader (``chats``, ``terminal``) with the time
   of its last successful pass (also an empty one), the last three intervals
   between passes (their median is the real rhythm) and, for ``terminal``,
   when the switch was last turned on. The Insights overview reads it for ``measured_at`` and
   ``stale`` (services/usage_overview.py).
2. ``runtime_token_counters.gap_s`` / ``prev_gap_s`` / ``prev2_gap_s``: the
   same three intervals for the box ledger.
3. ``model_usage_events.box_host_id`` (and on the removed copy): the box an
   answer ran on, fixed when it is booked. Existing rows are placed once here
   from today's runtimes by the rule of usage_scope.box_map: a model id
   (compared without case and without an ``org/`` prefix) is decided by the
   enabled runtimes; only a model no enabled runtime serves falls back to the
   disabled ones. It places its rows on a box when exactly one box and no
   cloud runtime serve it. Only rows booked as local are placed (locality
   ``local``, or no locality and a local engine as provider). Everything else
   stays NULL and is never taken from a box counter.
4. ``runtime_token_hours.model`` / ``model_source``: the model a box served
   in that hour (booked from now on by the ledger; the past filled once from
   the chats on that box, ``same_hour`` or ``near``, else NULL). The unique
   key becomes host × engine × hour × model (NULLs not distinct): two models
   in one hour are two rows. Downgrade sums them back into one row.
5. ``runtime_token_hours.uncounted``: the box worked in that hour while the
   usage-scope switch was off (booked by the ledger from now on; false for
   the past, when nothing switched the ledger off).

No path, no name: reader ids, times, a host id.

Way back: the table and the columns go, the old key of runtime_token_hours returns; nothing else reads them.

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

# Providers of an engine on an own box (usage_scope.LOCAL_PROVIDERS).
_LOCAL = "'mc-openai', 'lmstudio', 'lm-studio', 'vllm', 'local', 'custom', 'unknown', 'sglang', 'llamacpp'"

_PLACE = f"""
WITH idents AS (
    SELECT {_KEY.format(col="v.ident")} AS k, r.host_id, r.enabled
    FROM runtimes r
    CROSS JOIN LATERAL (VALUES (r.model_identifier), (r.lms_identifier)) AS v(ident)
    WHERE v.ident IS NOT NULL AND v.ident <> ''
), decided AS (
    -- the enabled runtimes decide; a model no enabled one serves, the disabled
    SELECT i.* FROM idents i
    WHERE i.enabled OR NOT EXISTS (SELECT 1 FROM idents e WHERE e.k = i.k AND e.enabled)
), placed AS (
    SELECT k, (array_agg(host_id))[1] AS host
    FROM decided
    GROUP BY k
    HAVING count(DISTINCT host_id) = 1 AND bool_and(host_id IS NOT NULL)
)
UPDATE {{table}} e SET box_host_id = p.host
FROM placed p
WHERE {_KEY.format(col="e.model")} = p.k
  AND e.box_host_id IS NULL
  AND (e.locality = 'local'
       OR (e.locality IS NULL AND (e.provider IS NULL OR e.provider IN ({_LOCAL}))))
"""


# The model of each box hour so far, once: the chats placed on that box in the
# same hour (the one with the most written tokens), else the nearest such hour
# within 12 h (the earlier on a tie), else NULL. ``model_source`` says which.
_BEST = """
WITH per_hour AS (
    SELECT box_host_id AS host_id, date_trunc('hour', ts, 'UTC') AS hour, model, sum(output_tokens) AS out
    FROM model_usage_events
    WHERE box_host_id IS NOT NULL
    GROUP BY 1, 2, 3
), best AS MATERIALIZED (
    SELECT DISTINCT ON (host_id, hour) host_id, hour, model
    FROM per_hour
    ORDER BY host_id, hour, out DESC, model
)
"""

_SAME_HOUR = _BEST + """
UPDATE runtime_token_hours h SET model = b.model, model_source = 'same_hour'
FROM best b
WHERE h.model IS NULL AND b.host_id = h.host_id AND b.hour = h.hour
"""

_NEAR = _BEST + """
, near AS (
    SELECT h.id, (
        SELECT b.model FROM best b
        WHERE b.host_id = h.host_id AND abs(extract(epoch FROM b.hour - h.hour)) <= 43200
        ORDER BY abs(extract(epoch FROM b.hour - h.hour)), b.hour
        LIMIT 1
    ) AS model
    FROM runtime_token_hours h
    WHERE h.model IS NULL
)
UPDATE runtime_token_hours h SET model = n.model, model_source = 'near'
FROM near n
WHERE n.id = h.id AND n.model IS NOT NULL
"""


def upgrade() -> None:
    op.create_table(
        "usage_reads",
        sa.Column("reader", sa.String(length=16), primary_key=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gap_s", sa.Float(), nullable=True),
        sa.Column("prev_gap_s", sa.Float(), nullable=True),
        sa.Column("prev2_gap_s", sa.Float(), nullable=True),
        sa.Column("armed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("runtime_token_counters", sa.Column("gap_s", sa.Float(), nullable=True))
    op.add_column("runtime_token_counters", sa.Column("prev_gap_s", sa.Float(), nullable=True))
    op.add_column("runtime_token_counters", sa.Column("prev2_gap_s", sa.Float(), nullable=True))
    for table in ("model_usage_events", "model_usage_events_removed"):
        op.add_column(table, sa.Column("box_host_id", sa.Uuid(), nullable=True))
        op.execute(_PLACE.format(table=table))
    op.add_column("runtime_token_hours", sa.Column("model", sa.String(length=255), nullable=True))
    op.add_column("runtime_token_hours", sa.Column("model_source", sa.String(length=16), nullable=True))
    op.add_column("runtime_token_hours", sa.Column("uncounted", sa.Boolean(), nullable=False,
                                                   server_default=sa.false()))
    op.drop_constraint("uq_runtime_token_hours_host_engine_hour", "runtime_token_hours", type_="unique")
    op.execute("ALTER TABLE runtime_token_hours ADD CONSTRAINT uq_runtime_token_hours_host_engine_hour_model "
               "UNIQUE NULLS NOT DISTINCT (host_id, engine, hour, model)")
    op.execute(_SAME_HOUR)
    op.execute(_NEAR)


def downgrade() -> None:
    # Two models in one hour become one row again (summed) before the old key returns.
    op.execute("""
        WITH merged AS (
            SELECT host_id, engine, hour, min(id::text)::uuid AS keep, sum(prompt_tokens) AS p,
                   sum(cached_tokens) AS c, sum(generated_tokens) AS g, max(updated_at) AS u
            FROM runtime_token_hours GROUP BY 1, 2, 3 HAVING count(*) > 1
        ), gone AS (
            DELETE FROM runtime_token_hours h USING merged m
            WHERE h.host_id = m.host_id AND h.engine = m.engine AND h.hour = m.hour AND h.id <> m.keep
        )
        UPDATE runtime_token_hours h SET prompt_tokens = m.p, cached_tokens = m.c, generated_tokens = m.g,
               updated_at = m.u
        FROM merged m WHERE h.id = m.keep
    """)
    op.drop_constraint("uq_runtime_token_hours_host_engine_hour_model", "runtime_token_hours", type_="unique")
    op.create_unique_constraint("uq_runtime_token_hours_host_engine_hour", "runtime_token_hours",
                                ["host_id", "engine", "hour"])
    op.drop_column("runtime_token_hours", "uncounted")
    op.drop_column("runtime_token_hours", "model_source")
    op.drop_column("runtime_token_hours", "model")
    for table in ("model_usage_events", "model_usage_events_removed"):
        op.drop_column(table, "box_host_id")
    op.drop_column("runtime_token_counters", "prev2_gap_s")
    op.drop_column("runtime_token_counters", "prev_gap_s")
    op.drop_column("runtime_token_counters", "gap_s")
    op.drop_table("usage_reads")
