"""A message sent while the agent works (ADR-117 §9, ``steer``): MC asks for it
where a person sends, never for its own words, and says what is true of it."""
from __future__ import annotations

import inspect
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from app.models.chat_record import ChatEvent, ChatSession
from app.services import agent_chat_input, chat_messages, chat_place, place_control
from app.services.acp_chat_transport import DockerCtlTransport
from app.services.chat_core import journal, state, values, words
from app.utils import utcnow
from tests.chat_steer_walk import walk
from tests.test_chat_core_words import core_on  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, LATER, a_while_later, chat, daemon, rows  # noqa: F401 — fixtures used by name
from tests.test_chat_messages import words as said
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


async def send(chat, message_id, text="blue", **body):
    return await chat.call("POST", "/messages", json={"messageId": message_id, "text": text, "attachments": [], **body})


# ── who steers ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("body, steers", [({}, False), ({"deliver": "steer"}, True), ({"deliver": "queue"}, False)])
async def test_a_persons_message_steers_when_the_surface_asks_for_it(chat, daemon, body, steers):
    daemon.busy = daemon.steers = True
    status, answer = await send(chat, ID, **body)
    assert (status, answer["delivery"]) == (200, said("steering" if steers else "queued"))
    assert daemon.steered == [steers]
    assert [r.state for r in await rows()] == ["steering" if steers else "queued"]
    assert await chat.queue() == [(ID, "steering" if steers else "queued", "blue")]


async def test_another_word_is_refused(chat, daemon):
    assert (await send(chat, ID, deliver="now"))[1]["detail"]["reason"] == "bad_request"
    assert daemon.seen == []


async def test_a_daemon_from_before_it_lets_it_wait(chat, daemon):
    """The new app before the new image."""
    daemon.busy = True
    assert (await send(chat, ID, deliver="steer"))[1]["delivery"] == said("queued")


async def test_a_second_attempt_is_a_turn_of_its_own(chat, daemon):
    daemon.busy = daemon.steers = True
    await send(chat, ID, deliver="steer")
    daemon.ledger[ID].update(state="ended", reason="not_answered")
    assert (await chat.again())[1]["delivery"]["attempt"] == 2
    assert daemon.steered == [True, False]


async def test_mcs_own_words_never_steer(chat, daemon):
    assert inspect.signature(chat_messages.send).parameters["steer"].default is False
    assert "steer" not in inspect.getsource(place_control.say_as_person)
    daemon.busy = daemon.steers = True
    await agent_chat_input.send_text(chat.agent, "a reminder", origin="nudge")
    assert daemon.steered == [False]


async def test_the_wire_is_what_it_was_when_nobody_steers(monkeypatch):
    calls = []
    transport = DockerCtlTransport("a")

    async def call(op, payload=None):
        calls.append((op, payload))
        return {"ok": True}

    monkeypatch.setattr(transport, "_call", call)
    await transport.prompt("x", mode="queue", origin="operator", message_id=ID)
    await transport.prompt("x", mode="queue", origin="operator", message_id=ID, steer=True)
    assert calls[0] == ("prompt", {"text": "x", "messageId": ID, "origin": "operator", "mode": "queue"})
    assert calls[1] == ("prompt", {**calls[0][1], "steer": True}), "the mode stays: an older daemon lets it wait"


# ── what became of it ─────────────────────────────────────────────────────


async def test_arrived_and_not_answered_can_go_again_answered_not(chat, daemon):
    daemon.busy = daemon.steers = True
    await send(chat, ID, deliver="steer")
    daemon.ledger[ID].update(state="ended", reason="answered")
    assert (await chat.ask())[1]["delivery"] == said("ended", reason="answered")
    assert (await chat.again())[1]["duplicate"] is True
    assert len(daemon.seen) == 1


async def test_lost_with_the_program_it_can_go_again(chat, daemon):
    daemon.busy = daemon.steers = True
    await send(chat, ID, deliver="steer")
    daemon.ledger[ID].update(state="lost", reason="restarted")
    assert (await chat.ask())[1]["delivery"] == said("lost", reason="restarted")
    assert (await chat.again())[1]["delivery"] == said("queued", 2)


async def test_it_cannot_be_taken_back(chat, daemon):
    daemon.busy = daemon.steers = True
    await send(chat, ID, deliver="steer")
    status, answer = await chat.back()
    assert (status, answer["detail"]["reason"]) == (409, "already_running")


async def test_its_second_attempt_waits_although_the_chat_shows_the_first(chat, daemon):
    """No turn is named after a message that steered: its entry says it."""
    daemon.busy = daemon.steers = True
    await send(chat, ID, deliver="steer")
    async with _db() as s:
        session = ChatSession(chat_id=chat.id, native_session_id="s-1")
        s.add(session)
        await s.flush()
        s.add(ChatEvent(chat_id=chat.id, session_id=session.id, seq=1, rev=1, kind="message", source_key=f"msg:{ID}", ts=utcnow() - timedelta(minutes=1),
                        payload={"kind": "message", "role": "user", "text": "blue", "message": ID, "steered": True}, payload_hash="h"))
        await s.commit()
    assert await chat.queue() == [], "it stands in the chat"
    daemon.ledger[ID].update(state="ended", reason="not_answered")
    await a_while_later()
    await chat.again()
    assert await chat.queue() == [(ID, "queued", "blue")]


# ── what the program can ──────────────────────────────────────────────────


@pytest.mark.parametrize("mirror, can", [({"messageIds": True, "steers": True}, "yes"), ({"messageIds": True}, "no"),
                                         ({"messageIds": True, "steers": "yes"}, "no")])
async def test_the_view_hears_it_from_the_program(chat, daemon, monkeypatch, mirror, can):
    from app.services import acp_chat_transport

    chat_place._said.clear()
    monkeypatch.setattr(acp_chat_transport, "read_acp_chat_state", lambda _a: mirror)
    await chat.queue()
    _status, page = await chat.call("GET", "/entries")
    assert page["state"]["capabilities"]["steer"] == can


# ── the journal ───────────────────────────────────────────────────────────

AT = "2026-12-27T12:00:0{}.000Z"


def line(n, type_, **fields):
    return {"n": n, "at": AT.format(n), "ts": AT.format(n), "type": type_, **fields}


STARTED = line(1, "turn_started", turn="t-1", trigger="message", message="m-1", attempt=1)
ON_ITS_WAY = line(2, "message", id="m-2", status="accepted", attempt=1, origin="operator", queued=False, text="blue", steering=True)
ARRIVED = line(3, "entry", turn="t-1", key="msg:m-2", kind="message",
               data={"role": "user", "origin": "operator", "message": "m-2", "text": "blue", "steered": True})
ENDED = line(4, "turn_ended", turn="t-1", reason="cancelled")


async def test_on_its_way_then_arrived_in_the_same_turn():
    facts = state.fold(None, [STARTED, ON_ITS_WAY])
    assert [(m["messageId"], m["state"]) for m in facts["queue"]] == [("m-2", "steering")]
    facts = state.fold(facts, [ARRIVED])
    assert facts["queue"] == [] and list(facts["turns"]) == ["t-1"]


async def test_the_turn_did_not_take_it_so_it_waits():
    facts = state.fold(None, [STARTED, ON_ITS_WAY, {**ON_ITS_WAY, "n": 3, "queued": True, "steering": False}])
    assert [(m["messageId"], m["state"], m["at"]) for m in facts["queue"]] == [("m-2", "queued", AT.format(2))]


async def test_the_entry_says_it_and_only_yes_counts():
    fold = journal.Fold({}, last_ts=None, now=utcnow())
    for item in (STARTED, ARRIVED, {**ARRIVED, "n": 5, "data": {**ARRIVED["data"], "unanswered": True}}, ENDED):
        fold.apply(item)
    entry = fold.entries["msg:m-2"]
    assert (entry.payload["steered"], entry.payload["unanswered"], entry.turn) == (True, True, "t-1")
    assert values.entry("message", {"role": "user", "text": "x", "steered": "yes"})["steered"] is None


async def test_mcs_words_keep_what_the_program_says_of_it():
    from types import SimpleNamespace

    payload = {"kind": "message", "role": "user", "origin": "operator", "text": "blue", "message": "m-2", "steered": True,
               "unanswered": True}
    row = SimpleNamespace(text="blue", message_id="m-2", origin="operator", attachments=[], state="steering", user_id=None)
    shown = words._message(payload, {}, row, words.Old(False, {}), "m-2")
    assert (shown["record"], shown["steered"], shown["unanswered"]) == (words.MC, True, True)


async def test_a_command_that_works_on_beside_the_turn():
    data = values.entry("tool", {"status": "running", "background": True, "name": "bash"})
    assert (data["status"], data["background"]) == ("running", True)


async def test_the_programs_words_are_the_ones_mc_knows():
    source = (Path(__file__).resolve().parents[2] / "docker" / "omp-bridge" / "acp_chat_delivery.py").read_text()
    assert re.search(r'^STEERING = "(\w+)"', source, re.M).group(1) in chat_messages._WORDS
    assert re.search(r'^NOT_ANSWERED = "(\w+)"', source, re.M).group(1) not in chat_messages._DONE


async def test_one_message_through_all_it_can_go_through(tmp_path, core_on):  # noqa: F811
    await walk(tmp_path)


# ── held until the agent's next step ──────────────────────────────────────

HELD = {**ON_ITS_WAY, "n": 3, "at": AT.format(3), "held": True}


async def test_held_it_keeps_its_place_and_then_arrives():
    facts = state.fold(None, [STARTED, ON_ITS_WAY, HELD])
    assert [(m["messageId"], m["state"], m["at"]) for m in facts["queue"]] == [("m-2", "held", AT.format(2))]
    facts = state.fold(facts, [{**ARRIVED, "n": 4}])
    assert facts["queue"] == []


async def test_held_it_can_be_taken_back_with_its_files(chat, daemon, tmp_path, monkeypatch):
    from app.config import settings
    from app.models.reference_file import ReferenceFile

    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    (tmp_path / ".mc" / "references" / "a").mkdir(parents=True)
    (tmp_path / ".mc" / "references" / "a" / "x").write_bytes(b"x")
    async with _db() as s:
        ref = ReferenceFile(agent_id=chat.agent.id, rel_path="a/x", original_name="x.png", size=1, mime="image/png")
        s.add(ref)
        await s.commit()
        ref_id = ref.id
    daemon.busy = daemon.steers = daemon.holds = True
    status, _answer = await chat.call("POST", "/messages", json={"messageId": ID, "text": "blue", "attachments": [str(ref_id)], "deliver": "steer"})
    assert status == 200 and daemon.steered == [True]
    assert (await chat.ask())[1]["delivery"] == said("held")
    file = {"id": str(ref_id), "name": "x.png", "size": 1, "mime": "image/png"}
    status, back = await chat.back()
    assert (status, back["text"], back["attachments"]) == (200, "blue", [file])
    assert daemon.ledger[ID]["reason"] == "withdrawn"
    assert (await chat.back())[1]["text"] == "blue", "the second device hears the same"


async def test_held_and_gone_in_meanwhile_it_is_too_late(chat, daemon):
    daemon.busy = daemon.steers = daemon.holds = True
    await send(chat, ID, deliver="steer")
    daemon.ledger[ID]["state"] = "handed_over"
    status, answer = await chat.back()
    assert (status, answer["detail"]["reason"]) == (409, "already_running")


async def test_held_is_a_word_mc_knows_and_shows_while_it_waits(chat, daemon):
    source = (Path(__file__).resolve().parents[2] / "docker" / "omp-bridge" / "acp_chat_delivery.py").read_text()
    assert re.search(r'^HELD = "(\w+)"', source, re.M).group(1) == "held" and "held" in chat_messages._WORDS
    daemon.busy = daemon.steers = daemon.holds = True
    await send(chat, ID, deliver="steer")
    assert [r.state for r in await rows()] == ["held"]
    assert await chat.queue() == [(ID, "held", "blue")], "before the journal says it"
