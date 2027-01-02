"""A revision in a chat's record (ADR-130): ``chat_revisions``.

One movement of a person on their last own message — edit, again, remove or
undo — with its anchor as ``source_key`` + ``native_ref`` (never a row id),
the leaf it left, the session whose journal wrote it (``session_id``), the
state of the request and, for an edit/again, the new message. The entries
from the anchor on are set aside in ``chat_set_aside``
under a ``chat_moves`` row with the same id and direction ``revision``; that
group is never cleaned up after 30 days, only with its chat.

Way back: the table goes. It refuses only while entries really lie aside
under a revision (``chat_set_aside`` rows of a ``chat_moves`` row with
direction ``revision``): revision rows or empty groups alone do not stop it.
With ``alembic -x drop_revisions=yes downgrade ...`` it goes anyway and says
how many entries are lost from sight; that drops those set-aside entries,
their revision groups and ``chat_revisions`` deliberately. Otherwise restore
the backup from before the update (or delete a chat only once it is purged).

Revision ID: 0256_chat_revisions
Revises: 0255_chat_devices
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "0256_chat_revisions"
down_revision = "0255_chat_devices"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")
_TIME = sa.DateTime(timezone=True)
_KINDS = ("edit", "again", "remove", "undo")
_STATES = ("open", "applied", "refused", "unclear")
_KIND_CHECK = "kind IN (" + ", ".join(f"'{k}'" for k in _KINDS) + ")"
_STATE_CHECK = "state IN (" + ", ".join(f"'{s}'" for s in _STATES) + ")"


def upgrade() -> None:
    op.create_table(
        "chat_revisions",
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("anchor_key", sa.String(300), nullable=True),
        sa.Column("anchor_ref", sa.String(200), nullable=True),
        sa.Column("leaf_before", sa.String(200), nullable=True),
        sa.Column("new_message_id", sa.String(200), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("attachments", _JSON, nullable=False, server_default="[]"),
        sa.Column("state", sa.String(20), nullable=False, server_default="open"),
        sa.Column("why", sa.String(40), nullable=True),
        sa.Column("undone_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", _TIME, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("applied_at", _TIME, nullable=True),
        sa.CheckConstraint(_KIND_CHECK, name="ck_chat_revisions_kind"),
        sa.CheckConstraint(_STATE_CHECK, name="ck_chat_revisions_state"),
    )
    op.create_index("ix_chat_revisions_chat_created", "chat_revisions", ["chat_id", "created_at"])
    op.create_index("ix_chat_revisions_session", "chat_revisions", ["session_id"])


def downgrade() -> None:
    asked = context.get_x_argument(as_dictionary=True)
    drop = asked.get("drop_revisions") == "yes"
    if not context.is_offline_mode():
        bind = op.get_bind()
        insp = sa.inspect(bind)
        aside = 0
        if insp.has_table("chat_moves") and insp.has_table("chat_set_aside"):
            aside = bind.execute(sa.text(
                "SELECT count(*) FROM chat_set_aside a JOIN chat_moves m ON m.id = a.move_id "
                "WHERE m.direction = 'revision'")).scalar_one()
        if aside and not drop:
            raise RuntimeError(
                f"{aside} entries lie aside under revisions: going back would leave them to the old code, "
                "which cleans them after 30 days and cannot undo them. Run "
                "'alembic -x drop_revisions=yes downgrade ...' to drop these entries (lost from sight), their "
                "revision groups and chat_revisions, or restore the backup from before the update.")
        if drop:
            print(f"drop_revisions: {aside} entries set aside under revisions are lost from sight; "
                  "their groups and chat_revisions go too.")
            if insp.has_table("chat_set_aside") and insp.has_table("chat_moves"):
                bind.execute(sa.text(
                    "DELETE FROM chat_set_aside WHERE move_id IN "
                    "(SELECT id FROM chat_moves WHERE direction = 'revision')"))
            if insp.has_table("chat_moves"):
                bind.execute(sa.text("DELETE FROM chat_moves WHERE direction = 'revision'"))
        elif insp.has_table("chat_moves"):
            if insp.has_table("chat_set_aside"):
                bind.execute(sa.text(
                    "DELETE FROM chat_moves WHERE direction = 'revision' "
                    "AND id NOT IN (SELECT move_id FROM chat_set_aside)"))
            else:
                bind.execute(sa.text("DELETE FROM chat_moves WHERE direction = 'revision'"))
    op.drop_table("chat_revisions")
