"""One message through all it can go through, on whichever database the lane
has: on its way, in the turn, not answered, sent once more, answered."""
from __future__ import annotations

import uuid

from sqlmodel import select

from app.models.chat_record import Chat, ChatSentMessage
from app.services import chat_messages
from app.services.chat_core import read
from app.utils import utcnow
from tests.chat_journal_kit import core_chat, entries, source, to_end, words_kept
from tests.test_chat_core_words import Now
from tests.test_chat_core_write import _db


async def walk(tmp_path) -> None:
    await words_kept()
    j = Now(tmp_path).open()
    c = await core_chat(j.native)
    mid, src = str(uuid.uuid4()), source(j, c.id)

    async def row(**values) -> None:
        async with _db() as s:
            mine = (await s.exec(select(ChatSentMessage).where(ChatSentMessage.message_id == mid))).first() \
                or ChatSentMessage(chat_id=c.id, message_id=mid, text="blue", attachments=[], origin="operator",
                                   accepted_at=utcnow(), asked_at=utcnow())
            for k, v in values.items():
                setattr(mine, k, v)
            s.add(mine)
            await s.commit()

    async def queue() -> list[tuple[str, int]]:
        async with _db() as s:
            doc = await read.state_of(s, await s.get(Chat, c.id))
        return [(q["state"], q["attempt"]) for q in doc["queue"] if q["messageId"] == mid]

    async def shown() -> dict:
        return next(e for e in await entries(c.id) if e["key"] == f"msg:{mid}")

    def said(**more) -> dict:
        return j.line("entry", turn="t1", key=f"msg:{mid}", kind="message", native_ref=None,
                      data={"role": "user", "origin": "operator", "message": mid, "text": "blue", **more})

    await row(state="steering")
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m-1", attempt=1),
            j.line("message", id=mid, status="accepted", attempt=1, origin="operator", queued=False, text="blue", steering=True))
    await to_end(src)
    assert await queue() == [("steering", 1)]

    first = said(steered=True)
    j.write(first)
    await to_end(src)
    assert await queue() == [], "MC's row still says steering: the entry counts"
    entry = await shown()
    assert (entry["turn"], entry["event"]["steered"], entry["event"]["record"]) == ("t1", True, "mc")

    j.write({**said(steered=True, unanswered=True), "ts": first["ts"]}, j.line("turn_ended", turn="t1", reason="cancelled"))
    await to_end(src)
    assert (await shown())["event"]["unanswered"] is True and await queue() == []

    await row(state="queued", attempt=2)
    assert await queue() == [("queued", 2)], "it waits, although the chat shows the first attempt"
    j.write(j.line("turn_started", turn="t2", trigger="message", message=mid, attempt=2), {**said(), "turn": "t2"})
    await to_end(src)
    entry = await shown()
    assert await queue() == [] and entry["turn"] == "t2"
    assert "steered" not in entry["event"] and "unanswered" not in entry["event"]
    async with _db() as s:
        assert await chat_messages.waiting(s, c.id, []) == []
