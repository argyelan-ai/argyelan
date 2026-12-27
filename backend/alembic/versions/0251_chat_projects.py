"""A chat that works on a GitHub project: what its place knows of it (ADR-124).

``places`` gets the project the chat was started on (repository, its name as
chosen, branch), the copy MC made of it, and the proposal MC sends back. All
columns may be empty; a place without a project has none of them, and no
existing row changes.

``from_chat_id`` has no foreign key on purpose: ``chats.place_id`` points here
already, and a purged chat stays as a tombstone, so the id always leads
somewhere.

Way back: the columns go. The folders of the copies stay on disk.

Revision ID: 0251_chat_projects
Revises: 0250_count_each_answer_once
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0251_chat_projects"
down_revision = "0250_count_each_answer_once"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_COPY = "copy_state IS NULL OR copy_state IN ('fetching', 'ready', 'unreachable')"
_PROPOSAL = "proposal_state IS NULL OR proposal_state IN ('sending', 'sent', 'held', 'failed')"


def upgrade() -> None:
    with op.batch_alter_table("places") as t:
        t.add_column(sa.Column("repo_id", sa.Uuid(), nullable=True))
        t.add_column(sa.Column("project_name", sa.String(200), nullable=True))
        t.add_column(sa.Column("project_branch", sa.String(255), nullable=True))
        t.add_column(sa.Column("base_sha", sa.String(64), nullable=True))
        t.add_column(sa.Column("base_at", sa.DateTime(timezone=True), nullable=True))
        t.add_column(sa.Column("copy_state", sa.String(20), nullable=True))
        t.add_column(sa.Column("copy_reason", sa.String(60), nullable=True))
        t.add_column(sa.Column("copied_at", sa.DateTime(timezone=True), nullable=True))
        t.add_column(sa.Column("from_chat_id", sa.Uuid(), nullable=True))
        t.add_column(sa.Column("unsent_files", sa.Integer(), nullable=True))
        t.add_column(sa.Column("proposal_state", sa.String(20), nullable=True))
        t.add_column(sa.Column("proposal_number", sa.Integer(), nullable=True))
        t.add_column(sa.Column("proposal_url", sa.String(500), nullable=True))
        t.add_column(sa.Column("proposal_sha", sa.String(64), nullable=True))
        t.add_column(sa.Column("proposal_files", sa.Integer(), nullable=True))
        t.add_column(sa.Column("proposal_found", _JSON, nullable=True))
        t.create_foreign_key("fk_places_repo_id", "repos", ["repo_id"], ["id"], ondelete="SET NULL")
        t.create_check_constraint("ck_places_copy_state", _COPY)
        t.create_check_constraint("ck_places_proposal_state", _PROPOSAL)


def downgrade() -> None:
    with op.batch_alter_table("places") as t:
        t.drop_constraint("ck_places_proposal_state", type_="check")
        t.drop_constraint("ck_places_copy_state", type_="check")
        t.drop_constraint("fk_places_repo_id", type_="foreignkey")
        for name in ("proposal_found", "proposal_files", "proposal_sha", "proposal_url", "proposal_number",
                     "proposal_state", "unsent_files", "from_chat_id", "copied_at", "copy_reason", "copy_state", "base_at",
                     "base_sha", "project_branch", "project_name", "repo_id"):
            t.drop_column(name)
