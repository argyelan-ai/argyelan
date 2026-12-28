"""Where a usage row came from: ``model_usage_events.origin``.

The harvester decides it when it books a row (services/usage_scope.py):
``chat`` (Argyelan's chats, agents, head runs), ``terminal`` (sessions on this
machine outside Argyelan), ``box`` (reserved), ``service`` (Argyelan's own
service calls). The cleanup copy table ``model_usage_events_removed`` keeps
the same columns, so it gets the column too.

Existing rows are placed by what the harvester knew when it booked them, so
a view can tell Argyelan's own traffic from the rest without reading a path:

  terminal  harness ``operator-session``, ``grok`` or ``hermes`` (only the
            host log / ledger book these), and ``host`` rows read from a
            ``.claude/projects/`` folder (the lead's and the operator's
            sessions on this machine), and every row whose ``source_file``
            is a keyed stand-in (``terminal:...``, usage_scope.file_key:
            only a source outside Argyelan is booked so; seen when 0252
            runs again after a downgrade)
  service   bench studio rows (``source_file`` ``bench-entry:...``)
  chat      everything else (agent folders, chats, head runs)

No path is rewritten here; that belongs to the guarded re-read.

Way back: the column, its index and its check go; nothing else changes.

Revision ID: 0252_usage_origin
Revises: 0251_chat_projects
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0252_usage_origin"
down_revision = "0251_chat_projects"
branch_labels = None
depends_on = None

_CHECK = "origin IS NULL OR origin IN ('chat', 'terminal', 'box', 'service')"

_PLACE = """
UPDATE model_usage_events SET origin = CASE
    WHEN harness IN ('operator-session', 'grok', 'hermes') THEN 'terminal'
    WHEN harness = 'host' AND source_file LIKE '%/.claude/projects/%' THEN 'terminal'
    WHEN source_file LIKE 'terminal:%' THEN 'terminal'
    WHEN source_file LIKE 'bench-entry:%' THEN 'service'
    ELSE 'chat'
END
WHERE origin IS NULL
"""


def upgrade() -> None:
    with op.batch_alter_table("model_usage_events") as t:
        t.add_column(sa.Column("origin", sa.String(), nullable=True))
        t.create_check_constraint("ck_model_usage_events_origin", _CHECK)
    op.create_index("ix_model_usage_origin_ts", "model_usage_events", ["origin", "ts"])
    with op.batch_alter_table("model_usage_events_removed") as t:
        t.add_column(sa.Column("origin", sa.String(), nullable=True))
    op.execute(_PLACE)
    op.execute(_PLACE.replace("model_usage_events", "model_usage_events_removed"))


def downgrade() -> None:
    with op.batch_alter_table("model_usage_events_removed") as t:
        t.drop_column("origin")
    op.drop_index("ix_model_usage_origin_ts", table_name="model_usage_events")
    with op.batch_alter_table("model_usage_events") as t:
        t.drop_constraint("ck_model_usage_events_origin", type_="check")
        t.drop_column("origin")
