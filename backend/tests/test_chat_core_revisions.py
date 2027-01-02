"""A revision in the server's record (ADR-130, server record): the journal line
``revised`` sets the abandoned path aside under its revision, undo puts it
back, late lines stay aside, and the clean-up leaves revisions alone."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta, timezone

import pytest
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import (
    Chat,
    ChatEvent,
    ChatMove,
    ChatRevision,
    ChatSession,
    ChatSetAside,
)
from app.services import chat_record, chat_record_search
from app.services.chat_core import read
from app.services.chat_core.revisions import MOVE
from app.utils import utcnow
from tests.chat_journal_kit import Journal, core_chat, from_before, entries, source, to_end  # noqa: F401
from tests.test_chat_core_handover import moved_case, place  # noqa: F401
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401
from app.services.chat_core import handover

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "from_before")]

ADMIN = type("U", (), {"role": "admin", "id": None})()


@pytest.fixture(autouse=True)
def mode_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


def base(j: Journal) -> list[dict]:
    return [
        j.say("msg:m1", "first message"),
        j.say("e:t1:1", "first answer"),
        j.say("msg:m2", "second message"),
        j.say("e:t1:2", "second answer"),
    ]


def revised(j: Journal, revision_id, kind: str, message: str = "m2", ref: str = "ref-m2", *,
            before: str = "leaf-tip", after: str = "leaf-parent", **more) -> dict:
    return j.line(
        "revised", revision_id=str(revision_id), kind=kind,
        anchor={"message": message, "native_ref": ref},
        leaf_before=before, leaf_after=after, **more,
    )


async def texts(chat_id) -> list[str]:
    return [e["event"]["text"] for e in await entries(chat_id)
            if e["event"].get("kind") == "message"]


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
    assert {r.source_key for r in await aside_rows(chat.id)} == {"msg:m2", "e:t1:2"}
    async with _db() as s:
        move = await s.get(ChatMove, rid)
        assert move is not None and move.direction == MOVE

    await feed(j, chat, revised(j, undo_id, "undo", before="tip-new", after="tip-old"))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[rid].undone_by == undo_id
    assert rows[undo_id].kind == "undo" and rows[undo_id].state == "applied"
    assert not [r for r in await aside_rows(chat.id) if r.move_id == rid]


async def test_the_same_revised_line_twice_moves_nothing_twice(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    rid = uuid.uuid4()
    line = revised(j, rid, "edit", before="tip-old", after="parent-old")
    await feed(j, chat, line)
    await feed(j, chat, j.say("msg:m2b", "edited second"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second"]
    await feed(j, chat, revised(j, rid, "edit", before="tip-old", after="parent-old"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second"]
    assert len(await revision_rows(chat.id)) == 1
    assert {r.source_key for r in await aside_rows(chat.id)} == {"msg:m2", "e:t1:2"}


async def test_two_revisions_and_undo_of_the_newer_only(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2, undo = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, j.say("msg:m2n", "edited second"), j.say("e:t2:1", "edited answer"))
    await feed(j, chat, revised(j, r2, "again", message="m2n", ref="ref-m2n",
                                before="tip-1", after="parent-m2n"))
    assert await texts(chat.id) == ["first message", "first answer"]
    await feed(j, chat, revised(j, undo, "undo", message="m2n", ref="ref-m2n",
                                before="tip-2", after="tip-1"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[r1].undone_by is None and rows[r2].undone_by == undo
    assert {r.source_key for r in await aside_rows(chat.id) if r.move_id == r1} == {"msg:m2", "e:t1:2"}
    assert not [r for r in await aside_rows(chat.id) if r.move_id == r2]


async def test_undo_after_undo_restores_the_first_path(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, r2, u2, u1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, j.say("msg:m2n", "edited second"), j.say("e:t2:1", "edited answer"))
    await feed(j, chat, revised(j, r2, "remove", message="m2n", ref="ref-m2n",
                                before="tip-1", after="parent-m2n"))
    await feed(j, chat, revised(j, u2, "undo", message="m2n", ref="ref-m2n",
                                before="tip-2", after="tip-1"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    await feed(j, chat, revised(j, u1, "undo", message="m2", ref="ref-m2",
                                before="tip-3", after="tip-0"))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[r2].undone_by == u2 and rows[r1].undone_by == u1


async def test_undo_of_the_undo_returns_to_the_new_path(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    r1, u1, u2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(j, chat, revised(j, r1, "edit", before="tip-0", after="parent-m2"))
    await feed(j, chat, j.say("msg:m2n", "edited second"), j.say("e:t2:1", "edited answer"))
    await feed(j, chat, revised(j, u1, "undo", before="tip-1", after="tip-0"))
    assert await texts(chat.id) == ["first message", "first answer", "second message", "second answer"]
    await feed(j, chat, revised(j, u2, "undo", before="tip-0", after="tip-1"))
    assert await texts(chat.id) == ["first message", "first answer", "edited second", "edited answer"]
    rows = {r.revision_id: r for r in await revision_rows(chat.id)}
    assert rows[u1].undone_by == u2 and rows[r1].undone_by == u1


async def test_late_lines_of_the_abandoned_path_stay_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j),
               j.tool("running", None, key="tool:t1:c1"))
    assert any(e["key"] == "tool:t1:c1" for e in await entries(chat.id))
    # One line arrives just before the revision, one after it: both belong to
    # the path that is now aside, and the newer one must update it there.
    j.write(
        j.tool("done", "before the revision", key="tool:t1:c1"),
        revised(j, uuid.uuid4(), "edit", before="tip", after="parent"),
        j.tool("done", "after the revision", key="tool:t1:c1"),
        j.say("e:t1:2", "second answer changed later"),
    )
    await to_end(source(j, chat.id))
    assert await texts(chat.id) == ["first message", "first answer"]
    rows = await aside_rows(chat.id)
    hidden = {r.source_key: r for r in rows}
    assert hidden["tool:t1:c1"].payload.get("result") == "after the revision"
    assert hidden["e:t1:2"].payload.get("text") == "second answer changed later"
    async with _db() as s:
        assert (await s.exec(select(ChatEvent).where(
            ChatEvent.chat_id == chat.id, ChatEvent.source_key.in_(["tool:t1:c1", "e:t1:2"])))).all() == []


async def test_a_helper_line_belongs_to_its_aside_step(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j),
               j.tool("running", None, key="tool:t1:c1",
                      helpers=[{"id": "H", "status": "running"}]))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="tip", after="parent"))
    await feed(j, chat, j.line("helper", id="H", step="tool:t1:c1", status="done", duration_ms=12, turn="t1"))
    hidden = {r.source_key: r for r in await aside_rows(chat.id)}
    assert hidden["tool:t1:c1"].payload["helpers"][0]["status"] == "done"
    assert await texts(chat.id) == ["first message", "first answer"]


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
        keys = {r.source_key for r in (await s.exec(select(ChatSetAside).where(
            ChatSetAside.chat_id == chat.id))).all()}
        assert "msg:m2" in keys and "gone:1" not in keys


async def test_search_title_state_todo_and_read_aloud_do_not_see_aside(tmp_path):
    j, chat = await start(tmp_path)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.title = ""
        await s.commit()
    def user_line(j, key, text):
        return j.line("entry", turn="t1", key=key, kind="message",
                      data={"role": "user", "text": text, "origin": "operator"})

    await feed(j, chat,
               user_line(j, "msg:m1", "hello"),
               j.say("e:t1:1", "visible answer"),
               user_line(j, "msg:m2", "Hidden title words"),
               j.say("e:t1:2", "hidden answer words"),
               j.line("entry", turn="t1", key="e:t1:3", kind="plan", ts=j.ts(j.clock), data={
                   "items": [{"content": "hidden todo", "status": "pending", "priority": "low"}]}),
               j.line("request_opened", key="req:r1", turn="t1", request="question", ts=j.ts(j.clock),
                      data={"message": "hidden question", "schema": {"type": "object",
                            "properties": {"q": {"type": "string"}}}}),
               j.line("stopped", turn="t1", confirmed=True, background=None))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="tip", after="parent"))
    assert await texts(chat.id) == ["hello", "visible answer"]
    async with _db() as s:
        assert await chat_record_search.search(s, ADMIN, "Hidden") == []
        row = await s.get(Chat, chat.id)
        doc = await read.state_of(s, row)
        assert doc["title"] == "hello"
        assert doc["requests"] == []
        assert doc["lastStop"] is None
        history = await chat_record.chat_history(s, chat.id, limit=100)
        said = json.dumps([e["event"] for e in history["events"]], ensure_ascii=False)
        assert "Hidden" not in said and "hidden" not in said
    visible = await entries(chat.id)
    assert all(e["key"] not in {"msg:m2", "e:t1:2", "e:t1:3", "req:r1"} for e in visible)


async def test_nothing_changes_for_a_chat_without_revised(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, j.say("msg:m1", "one"), j.say("e:t1:1", "answer"))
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
            "0b395cfbd42ef5a811220bf62131eae228bba6bade0254c05d56b0c18922a337")
        sess = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        sdump = json.dumps(sess.journal_state, sort_keys=True, ensure_ascii=False)
        assert hashlib.sha256(sdump.encode()).hexdigest() == (
            "1eae3fef0f59c7f0448b757dfdc99ee9a3180518786a0ae29471a4e0b7fe97ce")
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


async def test_chat_cleared_keeps_revision_aside(tmp_path):
    j, chat = await start(tmp_path)
    await feed(j, chat, *base(j))
    await feed(j, chat, revised(j, uuid.uuid4(), "edit", before="tip", after="parent"))
    point = utcnow() - timedelta(days=40)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.cleared_at = point
        move = ChatMove(chat_id=chat.id, direction="back", at=point, counts={}, copies={})
        s.add(move)
        await s.flush()
        s.add(ChatSetAside(
            move_id=move.id, id=uuid.uuid4(), chat_id=chat.id, session_id=chat.session,
            seq=100, rev=100, source_key="old:1", ts=point - timedelta(days=1), kind="message",
            role="user", payload={"kind": "message", "role": "user", "text": "old"}, created_at=point,
        ))
        for aside in (await s.exec(select(ChatSetAside).where(ChatSetAside.chat_id == chat.id))).all():
            aside.ts = point - timedelta(days=1)
        await s.commit()
        await chat_record.purge_cleared(s, now=point + timedelta(days=chat_record.PURGE_AFTER_DAYS + 1))
    keys = {r.source_key for r in await aside_rows(chat.id)}
    assert {"msg:m2", "e:t1:2"} <= keys and "old:1" not in keys
    assert len(await revision_rows(chat.id)) == 1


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
