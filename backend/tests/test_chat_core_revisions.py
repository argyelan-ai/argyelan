"""A revision in the server's record (ADR-130): the journal line ``revised``
sets the abandoned path aside under its revision, undo puts it back, late
lines stay aside, and the clean-up leaves revisions alone.

Every journal here is built through :func:`turn`, which writes lines in the
order of the bridge: ``turn_started`` before the message entry (compared with
the recorded ``stop`` fixture below)."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import timedelta, timezone

import pytest
from sqlalchemy import text as sqltext
from sqlalchemy import update
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import (
    Chat,
    ChatEvent,
    ChatMove,
    ChatRevision,
    ChatSession,
    ChatSentMessage,
    ChatSetAside,
)
from app.services import chat_messages, chat_record, chat_record_search
from app.services.chat_core import handover, read
from app.services.chat_core.journal import parse_ts
from app.services.chat_core.revisions import MOVE
from app.utils import utcnow
from tests.chat_journal_kit import Journal, core_chat, entries, from_before, session_row, source, to_end
from tests.test_chat_core_handover import moved_case, place  # noqa: F401
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("flag_on", "from_before"),
]

ADMIN = type("U", (), {"role": "admin", "id": None})()


@pytest.fixture(autouse=True)
def mode_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


def entry_line(j: Journal, turn: str, key: str, role: str, text: str, *, message: str | None = None,
               origin: str | None = None, ts: str | None = None) -> dict:
    data = {"role": role, "text": text}
    if role == "user":
        data |= {"origin": origin or "operator", "message": message or key.removeprefix("msg:")}
    fields = {"turn": turn, "key": key, "kind": "message", "native_ref": None, "data": data}
    if ts is not None:
        fields["ts"] = ts
    return j.line("entry", **fields)


def turn(j: Journal, t: str, m: str, text_: str, *, answer: str | None = "answer", attempt: int = 1,
         accepted: bool = True, middle: tuple[dict, ...] = (), ts: str | None = None) -> list[dict]:
    """One turn in the order the bridge writes it: accepted message (if any),
    ``turn_started``, the message entry, its answer, extra lines, end."""
    lines: list[dict] = []
    if accepted:
        lines.append(j.line("message", id=m, status="accepted", attempt=attempt, origin="operator", text=text_))
    lines.append(j.line("turn_started", turn=t, trigger="message", message=m, attempt=attempt))
    lines.append(entry_line(j, t, f"msg:{m}", "user", text_, message=m, ts=ts))
    if answer is not None:
        lines.append(entry_line(j, t, f"e:{t}:1", "assistant", answer, ts=ts))
    lines.extend(middle() if callable(middle) else middle)
    lines.append(j.line("turn_ended", turn=t, reason="completed", by="harness"))
    return lines


def tool_entry(j: Journal, t: str, key: str, status: str, result: str | None, **data) -> dict:
    return j.line("entry", turn=t, key=key, kind="tool", native_ref=None, data={
        "status": status, "kind": "execute", "name": "bash", "title": "$ ls", "call": key.rsplit(":", 1)[-1],
        "input": {}, "result": result, **data})


def base(j: Journal) -> list[dict]:
    return [
        *turn(j, "t1", "m1", "first message", answer="first answer"),
        *turn(j, "t2", "m2", "second message", answer="second answer"),
    ]


def revised(j: Journal, revision_id, kind: str, message: str | None = "m2", ref: str | None = "ref-m2", *,
            before: str = "leaf-tip", after: str = "leaf-parent", **more) -> dict:
    return j.line(
        "revised", revision_id=str(revision_id), kind=kind,
        anchor={"message": message, "native_ref": ref},
        leaf_before=before, leaf_after=after, **more,
    )


async def texts(chat_id) -> list[str]:
    return [e["event"]["text"] for e in await entries(chat_id)
            if e["event"].get("kind") == "message"]


async def keys(chat_id) -> list[str]:
    return [e["key"] for e in await entries(chat_id)]


async def aside_rows(chat_id) -> list[ChatSetAside]:
    async with _db() as s:
        return list((await s.exec(select(ChatSetAside).where(ChatSetAside.chat_id == chat_id))).all())


async def revision_rows(chat_id) -> list[ChatRevision]:
    async with _db() as s:
        return list((await s.exec(select(ChatRevision).where(ChatRevision.chat_id == chat_id))).all())


async def start(tmp_path):
    j = Journal(tmp_path).open()
    chat = await core_chat(j.native)
    return j, chat


async def feed(j: Journal, chat, *lines) -> None:
    j.write(*lines)
    await to_end(source(j, chat.id))


# ── The helper writes the bridge's order ─────────────────────────────────


# ── The movement ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["edit", "again", "remove"])
async def test_edit_again_remove_and_undo_from_a_journal(tmp_path, kind):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]

    rid, undo_id = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, kind, before="tip-old", after="parent-old"))
    assert await texts(chat.id) == ["first message", "first answer"]
    (row,) = await revision_rows(chat.id)
    assert (row.revision_id, row.kind, row.state, row.anchor_key, row.anchor_ref, row.leaf_before) == (
        rid, kind, "applied", "msg:m2", "ref-m2", "tip-old")
    assert row.applied_at is not None and row.chat_id == chat.id
    assert {r.source_key for r in await aside_rows(chat.id)} == {"turn:t2", "msg:m2", "e:t2:1"}
    async with _db() as s:
        move = await s.get(ChatMove, rid)
        assert move is not None and move.direction == MOVE

    await feed(j, chat, revised(j, undo_id, "undo", before="tip-new", after="tip-old", undo_of=str(rid)))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[rid].undone_by == undo_id
    assert rows[undo_id].kind == "undo" and rows[undo_id].state == "applied"
    assert not [r for r in await aside_rows(chat.id) if r.move_id == rid]


async def test_turn_row_of_anchor_message_goes_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit"))
    assert "turn:t2" not in await keys(chat.id)
    assert await keys(chat.id) == ["turn:t1", "msg:m1", "e:t1:1"]


async def test_the_same_revised_line_twice_moves_nothing_twice(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    line = revised(j, rid, "edit", before="tip-old", after="parent-old")
    await feed(j, chat, line)
    await feed(j, chat, *turn(j, "t3", "m2b", "edited second", answer=None))
    assert await texts(chat.id) == ["first message", "first answer", "edited second"]
    await feed(j, chat, revised(j, rid, "edit", before="tip-old", after="parent-old"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second"]
    assert len(await revision_rows(chat.id)) == 1
    assert {r.source_key for r in await aside_rows(chat.id)} == {"turn:t2", "msg:m2", "e:t2:1"}


async def test_two_revisions_and_undo_of_the_newer_only(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2, undo = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, *turn(j, "t3", "m2n", "edited second", answer="edited answer"))
    await feed(j, chat, revised(j, r2, "again", message="m2n", ref="ref-m2n",
                                before="tip-1", after="parent-m2n"))
    assert await texts(chat.id) == ["first message", "first answer"]
    await feed(j, chat, revised(j, undo, "undo", message="m2n", ref="ref-m2n",
                                before="tip-2", after="tip-1", undo_of=str(r2)))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[r1].undone_by is None and rows[r2].undone_by == undo
    assert {r.source_key for r in await aside_rows(chat.id) if r.move_id == r1} == {"turn:t2", "msg:m2", "e:t2:1"}
    assert not [r for r in await aside_rows(chat.id) if r.move_id == r2]


async def test_undo_after_undo_restores_the_first_path(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2, u2, u1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, *turn(j, "t3", "m2n", "edited second", answer="edited answer"))
    await feed(j, chat, revised(j, r2, "remove", message="m2n", ref="ref-m2n",
                                before="tip-1", after="parent-m2n"))
    await feed(j, chat, revised(j, u2, "undo", message="m2n", ref="ref-m2n",
                                before="tip-2", after="tip-1", undo_of=str(r2)))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    await feed(j, chat, revised(j, u1, "undo", message="m2", ref="ref-m2",
                                before="tip-3", after="tip-0", undo_of=str(r1)))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[r2].undone_by == u2 and rows[r1].undone_by == u1


async def test_undo_of_the_undo_returns_to_the_new_path(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, u1, u2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, *turn(j, "t3", "m2n", "edited second", answer="edited answer"))
    await feed(j, chat, revised(j, u1, "undo", before="tip-1", after="tip-0", undo_of=str(r1)))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    await feed(j, chat, revised(j, u2, "undo", before="tip-0", after="tip-1", undo_of=str(u1)))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[u1].undone_by == u2 and rows[r1].undone_by == u1


async def test_undo_of_names_the_target_even_when_the_leaf_differs(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2, undo = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, *turn(j, "t3", "m2n", "edited second", answer="edited answer"))
    await feed(j, chat, revised(j, r2, "edit", message="m2n", ref="ref-m2n",
                                before="tip-1", after="parent-m2n"))
    # The leaf names the newer revision, but undo_of names the older one.
    await feed(j, chat, revised(j, undo, "undo", message="m2", ref="ref-m2",
                                before="tip-2", after="tip-1", undo_of=str(r1)))
    got = await texts(chat.id)
    assert "second message" in got and "second answer" in got
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[r1].undone_by == undo and rows[r2].undone_by is None


async def test_undo_without_undo_of_is_unclear(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0", after="P"))
    undo = uuid.uuid4()
    await feed(j, chat, revised(j, undo, "undo", before="P", after="L0"))
    (row,) = [r for r in await revision_rows(chat.id) if r.revision_id == undo]
    assert row.state == "unclear" and row.why
    assert (await session_row(chat.session)).last_error is not None
    assert await texts(chat.id) == ["first message", "first answer"]


async def test_undo_of_an_already_undone_revision_is_unclear(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid, u1, u2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0", after="P"))
    await feed(j, chat, revised(j, u1, "undo", before="P", after="L0", undo_of=str(rid)))
    await feed(j, chat, revised(j, u2, "undo", before="P", after="L0", undo_of=str(rid)))
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[u2].state == "unclear" and rows[u2].why
    assert (await session_row(chat.session)).last_error is not None


async def test_unknown_anchor_is_unclear_and_incomplete(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", message="nope"))
    (row,) = await revision_rows(chat.id)
    assert row.state == "unclear" and row.why
    assert (await session_row(chat.session)).last_error is not None


# ── Late lines ───────────────────────────────────────────────────────────


async def test_late_lines_of_the_abandoned_path_stay_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "first message", answer="first answer"),
               *turn(j, "t2", "m2", "second message", answer="second answer",
                     middle=lambda: (tool_entry(j, "t2", "tool:t2:c1", "running", None),)))
    assert "tool:t2:c1" in await keys(chat.id)
    j.write(
        tool_entry(j, "t2", "tool:t2:c1", "done", "before the revision"),
        revised(j, uuid.uuid4(), "edit"),
        tool_entry(j, "t2", "tool:t2:c1", "done", "after the revision"),
        entry_line(j, "t2", "e:t2:1", "assistant", "second answer changed later"),
    )
    await to_end(source(j, chat.id))
    assert await texts(chat.id) == ["first message", "first answer"]
    hidden = {r.source_key: r for r in await aside_rows(chat.id)}
    assert hidden["tool:t2:c1"].payload.get("result") == "after the revision"
    assert hidden["e:t2:1"].payload.get("text") == "second answer changed later"
    async with _db() as s:
        assert (await s.exec(select(ChatEvent).where(
            ChatEvent.chat_id == chat.id, ChatEvent.source_key.in_(["tool:t2:c1", "e:t2:1"])))).all() == []


async def test_new_row_of_abandoned_turn_stays_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit"), entry_line(j, "t2", "e:t2:2", "assistant", "LATE"))
    assert "LATE" not in await texts(chat.id)
    hidden = {r.source_key for r in await aside_rows(chat.id)}
    assert "e:t2:2" in hidden


async def test_new_row_of_abandoned_turn_returns_on_undo(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0", after="P"),
               entry_line(j, "t2", "e:t2:2", "assistant", "LATE"))
    await feed(j, chat, *turn(j, "t3", "m3", "three"))
    await feed(j, chat, revised(j, undo, "undo", before="L1", after="L0", undo_of=str(rid)))
    assert await texts(chat.id) == ["one", "answer", "two", "answer", "LATE"]


async def test_new_message_in_same_piece_as_revision(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    await feed(j, chat,
               j.line("message", id="m3", status="accepted", attempt=1, origin="operator", text="three"),
               revised(j, uuid.uuid4(), "edit"),
               *turn(j, "t3", "m3", "three", accepted=False))
    assert await texts(chat.id) == ["one", "answer", "three", "answer"]


async def test_a_helper_line_belongs_to_its_aside_step(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "first message", answer="first answer"),
               *turn(j, "t2", "m2", "second message", answer="second answer",
                     middle=lambda: (tool_entry(j, "t2", "tool:t2:c1", "running", None,
                                                helpers=[{"id": "H", "status": "running"}]),)))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit"))
    await feed(j, chat, j.line("helper", id="H", step="tool:t2:c1", status="done", duration_ms=12, turn="t2"))
    hidden = {r.source_key: r for r in await aside_rows(chat.id)}
    assert hidden["tool:t2:c1"].payload["helpers"][0]["status"] == "done"
    assert await texts(chat.id) == ["first message", "first answer"]


# ── Clean-up, clear, read paths ──────────────────────────────────────────


async def test_the_clean_up_leaves_revisions_and_removes_moves(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="tip", after="parent"))
    session_id = chat.session
    old = utcnow() - timedelta(days=31)
    async with _db() as s:
        move = ChatMove(chat_id=chat.id, direction="back", at=old, counts={}, copies={})
        s.add(move)
        await s.flush()
        s.add(ChatSetAside(
            move_id=move.id, id=uuid.uuid4(), chat_id=chat.id, session_id=session_id,
            seq=99, rev=99, source_key="gone:1", ts=old, kind="message", role="user",
            payload={"kind": "message", "role": "user", "text": "gone"}, created_at=old,
        ))
        rev_move = await s.get(ChatMove, rid)
        rev_move.at = old
        await s.commit()
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() - chat_record.SET_ASIDE_KEPT)
    async with _db() as s:
        assert await s.get(ChatRevision, rid) is not None
        assert await s.get(ChatMove, rid) is not None
        assert (await s.get(ChatMove, move.id)) is None
        found = {r.source_key for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id))).all()}
        assert {"turn:t2", "msg:m2", "e:t2:1"} <= found and "gone:1" not in found


async def test_the_clean_up_keeps_a_revision_move_even_without_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0", after="P"))
    await feed(j, chat, revised(j, uuid.uuid4(), "undo", before="P", after="L0", undo_of=str(rid)))
    assert not [r for r in await aside_rows(chat.id) if r.move_id == rid]
    old = utcnow() - timedelta(days=31)
    async with _db() as s:
        rev = await s.get(ChatMove, rid)
        rev.at = old
        s.add(ChatMove(chat_id=chat.id, direction="back", at=old + timedelta(seconds=1), counts={}, copies={}))
        await s.commit()
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() - chat_record.SET_ASIDE_KEPT)
        assert await s.get(ChatMove, rid) is not None


async def test_clean_up_and_late_line_still_work_without_revision_rows(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0"))
    async with _db() as s:
        await s.execute(__import__("sqlalchemy").delete(ChatRevision))
        await s.commit()
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() + timedelta(days=1))
    assert {r.source_key for r in await aside_rows(chat.id)} == {"turn:t2", "msg:m2", "e:t2:1"}
    await feed(j, chat, entry_line(j, "t2", "e:t2:1", "assistant", "LATE"))
    assert "LATE" not in await texts(chat.id)


async def test_undo_still_works_without_revision_rows(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0"))
    async with _db() as s:
        await s.execute(__import__("sqlalchemy").delete(ChatRevision))
        await s.commit()
    await feed(j, chat, revised(j, undo, "undo", before="L1", after="L0", undo_of=str(rid)))
    assert "second message" in await texts(chat.id)
    assert (await session_row(chat.session)).last_error is None


async def test_search_title_state_todo_and_read_aloud_do_not_see_aside(tmp_path):
    j, chat = await start(tmp_path)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.title = ""
        await s.commit()
    await feed(
        j, chat,
        *turn(j, "t1", "m1", "hello", answer="visible answer"),
        *turn(j, "t2", "m2", "Hidden title words", answer="hidden answer words",
              middle=lambda: (j.line("entry", turn="t2", key="e:t2:2", kind="plan", data={
                  "items": [{"content": "hidden todo", "status": "pending", "priority": "low"}]}),)),
        j.line("stopped", turn="t2", confirmed=True, background=None),
    )
    await feed(j, chat, revised(j, uuid.uuid4(), "edit"))
    assert await texts(chat.id) == ["hello", "visible answer"]
    async with _db() as s:
        assert await chat_record_search.search(s, ADMIN, "Hidden") == []
        row = await s.get(Chat, chat.id)
        doc = await read.state_of(s, row)
        assert doc["title"] == "hello"
        assert doc["lastStop"] is None
        history = await chat_record.chat_history(s, chat.id, limit=100)
        said = json.dumps([e["event"] for e in history["events"]], ensure_ascii=False)
        assert "Hidden" not in said and "hidden" not in said
    visible = await entries(chat.id)
    assert all(e["key"] not in {"msg:m2", "e:t2:1", "e:t2:2", "turn:t2"} for e in visible)


async def test_nothing_changes_for_a_chat_without_revised(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one", answer="answer"))
    async with _db() as s:
        rows = (await s.exec(select(ChatEvent).order_by(ChatEvent.seq))).all()

        def iso(ts):
            if ts is None:
                return None
            return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()

        dump = json.dumps([
            (r.seq, r.rev, r.source_key, r.kind, r.role,
             iso(r.ts), r.payload, r.search_text,
             r.payload_bytes, r.payload_hash, r.turn_id, r.native_ref)
            for r in rows], sort_keys=True, ensure_ascii=False)
        assert hashlib.sha256(dump.encode()).hexdigest() == (
            "c68d5fab6ef3ce6a58743812494e715a8afa84bd28684586a86e4e4acd9cdec4")
        sess = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        sdump = json.dumps(sess.journal_state, sort_keys=True, ensure_ascii=False)
        assert hashlib.sha256(sdump.encode()).hexdigest() == (
            "15ee0bdd2852066f3f0386c31cdd1276a93ea497b95e38cf84695a7bc97eeb8c")
        assert (await s.exec(select(ChatRevision).where(ChatRevision.chat_id == chat.id))).all() == []
        assert (await s.exec(select(ChatMove).where(ChatMove.chat_id == chat.id))).all() == []
        assert (await s.exec(select(ChatSetAside).where(ChatSetAside.chat_id == chat.id))).all() == []


async def test_chat_deleted_takes_revisions_with_it(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="tip", after="parent"))
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await s.flush()
        await chat_record.purge_chat(s, row)
        await s.commit()
    assert await revision_rows(chat.id) == [] and await aside_rows(chat.id) == []
    async with _db() as s:
        assert (await s.exec(select(ChatMove).where(ChatMove.chat_id == chat.id))).all() == []


async def test_chat_cleared_removes_revision_aside_and_text(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="tip", after="parent", text="SECRET"))
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.clear_chat(s, row)
        await s.commit()
    async with _db() as s:
        await chat_record.purge_cleared(s, now=utcnow() + timedelta(days=60))
    assert await keys(chat.id) == []
    assert await aside_rows(chat.id) == []
    assert [r.text for r in await revision_rows(chat.id)] == [None]
    assert [r.attachments for r in await revision_rows(chat.id)] == [[]]


# ── State folding and messages ───────────────────────────────────────────


async def test_duplicate_revised_line_keeps_a_new_open_question(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit"),
               j.line("turn_started", turn="t3", trigger="message", message="m3"),
               j.line("request_opened", key="req:r1", turn="t3", request="question", data={"message": "q"}))
    await feed(j, chat, revised(j, rid, "edit"))
    assert list((await session_row(chat.session)).journal_state["requests"]) == ["req:r1"]


async def test_undo_keeps_the_last_stop(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"),
               j.line("stopped", turn="t2", confirmed=True))
    before = (await session_row(chat.session)).journal_state["lastStop"]
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, "remove", before="L0", after="P"))
    await feed(j, chat, revised(j, undo, "undo", before="P", after="L0", undo_of=str(rid)))
    assert (await session_row(chat.session)).journal_state["lastStop"] == before


async def test_revision_state_leaves_unrelated_facts_alone(tmp_path):
    line = {
        "n": 1, "at": "2026-12-22T12:00:00.000Z", "type": "revised", "revision_id": str(uuid.uuid4()),
        "kind": "edit", "anchor": {"message": "m1", "native_ref": "r"}, "leaf_before": "L", "leaf_after": "P",
    }
    from app.services.chat_core import state

    facts = {**state.empty(), "todo": "kept", "plan": "kept"}
    out = state.fold(facts, [{**line, "_applied": True}])
    assert (out["todo"], out["plan"]) == ("kept", "kept")


async def test_second_attempt_is_not_waiting_after_revision(tmp_path):
    j, chat = await start(tmp_path)
    async with _db() as s:
        now = utcnow()
        s.add(ChatSentMessage(chat_id=chat.id, message_id="m2", text="two", attachments=[], attempt=2,
                              state="starting", origin="operator", accepted_at=now, asked_at=now))
        await s.commit()
    await feed(j, chat, *turn(j, "t1", "m1", "one"),
               *turn(j, "t2", "m2", "two"),
               *turn(j, "t3", "m2", "two", attempt=2))

    async def waits():
        async with _db() as s:
            return (await s.exec(select(ChatSentMessage.message_id).where(
                ChatSentMessage.chat_id == chat.id, chat_messages._no_entry_yet(s)))).all()

    assert await waits() == []
    await feed(j, chat, revised(j, uuid.uuid4(), "edit"))
    assert await waits() == []


# ── Foreign chats and moved sessions ─────────────────────────────────────


async def test_foreign_open_revision_is_not_overwritten(tmp_path):
    j1, c1 = await start(tmp_path)
    j2, c2 = await start(tmp_path / "b")
    rid = uuid.uuid4()
    async with _db() as s:
        s.add(ChatRevision(revision_id=rid, chat_id=c1.id, kind="edit", anchor_key="msg:own", text="mine"))
        await s.commit()
    await feed(j2, c2, *base(j2))
    await feed(j2, c2, revised(j2, rid, "remove", text="foreign"))
    (row,) = await revision_rows(c1.id)
    assert (row.kind, row.state, row.anchor_key, row.text) == ("edit", "open", "msg:own", "mine")
    assert (await session_row(c2.session)).last_error is not None


async def test_foreign_undo_does_not_touch_the_other_chat(tmp_path):
    j1, c1 = await start(tmp_path)
    j2, c2 = await start(tmp_path / "b")
    rid = uuid.uuid4()
    await feed(j1, c1, *base(j1))
    await feed(j1, c1, revised(j1, rid, "edit", before="L0"))
    await feed(j2, c2, *base(j2))
    await feed(j2, c2, revised(j2, uuid.uuid4(), "undo", after="L0", undo_of=str(rid)))
    assert await texts(c1.id) == ["first message", "first answer"]
    assert len(await texts(c2.id)) == 4
    rows = await revision_rows(c2.id)
    assert len(rows) == 1 and rows[0].state == "unclear" and rows[0].why


async def test_foreign_applied_revision_does_not_touch_the_other_chat(tmp_path):
    j1, c1 = await start(tmp_path)
    j2, c2 = await start(tmp_path / "b")
    rid = uuid.uuid4()
    await feed(j1, c1, *base(j1))
    await feed(j1, c1, revised(j1, rid, "edit", before="L0"))
    await feed(j2, c2, *base(j2))
    await feed(j2, c2, revised(j2, rid, "edit"))
    assert len(await texts(c2.id)) == 4
    assert (await session_row(c2.session)).last_error is not None
    (row,) = await revision_rows(c1.id)
    assert row.revision_id == rid and row.chat_id == c1.id


async def test_moved_session_carries_its_revision_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="L0", after="P"))
    async with _db() as s:
        target = Chat(title="target", core_since=utcnow())
        s.add(target)
        await s.flush()
        target_id = target.id
        row = await s.get(ChatSession, chat.session)
        await chat_record._move_session(s, row, target)
        await s.commit()
    j.write(entry_line(j, "t2", "e:t2:1", "assistant", "LATE"))
    await to_end(source(j, target_id))
    assert "LATE" not in await texts(target_id)


# ── Order and handover details ───────────────────────────────────────────


async def test_same_time_cut_orders_by_seq(tmp_path):
    j, chat = await start(tmp_path)
    stamp = j.ts(20)
    j.write(
        entry_line(j, "t1", "msg:m1", "user", "one", message="m1", ts=stamp),
        entry_line(j, "t1", "msg:m2", "user", "two", message="m2", ts=stamp),
    )
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", message="m2", ref="ref-m2"))
    assert await texts(chat.id) == ["one"]


async def test_handover_moves_list_omits_revision_moves(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0"))
    told = await handover.moves(chat.id)
    assert all(m["direction"] != MOVE for m in told)
    assert rid not in {uuid.UUID(m["move"]) for m in told}


async def test_since_last_way_back_ignores_revision_moves(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0"))
    async with _db() as s:
        rev = await s.get(ChatMove, rid)
        rev.copies = {"fake": {"bytes": 1, "keys": "x"}}
        await s.commit()
        since, then = await handover._since_the_last_way_back(s, chat.id)
    assert since is None and then == {}


async def test_take_back_planned_ignores_revision_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0"))
    now = utcnow()
    async with _db() as s:
        s.add(ChatSetAside(
            move_id=rid, id=uuid.uuid4(), chat_id=chat.id, session_id=chat.session,
            seq=50, rev=50, source_key="switch:1", ts=now, kind="switch", role=None,
            payload={"kind": "switch"}, payload_hash="x" * 64, created_at=now,
        ))
        await s.commit()
        copy = handover._Copy(row_id=chat.session, native=j.native, there=True, rows=[])
        plan = await handover._planned(s, chat.id, copy, None, None)
    assert plan.again == {}


async def test_revision_undo_of_missing_target_is_unclear(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    undo = uuid.uuid4()
    await feed(j, chat, revised(j, undo, "undo", before="P", after="L0", undo_of=str(uuid.uuid4())))
    (row,) = [r for r in await revision_rows(chat.id) if r.revision_id == undo]
    assert row.state == "unclear" and row.why
    assert (await session_row(chat.session)).last_error is not None


# ── Chains, replays and a moved chat ─────────────────────────────────────


async def chain(tmp_path, leaf, anchors=True):
    """leaf=True: leaf_after is the left leaf; False: it is the marker's own id."""
    j, c = await start(tmp_path)
    await feed(j, c, *turn(j, "t1", "m1", "one", answer="a1"), *turn(j, "t2", "m2", "A", answer="aA"))
    ids = [uuid.uuid4() for _ in range(6)]
    targets = {2: ids[1], 3: ids[0], 5: ids[4]}
    la = lambda x, i: x if leaf else f"marker{i}"

    def rv(i, kind, m, b, a):
        more = {"undo_of": str(targets[i])} if kind == "undo" else {}
        line = revised(j, ids[i], kind, message=m, ref=f"ref-{m}", before=b, after=la(a, i), **more)
        if kind == "undo" and not anchors:
            line["anchor"] = {"message": None, "native_ref": None}
        return line

    await feed(j, c, rv(0, "edit", "m2", "LA", "P"))
    await feed(j, c, *turn(j, "t3", "m3", "B", answer="aB"))
    await feed(j, c, rv(1, "edit", "m3", "LB", "P"))
    await feed(j, c, *turn(j, "t4", "m4", "C", answer="aC"))
    assert await texts(c.id) == ["one", "a1", "C", "aC"]
    await feed(j, c, rv(2, "undo", "m3", "LC", "LB"))
    assert await texts(c.id) == ["one", "a1", "B", "aB"]
    await feed(j, c, rv(3, "undo", "m2", "LB", "LA"))
    assert await texts(c.id) == ["one", "a1", "A", "aA"]
    await feed(j, c, rv(4, "edit", "m2", "LA", "P"))
    await feed(j, c, *turn(j, "t5", "m5", "D", answer="aD"))
    assert await texts(c.id) == ["one", "a1", "D", "aD"]
    await feed(j, c, rv(5, "undo", "m2", "LD", "LA"))
    assert await texts(c.id) == ["one", "a1", "A", "aA"]
    return j, c


async def test_chain_is_kept_when_read_again_from_the_start(tmp_path):
    j, c = await chain(tmp_path, True)
    before = [(e["key"], e["event"]) for e in await entries(c.id)]
    state_before = (await session_row(c.session)).journal_state
    async with _db() as s:
        await s.execute(update(ChatSession.__table__).values(
            journal_offset=0, journal_n=0, journal_tail=None, journal_state=None))
        await s.commit()
    await to_end(source(j, c.id))
    assert [(e["key"], e["event"]) for e in await entries(c.id)] == before
    assert (await session_row(c.session)).journal_state == state_before


async def test_chain_with_mark_ids_as_leaves(tmp_path):
    await chain(tmp_path, False)


async def test_chain_without_anchor_on_undo(tmp_path):
    await chain(tmp_path, False, False)


async def test_whole_journal_and_one_line_at_a_time_agree(tmp_path):
    j, c = await start(tmp_path)
    lines = [
        *turn(j, "t1", "m1", "one"),
        *turn(j, "t2", "m2", "two"),
        revised(j, uuid.uuid4(), "edit", before="L0", after="P"),
        *turn(j, "t3", "m3", "three"),
        j.line("request_opened", key="req:r1", turn="t3", request="question", data={"message": "q"}),
    ]
    await feed(j, c, *lines)
    state_one = (await session_row(c.session)).journal_state
    keys_one = await keys(c.id)
    j2 = Journal(tmp_path / "b").open()
    c2 = await core_chat(j2.native)
    lines2 = [{**line, "revision_id": str(uuid.uuid4())} if line["type"] == "revised" else line for line in lines]
    for line in lines2:
        await feed(j2, c2, line)
    state_two = (await session_row(c2.session)).journal_state
    assert {k: v for k, v in state_two.items() if k != "opened"} == {
        k: v for k, v in state_one.items() if k != "opened"} and await keys(c2.id) == keys_one


@pytest.mark.postgres
async def test_a_moved_chat_keeps_its_revisions(place):  # noqa: F811
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    async with _db() as s:
        ev = (await s.exec(select(ChatEvent).where(
            ChatEvent.chat_id == chat.id, ChatEvent.kind == "message", ChatEvent.role == "user"
        ).order_by(ChatEvent.ts.desc()))).first()
    assert ev is not None and ev.source_key.startswith("msg:")
    path = chat.paths["journal"]
    last = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()][-1]
    rid = uuid.uuid4()
    line = {
        "n": last["n"] + 1, "at": "2026-12-22T23:00:00.000Z", "type": "revised",
        "revision_id": str(rid), "kind": "edit",
        "anchor": {"message": ev.source_key[4:], "native_ref": "nref"},
        "leaf_before": "leaf-old", "leaf_after": "leaf-parent",
    }
    with open(path, "ab") as fh:
        fh.write((json.dumps(line) + "\n").encode())
    await place.read_all()
    async with _db() as s:
        assert await s.get(ChatRevision, rid) is not None
        aside = {r.source_key for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id, ChatSetAside.move_id == rid))).all()}
    assert aside and ev.source_key in aside
    await handover.take_back(chat.id)
    async with _db() as s:
        assert await s.get(ChatRevision, rid) is not None
        assert {r.source_key for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id, ChatSetAside.move_id == rid))).all()} == aside
    await handover.hand_over(chat.id)
    async with _db() as s:
        assert await s.get(ChatRevision, rid) is not None
        assert {r.source_key for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id, ChatSetAside.move_id == rid))).all()} == aside


async def _rev_line(path, **kw):
    last = [json.loads(x) for x in path.read_text().splitlines() if x.strip()][-1]
    line = {"n": last["n"] + 1, "at": "2026-12-22T23:00:00.000Z", "type": "revised", **kw}
    with open(path, "ab") as fh:
        fh.write((json.dumps(line) + "\n").encode())


@pytest.mark.postgres
async def test_moved_back_and_again_shows_hidden_path_once(place):  # noqa: F811
    chat = await moved_case(place, "tools")
    await handover.hand_over(chat.id)
    path = chat.paths["journal"]
    last = [json.loads(x) for x in path.read_text().splitlines() if x.strip()][-1]
    line = {
        "n": last["n"] + 1, "at": "2026-12-22T23:00:00.000Z", "type": "revised",
        "revision_id": str(uuid.uuid4()), "kind": "edit",
        "anchor": {"message": "m-1", "native_ref": "x"}, "leaf_before": "L0", "leaf_after": "P",
    }
    with open(path, "ab") as fh:
        fh.write((json.dumps(line) + "\n").encode())
    await place.read_all()
    before = await keys(chat.id)
    await handover.take_back(chat.id)
    await place.read_all()
    await handover.hand_over(chat.id)
    await place.read_all()
    assert await keys(chat.id) == before


@pytest.mark.postgres
async def test_moved_twice_then_undo_restores_all(place):  # noqa: F811
    chat = await moved_case(place, "tools")
    await handover.hand_over(chat.id)
    path = chat.paths["journal"]
    whole = await keys(chat.id)
    rid = str(uuid.uuid4())
    await _rev_line(path, revision_id=rid, kind="edit",
                    anchor={"message": "m-1", "native_ref": "x"}, leaf_before="L0", leaf_after="P")
    await place.read_all()
    await handover.take_back(chat.id)
    await place.read_all()
    await handover.hand_over(chat.id)
    await place.read_all()
    await _rev_line(path, revision_id=str(uuid.uuid4()), kind="undo",
                    anchor={"message": "m-1", "native_ref": "x"},
                    leaf_before="P", leaf_after="L0", undo_of=rid)
    await place.read_all()
    assert await keys(chat.id) == whole


@pytest.mark.postgres
async def test_compare_alone_ignores_revision_aside(place):  # noqa: F811
    from datetime import datetime
    from types import SimpleNamespace as N

    from app.services import chat_compare as cmp

    chat = await moved_case(place, "tools")
    await handover.hand_over(chat.id)
    path = chat.paths["journal"]

    async def look():
        async with _db() as s:
            row = await s.get(Chat, chat.id)
        out = cmp.ChatReport.__new__(cmp.ChatReport)
        out.__dict__.update(differences=[], marked=False, verdict=None, why=None, alone=False)
        await cmp._alone(row, N(native=chat.native, journal=path, changed=datetime(2026, 1, 1, tzinfo=timezone.utc)), out)
        return out.verdict, [str(d) for d in out.differences]

    before = await look()
    await _rev_line(path, revision_id=str(uuid.uuid4()), kind="edit",
                    anchor={"message": "m-1", "native_ref": "x"}, leaf_before="L0", leaf_after="P")
    await place.read_all()
    assert await look() == before


# ── Round 3: unresolved cuts, settled lines, moves, stops, recordings ────


async def test_undo_without_anchor_position_is_unclear(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", before="L0", after="P", text="SECRET"))
    point = parse_ts(j.ts(j.clock + 10))
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.cleared_at = point
        await s.commit()
    async with _db() as s:
        await chat_record.purge_cleared(s, now=point + timedelta(days=60))
    j.clock += 20
    await feed(j, chat, *turn(j, "t3", "m3", "new", answer="new answer"))
    await feed(j, chat, revised(j, undo, "undo", before="P", after="L0", undo_of=str(rid)))
    assert await texts(chat.id) == ["new", "new answer"]
    row = next(r for r in await revision_rows(chat.id) if r.revision_id == undo)
    assert row.state == "unclear" and row.why == "anchor_gone"
    assert (await session_row(chat.session)).last_error is not None


async def test_unclear_revision_clears_when_a_later_line_settles_it(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", message="nope"))
    session = await session_row(chat.session)
    assert session.last_error == "revision_unclear"
    await feed(j, chat, revised(j, rid, "edit"))
    session = await session_row(chat.session)
    assert session.last_error is None and session.last_error_at is None
    assert await texts(chat.id) == ["first message", "first answer"]
    row = next(r for r in await revision_rows(chat.id) if r.revision_id == rid)
    assert row.state == "applied" and row.why is None


async def test_moving_a_session_splits_a_mixed_revision_group(tmp_path):
    j, chat = await start(tmp_path)
    jb = Journal(tmp_path / "b").open()
    jb.clock = 100
    async with _db() as s:
        b_row = ChatSession(chat_id=chat.id, native_session_id=jb.native, writer="core")
        s.add(b_row)
        await s.flush()
        b_session = b_row.id
        await s.commit()
    await feed(j, chat, *turn(j, "t1", "m1", "one", answer="answer"))
    await feed(jb, chat, *turn(jb, "t2", "m2", "two", answer="other"))
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", message="m1", ref="ref-m1", before="L0", after="P"))
    async with _db() as s:
        target = Chat(title="target", core_since=utcnow())
        s.add(target)
        await s.flush()
        target_id = target.id
        row = await s.get(ChatSession, chat.session)
        await chat_record._move_session(s, row, target)
        await s.commit()
    async with _db() as s:
        moved = {r.source_key: r for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.move_id == rid))).all()}
        rest = (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id, ChatSetAside.move_id != rid))).all()
    assert all(r.chat_id == target_id and r.session_id == chat.session for r in moved.values())
    assert any(r.source_key == "msg:m2" for r in rest)
    assert all(r.session_id == b_session for r in rest)
    undo = uuid.uuid4()
    j.write(revised(j, undo, "undo", message="m1", ref="ref-m1", before="P", after="L0", undo_of=str(rid)))
    await to_end(source(j, target_id))
    assert await texts(target_id) == ["one", "answer"]
    assert await texts(chat.id) == []


async def test_moving_a_session_carries_revisions_without_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, u1 = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="L0", after="P"))
    await feed(j, chat, revised(j, u1, "undo", before="P", after="L0", undo_of=str(r1)))
    async with _db() as s:
        target = Chat(title="target", core_since=utcnow())
        s.add(target)
        await s.flush()
        target_id = target.id
        row = await s.get(ChatSession, chat.session)
        await chat_record._move_session(s, row, target)
        await s.commit()
    async with _db() as s:
        rows = {r.revision_id: r for r in (await s.exec(select(ChatRevision).where(
            ChatRevision.revision_id.in_([r1, u1])))).all()}
    assert set(rows) == {r1, u1}
    assert all(r.chat_id == target_id and r.session_id == chat.session for r in rows.values())
    u2 = uuid.uuid4()
    j.write(revised(j, u2, "undo", before="P", after="L0", undo_of=str(u1)))
    await to_end(source(j, target_id))
    row = next(r for r in await revision_rows(target_id) if r.revision_id == u2)
    assert row.state == "applied"
    assert await texts(target_id) == ["first message", "first answer"]


async def test_repeated_revised_line_after_undo_keeps_the_restored_stop(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"),
               j.line("stopped", turn="t2", confirmed=True))
    r1, u1 = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="L0", after="P"))
    await feed(j, chat, revised(j, u1, "undo", before="P", after="L0", undo_of=str(r1)))
    stop = (await session_row(chat.session)).journal_state["lastStop"]
    assert stop is not None
    await feed(j, chat, revised(j, r1, "edit", before="L0", after="P"))
    assert (await session_row(chat.session)).journal_state["lastStop"] == stop


async def test_last_stops_keep_only_the_newest_twenty(tmp_path):
    from app.services.chat_core import state

    facts = state.empty()
    revision_ids = []
    for i in range(1000):
        at = f"2026-12-22T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}"
        facts = state.fold(facts, [{
            "n": i * 2 + 1, "at": at + ".000Z", "type": "stopped", "turn": "t", "confirmed": True,
        }])
        rid = str(uuid.uuid4())
        revision_ids.append(rid)
        facts = state.fold(facts, [{
            "n": i * 2 + 2, "at": at + ".500Z", "type": "revised",
            "revision_id": rid, "kind": "edit", "anchor": {"message": "m", "native_ref": "r"},
            "leaf_before": "L", "leaf_after": "P", "_applied": True,
        }])
    kept = facts["lastStops"]
    assert len(kept) == 20
    assert all(rid not in kept for rid in revision_ids[:980])
    assert all(rid in kept for rid in revision_ids[980:])


@pytest.mark.postgres
@pytest.mark.parametrize("case", [
    "compact", "four",
    pytest.param(
        "image",
        marks=
        pytest.mark.skip(reason="recorded image media file is not in the fixture"),
    ),
    "plan", "queue", "slash", "stop", "story", "tools", "wake", "restart-1", "kill-1",
])
async def test_recorded_real_session_revision_and_undo(place, case):  # noqa: F811
    chat = await moved_case(place, case)
    await handover.hand_over(chat.id)
    path = chat.paths["journal"]
    whole = await keys(chat.id)
    messages = [k for k in whole if k.startswith("msg:")]
    lines = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    last = messages[-1]
    starts = [i for i, x in enumerate(lines)
              if x["type"] == "turn_started" and "msg:" + str(x.get("message")) == last]
    at = min(starts) if starts else next(i for i, x in enumerate(lines) if x.get("key") == last)
    kinds = ("turn_started", "entry", "request_opened", "compaction")
    gone = {x.get("key") or ("turn:" + x["turn"]) for x in lines[at:] if x["type"] in kinds}
    first = {x.get("key") or ("turn:" + str(x.get("turn"))) for x in lines[:at] if x["type"] in kinds}
    rid = str(uuid.uuid4())
    await _rev_line(path, revision_id=rid, kind="edit",
                    anchor={"message": last[4:], "native_ref": "x"}, leaf_before="L0", leaf_after="P")
    await place.read_all()
    got = await keys(chat.id)
    left = [k for k in got if k in gone - first]
    lost = [k for k in whole if k in first - gone and k not in got]
    assert (left, lost) == ([], [])
    await _rev_line(path, revision_id=str(uuid.uuid4()), kind="undo",
                    anchor={"message": last[4:], "native_ref": "x"},
                    leaf_before="P", leaf_after="L0", undo_of=rid)
    await place.read_all()
    assert await keys(chat.id) == whole


async def test_clock_set_back_still_clears_the_stop(tmp_path):
    from app.services.chat_core import state

    facts = state.fold(state.empty(), [
        {"n": 1, "type": "stopped", "turn": "t", "confirmed": True, "at": "2026-12-22T12:00:10.000Z"},
        {"n": 2, "type": "revised", "revision_id": str(uuid.uuid4()), "kind": "remove",
         "at": "2026-12-22T12:00:09.000Z"},
    ])
    assert facts["lastStop"] is None


async def test_move_session_mixed_group_anchored_in_another_session(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    j2 = Journal(tmp_path / "b")
    j2.clock = 100
    j2.open()
    async with _db() as s:
        row2 = ChatSession(chat_id=chat.id, native_session_id=j2.native, writer="core")
        s.add(row2)
        await s.flush()
        sid = row2.id
        await s.commit()
    j2.write(*turn(j2, "t3", "m3", "three"))
    await to_end(source(j2, chat.id))
    rid = uuid.uuid4()
    j2.write(revised(j2, rid, "edit", message="m2", before="L0", after="P"))
    await to_end(source(j2, chat.id))
    async with _db() as s:
        target = Chat(title="target", core_since=utcnow())
        s.add(target)
        await s.flush()
        target_id = target.id
        await chat_record._move_session(s, await s.get(ChatSession, sid), target)
        await s.commit()
    j2.write(revised(j2, uuid.uuid4(), "undo", message="m2", before="P", after="L0", undo_of=str(rid)))
    await to_end(source(j2, target_id))
    assert "two" not in await texts(target_id)


@pytest.mark.postgres
async def test_revision_and_next_turn_on_a_large_chat(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"))
    async with _db() as s:
        await s.execute(sqltext("""
            insert into chat_events(id,chat_id,session_id,seq,rev,source_key,ts,kind,role,payload,payload_bytes,payload_hash,created_at,turn_id)
            select gen_random_uuid(), :c, :s, 1000 + g, 1000 + g, 'e:x' || g,
                   '2026-12-22T00:00:00Z'::timestamptz + g * interval '1 ms',
                   case when g % 10 = 0 then 'turn' else 'message' end, 'assistant',
                   jsonb_build_object('kind','message','role','assistant','text',repeat(md5(g::text),60),'message','q' || g),
                   2000, md5(g::text), now(), 'x' || g
            from generate_series(1, 100000) g
        """), {"c": chat.id, "s": chat.session})
        await s.commit()
        await s.execute(sqltext("analyze chat_events"))
        await s.commit()
    await feed(j, chat, *turn(j, "t2", "m2", "two"))
    j.write(revised(j, uuid.uuid4(), "edit"))
    started = time.time()
    await to_end(source(j, chat.id))
    assert time.time() - started < 10
    started = time.time()
    await feed(j, chat, *turn(j, "t3", "m3", "three"))
    assert time.time() - started < 10
    assert "turn:t2" not in await keys(chat.id)


async def test_a_gap_mark_survives_an_unclear_revision_and_its_settling(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"), *turn(j, "t2", "m2", "two"))
    j.n += 3
    await feed(j, chat, *turn(j, "t3", "m3", "three"))
    assert (await session_row(chat.session)).last_error == "journal_incomplete"
    rid = uuid.uuid4()
    await feed(j, chat, revised(j, rid, "edit", message="nope"))
    await feed(j, chat, revised(j, rid, "edit", message="m3"))
    assert (await session_row(chat.session)).last_error == "journal_incomplete"


async def test_another_session_error_is_not_overwritten(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t1", "m1", "one"))
    async with _db() as s:
        await s.execute(update(ChatSession.__table__).where(ChatSession.id == chat.session)
                        .values(last_error="late_rows_aside"))
        await s.commit()
    await feed(j, chat, *turn(j, "t2", "m2", "two"))
    assert (await session_row(chat.session)).last_error == "late_rows_aside"


async def test_rejected_foreign_line_stays_marked_after_the_next_piece(tmp_path):
    j1, c1 = await start(tmp_path)
    j, chat = await start(tmp_path / "b")
    rid = uuid.uuid4()
    await feed(j1, c1, *turn(j1, "t1", "m1", "one"), revised(j1, rid, "edit", message="m1"))
    await feed(j, chat, *turn(j, "t1", "m1", "one"), revised(j, rid, "edit", message="m1"))
    assert (await session_row(chat.session)).last_error
    await feed(j, chat, *turn(j, "t2", "m2", "two"))
    assert (await session_row(chat.session)).last_error


async def test_repeated_revised_line_keeps_a_later_stop(tmp_path):
    j, chat = await start(tmp_path)
    rid = uuid.uuid4()
    await feed(j, chat, *turn(j, "t1", "m1", "one"), revised(j, rid, "edit", message="m1"),
               *turn(j, "t2", "m2", "two"), j.line("stopped", turn="t2", confirmed=True))
    stop = (await session_row(chat.session)).journal_state["lastStop"]
    assert stop
    await feed(j, chat, revised(j, rid, "edit", message="m1"))
    assert (await session_row(chat.session)).journal_state["lastStop"] == stop


async def test_repeated_undo_keeps_a_later_stop(tmp_path):
    j, chat = await start(tmp_path)
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, *turn(j, "t1", "m1", "one"), j.line("stopped", turn="t1", confirmed=True),
               revised(j, rid, "remove", message="m1", before="L0", after="P"),
               revised(j, undo, "undo", message="m1", before="P", after="L0", undo_of=str(rid)),
               *turn(j, "t2", "m2", "two"), j.line("stopped", turn="t2", confirmed=True))
    stop = (await session_row(chat.session)).journal_state["lastStop"]
    assert stop["turn"] == "t2"
    await feed(j, chat, revised(j, undo, "undo", message="m1", before="P", after="L0", undo_of=str(rid)))
    assert (await session_row(chat.session)).journal_state["lastStop"] == stop


async def test_newest_twenty_stops_through_the_database(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *turn(j, "t0", "m0", "zero"))
    ids = []
    for i in range(1, 31):
        rid = uuid.uuid4()
        ids.append(str(rid))
        await feed(j, chat, *turn(j, f"t{i}", f"m{i}", "x"),
                   j.line("stopped", turn=f"t{i}", confirmed=True),
                   revised(j, rid, "edit", message=f"m{i}"))
    have = (await session_row(chat.session)).journal_state["lastStops"]
    assert set(have) == set(ids[-20:])


async def test_read_again_from_the_start_keeps_stops_with_undone(tmp_path):
    j, chat = await start(tmp_path)
    rid, undo = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, *turn(j, "t1", "m1", "one"), j.line("stopped", turn="t1", confirmed=True),
               revised(j, rid, "remove", message="m1", before="L0", after="P"),
               revised(j, undo, "undo", message="m1", before="P", after="L0", undo_of=str(rid)))
    state_before = (await session_row(chat.session)).journal_state
    async with _db() as s:
        await s.execute(update(ChatSession.__table__).where(ChatSession.id == chat.session).values(
            journal_offset=0, journal_n=0, journal_tail=None, journal_state=None))
        await s.commit()
    await to_end(source(j, chat.id))
    assert (await session_row(chat.session)).journal_state == state_before


async def test_unclear_mark_stays_while_another_revision_is_unclear(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2 = uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", message="nope1"), revised(j, r2, "edit", message="nope2"))
    assert (await session_row(chat.session)).last_error == "revision_unclear"
    await feed(j, chat, revised(j, r1, "edit", message="m2"))
    assert (await session_row(chat.session)).last_error == "revision_unclear"
    await feed(j, chat, revised(j, r2, "edit", message="m1"))
    assert (await session_row(chat.session)).last_error is None
