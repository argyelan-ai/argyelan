"""A revision belongs to the session whose journal wrote it (ADR-130).

``chat_revisions.session_id`` ties a revision to its session row, including a
revision whose set-aside group is empty after undo. When a session moves to
another chat, its revisions and the set-aside rows of that session travel;
rows of other sessions in a mixed group are split off under a new revision
move id in the old chat.

Revision ID: 0257_chat_revision_session
Revises: 0256_chat_revisions
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0257_chat_revision_session"
down_revision = "0256_chat_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("chat_revisions") as batch:
        batch.add_column(sa.Column("session_id", sa.Uuid(), nullable=True))
    op.create_index("ix_chat_revisions_session", "chat_revisions", ["session_id"])
    # Existing rows with set-aside rows still know their session; empty ones
    # stay NULL until a line or a move settles them.
    op.execute(sa.text(
        "UPDATE chat_revisions SET session_id = ("
        "SELECT a.session_id FROM chat_set_aside a "
        "WHERE a.move_id = chat_revisions.revision_id LIMIT 1) "
        "WHERE session_id IS NULL"))


def downgrade() -> None:
    with op.batch_alter_table("chat_revisions") as batch:
        batch.drop_index("ix_chat_revisions_session")
        batch.drop_column("session_id")
