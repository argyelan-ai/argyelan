"""When a usage reader last answered: ``usage_reads``.

One row per reader (``chats``, ``terminal``) with the time of its last
successful pass, also when it found nothing new. The Insights overview reads
it for ``measured_at`` and ``stale`` (services/usage_overview.py). No path,
no name: a reader id and a time.

Way back: the table goes; nothing else reads it.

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


def upgrade() -> None:
    op.create_table(
        "usage_reads",
        sa.Column("reader", sa.String(length=16), primary_key=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("usage_reads")
