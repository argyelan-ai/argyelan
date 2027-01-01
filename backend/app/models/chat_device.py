"""Devices a chat may use (``docs/specs/chat-devices.md``): the access MC has
to a machine of the operator, the windows a chat got, and what ran in them.

The host registry (``hosts``) stays the list of machines. Its SSH fields open
a machine to the model lifecycle, so the access has an address, an account and
a key of its own and those fields stay empty for such a device.

What may be there once only is a matter of the database, not of the code: one
open window and one open ask per chat and device, one command at a time per
device, and one device per machine (its host key, its address).
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
    true,
)
from sqlmodel import Field, SQLModel

from app.utils import utcnow

DEVICE_SYSTEMS = ("windows",)
#: ``waiting``: the setup command has not run on it yet; ``removing``: access
#: was taken away and the device is not cleaned up yet. No row: no access.
ACCESS_STATES = ("waiting", "ready", "removing")
#: What the last check found: ``off`` no answer, ``closed`` answers without
#: SSH, ``refused`` the key was not accepted, ``changed`` another host key.
CHECK_RESULTS = ("ok", "off", "closed", "refused", "changed")
#: ``ended``: by somebody or something; ``lapsed``: its time was over, or
#: nobody answered the ask.
VISIT_STATES = ("asked", "open", "declined", "ended", "lapsed")
VISIT_WANTS = ("access", "more")
VISIT_SPANS = ("hour", "today")
#: ``switched_off``: ``CHAT_DEVICES`` went off; ``lengthened``: an ask for more
#: time whose yes went into the window that was open.
VISIT_ENDS = ("time", "person", "locked", "removed", "key_changed", "chat_deleted", "restored", "unanswered",
              "switched_off", "lengthened")
#: ``unknown``: nobody saw its end. It is never repeated.
RUN_STATES = ("running", "ok", "failed", "stopped", "unknown")
#: The longest a command may run, in seconds.
RUN_LIMIT_S = 600


def _one_of(column: str, words: tuple[str, ...], *, empty: bool = False) -> str:
    check = f"{column} IN (" + ", ".join(f"'{word}'" for word in words) + ")"
    return f"{column} IS NULL OR {check}" if empty else check


ACCESS_CHECKS = {
    "ck_device_access_system": _one_of("system", DEVICE_SYSTEMS),
    "ck_device_access_state": _one_of("state", ACCESS_STATES),
    "ck_device_access_check_result": _one_of("check_result", CHECK_RESULTS, empty=True),
    "ck_device_access_ready": "state <> 'ready' OR host_key IS NOT NULL",
    "ck_device_access_setup": "(setup_hash IS NULL) = (setup_until IS NULL)",
    "ck_device_access_removing": "state <> 'removing' OR removing_since IS NOT NULL",
    "ck_device_access_removing_no_word": "state <> 'removing' OR setup_hash IS NULL",
    # Two words, no comment: with one, the same key could stand there twice.
    "ck_device_access_host_key":
        "host_key IS NULL OR (host_key LIKE 'ssh-ed25519 %' AND host_key NOT LIKE 'ssh-ed25519 % %')",
    "ck_device_access_address": "address = lower(address)",
}
VISIT_CHECKS = {
    "ck_device_visits_state": _one_of("state", VISIT_STATES),
    "ck_device_visits_wants": _one_of("wants", VISIT_WANTS),
    "ck_device_visits_span": _one_of("span", VISIT_SPANS, empty=True),
    "ck_device_visits_ended_why": _one_of("ended_why", VISIT_ENDS, empty=True),
    "ck_device_visits_asked": "state <> 'asked' OR (asked_at IS NOT NULL AND ask_until IS NOT NULL)",
    "ck_device_visits_open": "state <> 'open' OR (span IS NOT NULL AND opened_at IS NOT NULL AND until IS NOT NULL)",
    # Also a "No" has its time: whether the person wrote since is asked by it.
    "ck_device_visits_ended_at": "(state IN ('asked', 'open')) = (ended_at IS NULL)",
    "ck_device_visits_ended": "state <> 'ended' OR ended_why IS NOT NULL",
}
RUN_CHECKS = {
    "ck_device_runs_state": _one_of("state", RUN_STATES),
    "ck_device_runs_running_holds": "state <> 'running' OR holds",
    "ck_device_runs_done_lets_go": "state IN ('running', 'unknown') OR NOT holds",
    "ck_device_runs_limit": f"limit_s BETWEEN 1 AND {RUN_LIMIT_S}",
}


def _checks(checks: dict[str, str]) -> tuple[CheckConstraint, ...]:
    return tuple(CheckConstraint(check, name=name) for name, check in checks.items())


def _one_row_where(name: str, where: str, *columns: str) -> Index:
    return Index(name, *columns, unique=True, postgresql_where=text(where), sqlite_where=text(where))


def _time(*, nullable: bool = True) -> Column:
    return Column(DateTime(timezone=True), nullable=nullable)


def _written() -> Column:
    return Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class DeviceAccess(SQLModel, table=True):
    """What MC needs to reach a device for chats; at most one per host."""

    __tablename__ = "device_access"
    __table_args__ = (
        *_checks(ACCESS_CHECKS),
        UniqueConstraint("host_key", name="uq_device_access_host_key"),
        # Not while it is being removed: another machine may have got the address.
        _one_row_where("uq_device_access_address", "state <> 'removing'", "address"),
    )

    #: RESTRICT, as for the key: a device that still has MC's key on it must
    #: not be forgotten by deleting its row.
    host_id: uuid.UUID = Field(sa_column=Column(Uuid(), ForeignKey("hosts.id", ondelete="RESTRICT"), primary_key=True))
    system: str = Field(default="windows", sa_column=Column(String(20), nullable=False, server_default="windows"))
    address: str = Field(max_length=255)
    account: str = Field(max_length=64)
    credential_id: uuid.UUID = Field(
        sa_column=Column(Uuid(), ForeignKey("credentials.id", ondelete="RESTRICT"), nullable=False, unique=True)
    )
    state: str = Field(default="waiting", sa_column=Column(String(20), nullable=False, server_default="waiting"))
    #: No chat gets in, and none may ask.
    locked: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: The public key line without its comment, as the device reported it or
    #: the person pasted it. Never learned from a connection, never taken over from
    #: ``hosts.ssh_host_key``.
    host_key: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    host_key_at: datetime | None = Field(default=None, sa_column=_time())
    #: SHA-256 of the one-time word of the setup command, never the word.
    setup_hash: str | None = Field(default=None, sa_column=Column(String(64), nullable=True, unique=True))
    setup_until: datetime | None = Field(default=None, sa_column=_time())
    checked_at: datetime | None = Field(default=None, sa_column=_time())
    check_result: str | None = Field(default=None, max_length=20)
    removing_since: datetime | None = Field(default=None, sa_column=_time())
    created_at: datetime = Field(default_factory=utcnow, sa_column=_written())
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"), onupdate=utcnow),
    )


class DeviceVisit(SQLModel, table=True):
    """An ask and the window that came of it. It outlives the access, the
    device and the chat: the record of what was allowed stays."""

    __tablename__ = "device_visits"
    __table_args__ = (
        *_checks(VISIT_CHECKS),
        _one_row_where("uq_device_visits_asked", "state = 'asked'", "host_id", "chat_id"),
        _one_row_where("uq_device_visits_open", "state = 'open'", "host_id", "chat_id"),
        Index("ix_device_visits_host_created", "host_id", "created_at"),
        Index("ix_device_visits_state_until", "state", "until"),
    )

    #: Also the id of the ask. A window without an ask gets it from the client.
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    host_id: uuid.UUID | None = Field(default=None, foreign_key="hosts.id", nullable=True, ondelete="SET NULL")
    #: As it was called then.
    host_name: str = Field(max_length=128)
    chat_id: uuid.UUID | None = Field(default=None, foreign_key="chats.id", nullable=True, ondelete="SET NULL")
    chat_title: str | None = Field(default=None, max_length=200)
    state: str = Field(max_length=20)
    wants: str = Field(default="access", sa_column=Column(String(10), nullable=False, server_default="access"))
    why: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The first command, masked, in full.
    command: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: Both NULL: the person opened the window without an ask.
    asked_at: datetime | None = Field(default=None, sa_column=_time())
    ask_until: datetime | None = Field(default=None, sa_column=_time())
    span: str | None = Field(default=None, max_length=10)
    opened_at: datetime | None = Field(default=None, sa_column=_time())
    until: datetime | None = Field(default=None, sa_column=_time())
    opened_by: uuid.UUID | None = Field(default=None, foreign_key="users.id", nullable=True, ondelete="SET NULL")
    ended_at: datetime | None = Field(default=None, sa_column=_time())
    ended_why: str | None = Field(default=None, max_length=20)
    #: When the chat was told that it may go on.
    told_at: datetime | None = Field(default=None, sa_column=_time())
    created_at: datetime = Field(default_factory=utcnow, sa_column=_written())


class DeviceRun(SQLModel, table=True):
    """One command in a visit."""

    __tablename__ = "device_runs"
    __table_args__ = (
        *_checks(RUN_CHECKS),
        # The database, not the code, lets one command at a time onto a device.
        _one_row_where("uq_device_runs_holds", "holds", "host_id"),
        Index("ix_device_runs_visit_started", "visit_id", "started_at"),
    )

    #: Given by the caller, so no default: one id runs once.
    id: uuid.UUID = Field(primary_key=True)
    visit_id: uuid.UUID = Field(foreign_key="device_visits.id", ondelete="CASCADE")
    host_id: uuid.UUID | None = Field(default=None, foreign_key="hosts.id", nullable=True, ondelete="SET NULL")
    #: Masked. NULL once the chat was purged.
    command: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    limit_s: int
    state: str = Field(default="running", sa_column=Column(String(20), nullable=False, server_default="running"))
    reason: str | None = Field(default=None, max_length=40)
    #: It keeps the device; also while ``unknown``, until its end is proven or
    #: ``holds_until`` (its limit plus 60 s) is over.
    holds: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default=true()))
    holds_until: datetime = Field(sa_column=_time(nullable=False))
    #: Of the starter on the device; the start time as the device says it. A
    #: process number is used again, the two together are not.
    pid: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    pid_started: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    started_at: datetime = Field(sa_column=_time(nullable=False))
    ended_at: datetime | None = Field(default=None, sa_column=_time())
    stop_asked_at: datetime | None = Field(default=None, sa_column=_time())
    #: Codes of Windows go up to 2^32 - 1.
    exit_code: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    #: Masked, at most 16 KB.
    output: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    output_cut: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: How many places were masked.
    masked: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    created_at: datetime = Field(default_factory=utcnow, sa_column=_written())
