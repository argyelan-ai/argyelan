"""The server's record of a revision (ADR-130).

A ``revised`` journal line is read here: the entries from its anchor on leave
sight through :func:`chat_core.write.set_aside` under the revision, together
with every turn row whose message is the anchor (the bridge writes
``turn_started`` before the message entry), and an ``undo`` line puts them
back through ``put_back``. ``set_aside`` names its group by a ``move_id`` that
belongs to ``chat_moves``, so each revision gets a ``ChatMove`` row with the
revision's own id and direction :data:`MOVE`. That reuses the existing
grouping, foreign key and the very same set-aside table; the group is
recognised by that direction (not by a ``chat_revisions`` row), and goes only
with its chat.

A missing anchor or undo target moves nothing and is recorded ``unclear``
with a reason; the caller marks the session incomplete. ``undo`` must name
its target in ``undo_of`` — nothing is guessed.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select
from sqlmodel import select as model_select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import (
    REVISION_KINDS,
    Chat,
    ChatEvent,
    ChatMove,
    ChatRevision,
    ChatSetAside,
)
from app.services.chat_core import write
from app.services.chat_core.journal import parse_ts
from app.utils import utcnow

logger = logging.getLogger(__name__)

#: ``ChatMove.direction`` of a revision's set-aside group.
MOVE = "revision"

_entries = ChatEvent.__table__
_aside = ChatSetAside.__table__

#: What ``apply_line`` reports about a journal line.
APPLIED, DUPLICATE, UNCLEAR, REJECTED = "applied", "duplicate", "unclear", "rejected"


def anchor_parts(anchor: Any) -> tuple[str | None, str | None]:
    """``(source_key, native_ref)`` of a journal line's anchor. Rows carry
    ``source_key`` + ``native_ref``, never a row number."""
    if not isinstance(anchor, dict):
        return None, None
    key = anchor.get("source_key")
    if not isinstance(key, str) or not key:
        message = anchor.get("message")
        key = (message if message.startswith("msg:") else f"msg:{message}") if isinstance(message, str) and message else None
    ref = anchor.get("native_ref")
    return key if key and len(key) <= 300 else None, ref if isinstance(ref, str) and len(ref) <= 200 else None


def _message_id(anchor_key: str | None) -> str | None:
    return anchor_key.removeprefix("msg:") if anchor_key and anchor_key.startswith("msg:") else None


def _at(line: dict[str, Any]) -> datetime:
    return parse_ts(line.get("at")) or utcnow()


def _cut(ts: datetime | None, seq: int, message_id: str | None = None):
    """Entries at or behind a place in the chat's order ``(ts, seq)``, and
    all turn rows whose message is the anchor (``turn_started`` stands before
    the message entry)."""
    if ts is None:
        behind = _entries.c.seq >= seq
    else:
        behind = or_(_entries.c.ts > ts, and_(_entries.c.ts == ts, _entries.c.seq >= seq))
    if message_id is None:
        return behind
    return or_(behind, and_(_entries.c.kind == "turn", _entries.c.payload["message"].as_string() == message_id))


async def _ensure_move(db: AsyncSession, chat_id: uuid.UUID, revision_id: uuid.UUID, at: datetime) -> None:
    move = await db.get(ChatMove, revision_id)
    if move is None:
        db.add(ChatMove(id=revision_id, chat_id=chat_id, direction=MOVE, at=at, counts={}, copies={}))
        await db.flush()


async def _cut_of(
    db: AsyncSession, chat_id: uuid.UUID, move_id: uuid.UUID, anchor_key: str | None,
) -> tuple[datetime | None, int] | None:
    """Where the revision's anchor stood: in its own set-aside group, or (an
    undo puts the old anchor back) in the chat itself."""
    if not anchor_key:
        return None
    row = (
        await db.execute(
            select(_aside.c.ts, _aside.c.seq).where(
                _aside.c.chat_id == chat_id, _aside.c.move_id == move_id, _aside.c.source_key == anchor_key
            )
        )
    ).first()
    if row is None:
        row = (
            await db.execute(
                select(_entries.c.ts, _entries.c.seq).where(
                    _entries.c.chat_id == chat_id, _entries.c.source_key == anchor_key
                )
            )
        ).first()
    return (row.ts, int(row.seq)) if row is not None else None


async def _save(
    db: AsyncSession, revision_id: uuid.UUID, chat_id: uuid.UUID, kind: str, *, anchor_key: str | None,
    anchor_ref: str | None, leaf_before: str | None, at: datetime, line: dict[str, Any],
    session_id: uuid.UUID | None = None, state: str = "applied", why: str | None = None,
) -> ChatRevision:
    row = await db.get(ChatRevision, revision_id)
    if row is None:
        row = ChatRevision(
            revision_id=revision_id, chat_id=chat_id, kind=kind, created_at=at, attachments=[], state=state,
        )
        db.add(row)
    row.kind = kind
    if session_id is not None and row.session_id is None:
        row.session_id = session_id
    row.anchor_key = anchor_key
    row.anchor_ref = anchor_ref
    row.leaf_before = leaf_before
    row.state = state
    row.why = why
    row.applied_at = at if state == "applied" else None
    # Fields the route may already have written (open row) stay; if a journal
    # line names them, they are taken too.
    if isinstance(line.get("new_message_id"), str):
        row.new_message_id = line["new_message_id"][:200]
    if isinstance(line.get("text"), str):
        row.text = line["text"]
    if isinstance(line.get("attachments"), list):
        row.attachments = line["attachments"]
    await db.flush()
    return row


def _unclear_why_target(line: dict[str, Any]) -> tuple[uuid.UUID | None, str]:
    value = line.get("undo_of")
    if value is None:
        return None, "missing_undo_of"
    try:
        return uuid.UUID(str(value)), None
    except (ValueError, TypeError):
        return None, "bad_undo_of"


async def apply_line(
    db: AsyncSession, chat: Chat, line: dict[str, Any], session_id: uuid.UUID | None = None,
) -> tuple[ChatRevision | None, str]:
    """Read one ``revised`` journal line. Called under the chat's lock, in the
    same transaction as the entries of the piece. Does not commit.

    Returns the revision row and one of :data:`APPLIED`, :data:`DUPLICATE`,
    :data:`UNCLEAR`, :data:`REJECTED`."""
    try:
        revision_id = uuid.UUID(str(line.get("revision_id")))
    except (ValueError, TypeError):
        logger.warning("chat %s: revised line without a revision_id", chat.id)
        return None, REJECTED
    kind = line.get("kind") if line.get("kind") in REVISION_KINDS else None
    if kind is None:
        logger.warning("chat %s: revised %s has an unknown kind %.20r", chat.id, revision_id, line.get("kind"))
        return None, REJECTED
    existing = await db.get(ChatRevision, revision_id)
    if existing is not None and existing.chat_id != chat.id:
        logger.warning("chat %s: revision %s belongs to another chat; line rejected", chat.id, revision_id)
        return None, REJECTED
    if existing is not None and existing.state == "applied":
        return existing, DUPLICATE

    anchor_key, anchor_ref = anchor_parts(line.get("anchor"))
    leaf_before = line.get("leaf_before") if isinstance(line.get("leaf_before"), str) else None
    at = _at(line)

    if kind in ("edit", "again", "remove"):
        found = (
            await db.execute(
                select(_entries.c.ts, _entries.c.seq).where(
                    _entries.c.chat_id == chat.id, _entries.c.source_key == anchor_key
                )
            )
        ).first() if anchor_key else None
        if found is None:
            return await _save(
                db, revision_id, chat.id, kind, anchor_key=anchor_key, anchor_ref=anchor_ref,
                leaf_before=leaf_before, at=at, line=line, session_id=session_id,
                state="unclear", why="unknown_anchor",
            ), UNCLEAR
        await _ensure_move(db, chat.id, revision_id, at)
        await write.set_aside(db, chat, revision_id, _cut(found.ts, int(found.seq), _message_id(anchor_key)))
        return await _save(
            db, revision_id, chat.id, kind, anchor_key=anchor_key, anchor_ref=anchor_ref,
            leaf_before=leaf_before, at=at, line=line, session_id=session_id,
        ), APPLIED

    # undo: only undo_of names the revision; a missing or unknown target
    # moves nothing and is recorded unclear, never applied.
    target_id, why = _unclear_why_target(line)
    target_row = await db.get(ChatRevision, target_id) if target_id is not None else None
    if target_id is not None and target_row is not None and target_row.chat_id != chat.id:
        logger.warning("chat %s: undo %s names a revision of another chat; line rejected", chat.id, revision_id)
        return await _save(
            db, revision_id, chat.id, "undo", anchor_key=anchor_key, anchor_ref=anchor_ref,
            leaf_before=leaf_before, at=at, line=line, session_id=session_id,
            state="unclear", why="foreign_target",
        ), UNCLEAR
    if why is None and target_id is not None and target_row is None:
        move = await db.get(ChatMove, target_id)
        if move is None or move.chat_id != chat.id or move.direction != MOVE:
            why = "unknown_target"
    if why is None and target_row is not None:
        if target_row.state != "applied":
            why = "target_not_applied"
        elif target_row.undone_by is not None:
            why = "already_undone"
    if why is not None:
        return await _save(
            db, revision_id, chat.id, "undo", anchor_key=anchor_key, anchor_ref=anchor_ref,
            leaf_before=leaf_before, at=at, line=line, session_id=session_id,
            state="unclear", why=why,
        ), UNCLEAR

    target_key = (target_row.anchor_key if target_row is not None else None) or anchor_key
    target_ref = (target_row.anchor_ref if target_row is not None else None) or anchor_ref
    cut = await _cut_of(db, chat.id, target_id, target_key)
    if cut is None:
        return await _save(
            db, revision_id, chat.id, "undo", anchor_key=target_key, anchor_ref=target_ref,
            leaf_before=leaf_before, at=at, line=line, session_id=session_id,
            state="unclear", why="anchor_gone",
        ), UNCLEAR
    await _ensure_move(db, chat.id, revision_id, at)
    await write.set_aside(db, chat, revision_id, _cut(cut[0], cut[1], _message_id(target_key)))
    await write.put_back(db, chat, target_id, _aside.c.chat_id == chat.id)
    if target_row is not None:
        target_row.undone_by = revision_id
        db.add(target_row)
        await db.flush()
    return await _save(
        db, revision_id, chat.id, "undo", anchor_key=target_key, anchor_ref=target_ref,
        leaf_before=leaf_before, at=at, line=line, session_id=session_id,
    ), APPLIED
