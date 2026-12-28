"""A chat's own computer (ADR-121): the place its container runs in.

One row per place: what state it is in, the image digest its container was
made from, whether it may read the GitHub key, when it was last used, and
when its container was last made new. A chat that works on a GitHub project
(ADR-124) has that here too: which one, the copy MC made, the proposal back.
``chats.place_id`` is the only link to a chat.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, String, Uuid, false, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.utils import utcnow

#: What a place can be. ``off`` = its container is stopped or not made yet,
#: files and programs stay; ``starting`` = it comes up; ``on`` = the chat runs
#: in it; ``paused`` = frozen, ready at once, its memory stays taken;
#: ``failed`` = it did not come up.
PLACE_STATES = ("off", "starting", "on", "paused", "failed")
STATE_CHECK = "state IN (" + ", ".join(f"'{state}'" for state in PLACE_STATES) + ")"

#: The copy of the chat's project. ``unreachable``: there is none (why:
#: ``copy_reason``), and no turn starts without one. NULL: no project.
COPY_CHECK = "copy_state IS NULL OR copy_state IN ('fetching', 'ready', 'unreachable')"
#: The newest try to send what changed in the copy; NULL: none.
PROPOSAL_CHECK = "proposal_state IS NULL OR proposal_state IN ('sending', 'sent', 'held', 'failed')"


class ChatPlace(SQLModel, table=True):
    __tablename__ = "places"
    __table_args__ = (
        CheckConstraint(STATE_CHECK, name="ck_places_state"),
        CheckConstraint(COPY_CHECK, name="ck_places_copy_state"),
        CheckConstraint(PROPOSAL_CHECK, name="ck_places_proposal_state"),
        # Which paused place was used longest ago.
        Index("ix_places_state_last_used", "state", "last_used_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    state: str = Field(default="off", sa_column=Column(String(20), nullable=False, server_default="off"))
    #: The image digest its container was made from.
    image: str | None = Field(default=None, max_length=300)
    #: May this place read the GitHub key.
    github: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    last_used_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: When its container was last made new for a place that had one before
    #: (a renewal, or a container that was gone): its installed programs went
    #: then. NULL: never since its first start.
    renewed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")),
    )

    # -- the chat's GitHub project (ADR-124); a place without one: all NULL --

    #: Its row in ``repos``. NULL beside a branch: the repository was
    #: disconnected; the copy stays and works on, nothing can be sent.
    repo_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(Uuid(), ForeignKey("repos.id", name="fk_places_repo_id", ondelete="SET NULL"),
                                       nullable=True)
    )
    #: "owner/name" as chosen, for showing it.
    project_name: str | None = Field(default=None, max_length=200)
    #: The branch the copy was made from. Set = this chat has a project.
    project_branch: str | None = Field(default=None, max_length=255)
    #: The commit the copy was made from, and its date.
    base_sha: str | None = Field(default=None, max_length=64)
    base_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    copy_state: str | None = Field(default=None, max_length=20)
    #: Why it is ``unreachable``, as a code (``project_copy``).
    copy_reason: str | None = Field(default=None, max_length=60)
    #: The copy is whole and the agent's own from here on: MC never writes
    #: into it again. Without a branch: the chat dropped its project, and the
    #: agent goes on in the same folder, emptied then.
    copied_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: "Start over" made this chat: the one that keeps the earlier changes.
    from_chat_id: uuid.UUID | None = Field(default=None)
    unsent_files: int | None = Field(default=None)
    proposal_state: str | None = Field(default=None, max_length=20)
    proposal_number: int | None = Field(default=None)
    proposal_url: str | None = Field(default=None, max_length=500)
    proposal_sha: str | None = Field(default=None, max_length=64)
    proposal_files: int | None = Field(default=None)
    proposal_found: list[dict[str, Any]] | None = Field(
        default=None, sa_column=Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    )
