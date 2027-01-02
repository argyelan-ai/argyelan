"""The server's record of a revision (ADR-130).

A ``revised`` journal line is read here: the entries from its anchor on leave
sight through :func:`chat_core.write.set_aside` under the revision, and an
``undo`` line puts them back through ``put_back``. ``set_aside`` names its
group by a ``move_id`` that belongs to ``chat_moves``, so each revision gets a
``ChatMove`` row with the revision's own id and direction :data:`MOVE`. That
reuses the existing grouping, foreign key and the very same set-aside table,
and the clean-up skips this direction because revisions go only with their
chat.

Late lines of an abandoned path are handled by the ingester: an entry whose
key lies in ``chat_set_aside`` is updated there and never becomes visible.
"""
from __future__ import annotations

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

#: ``ChatMove.direction`` of a revision's set-aside group.
MOVE = "revision"

_entries = ChatEvent.__table__
_aside = ChatSetAside.__table__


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


def _at(line: dict[str, Any]) -> datetime:
    return parse_ts(line.get("at")) or utcnow()


def _cut(ts: datetime | None, seq: int):
    """Entries at or behind a place in the chat's order ``(ts, seq)``."""
    if ts is None:
        return _entries.c.seq >= seq
    return or_(_entries.c.ts > ts, and_(_entries.c.ts == ts, _entries.c.seq >= seq))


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
) -> ChatRevision:
    row = await db.get(ChatRevision, revision_id)
    if row is None:
        row = ChatRevision(
            revision_id=revision_id, chat_id=chat_id, kind=kind, created_at=at, attachments=[], state="applied",
        )
        db.add(row)
    row.kind = kind
    row.anchor_key = anchor_key
    row.anchor_ref = anchor_ref
    row.leaf_before = leaf_before
    row.state = "applied"
    row.why = None
    row.applied_at = at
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


async def _undo_target(
    db: AsyncSession, chat_id: uuid.UUID, line: dict[str, Any], anchor_key: str | None, anchor_ref: str | None,
    leaf_after: str | None,
) -> ChatRevision | None:
    rows = list(
        (
            await db.exec(
                model_select(ChatRevision).where(
                    ChatRevision.chat_id == chat_id,
                    ChatRevision.state == "applied",
                    ChatRevision.undone_by.is_(None),
                )
            )
        ).all()
    )
    if not rows:
        return None

    def newest(found: list[ChatRevision]) -> ChatRevision | None:
        return max(found, key=lambda r: (r.applied_at or r.created_at), default=None)

    if (given := line.get("undo_of") or line.get("target_revision_id")) is not None:
        try:
            wanted = uuid.UUID(str(given))
        except (ValueError, TypeError):
            wanted = None
        if wanted is not None:
            same = [r for r in rows if r.revision_id == wanted]
            if same:
                return same[0]
    if leaf_after is not None:
        if found := [r for r in rows if r.leaf_before == leaf_after]:
            return newest(found)
    if anchor_key is not None:
        if found := [r for r in rows if r.anchor_key == anchor_key]:
            return newest(found)
    if anchor_ref is not None:
        if found := [r for r in rows if r.anchor_ref == anchor_ref]:
            return newest(found)
    return newest(rows)


async def apply_line(db: AsyncSession, chat: Chat, line: dict[str, Any]) -> ChatRevision | None:
    """Read one ``revised`` journal line. Called under the chat's lock, in the
    same transaction as the entries of the piece. Does not commit."""
    try:
        revision_id = uuid.UUID(str(line.get("revision_id")))
    except (ValueError, TypeError):
        return None
    kind = line.get("kind") if line.get("kind") in REVISION_KINDS else None
    if kind is None:
        return None
    existing = await db.get(ChatRevision, revision_id)
    if existing is not None and existing.state == "applied":
        return existing  # the same line read again moves nothing

    anchor_key, anchor_ref = anchor_parts(line.get("anchor"))
    leaf_before = line.get("leaf_before") if isinstance(line.get("leaf_before"), str) else None
    leaf_after = line.get("leaf_after") if isinstance(line.get("leaf_after"), str) else None
    at = _at(line)

    if kind in ("edit", "again", "remove"):
        found = (
            await db.execute(
                select(_entries.c.ts, _entries.c.seq).where(
                    _entries.c.chat_id == chat.id, _entries.c.source_key == anchor_key
                )
            )
        ).first() if anchor_key else None
        if found is not None:
            await _ensure_move(db, chat.id, revision_id, at)
            await write.set_aside(db, chat, revision_id, _cut(found.ts, int(found.seq)))
        return await _save(
            db, revision_id, chat.id, kind, anchor_key=anchor_key, anchor_ref=anchor_ref,
            leaf_before=leaf_before, at=at, line=line,
        )

    # undo: put the last chosen revision's path back, and set the path left
    # behind aside under this undo revision so a later undo can return to it.
    target = await _undo_target(db, chat.id, line, anchor_key, anchor_ref, leaf_after)
    if target is not None:
        cut = await _cut_of(db, chat.id, target.revision_id, target.anchor_key or anchor_key)
        if cut is not None:
            await _ensure_move(db, chat.id, revision_id, at)
            await write.set_aside(db, chat, revision_id, _cut(cut[0], cut[1]))
        await write.put_back(db, chat, target.revision_id)
        target.undone_by = revision_id
        db.add(target)
        await db.flush()
        undo_key, undo_ref = target.anchor_key or anchor_key, target.anchor_ref or anchor_ref
    else:
        undo_key, undo_ref = anchor_key, anchor_ref
    return await _save(
        db, revision_id, chat.id, "undo", anchor_key=undo_key, anchor_ref=undo_ref,
        leaf_before=leaf_before, at=at, line=line,
    )
