"""Clearing the history of a chat the chat core writes (ADR-117).

Its turn state comes from the journal's state document, not from an old
agent's transcript file. A turn that runs, waits for an answer or has a
message queued refuses the clear with 409 ``busy``. Idle, a sleeping
computer and a turn whose end was never written do not hold it.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSentMessage
from app.services.chat_core import state
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

_BASE = "/api/v1/chat-record"
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


async def _core_chat(*, facts: dict | None = None, place_state: str | None = None) -> uuid.UUID:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        place_id = None
        if place_state is not None:
            place = ChatPlace(state=place_state, image="sha256:" + "a" * 64)
            s.add(place)
            await s.flush()
            place_id = place.id
        chat = Chat(
            title="core chat", harness="omp", core_since=utcnow(), place_id=place_id,
            next_seq=1, next_rev=1, pinned=False, agent_default=False,
        )
        if facts is not None:
            chat.state = state.merge([("s", state.empty() | facts)])
        s.add(chat)
        await s.commit()
        return chat.id


def _heard(seconds_ago: float = 0) -> str:
    return (state.now_utc() - timedelta(seconds=seconds_ago)).isoformat()


def _running(*, age: float = 0) -> dict:
    return {"heard": _heard(age), "heard_at": _heard(age), "turns": {
        "t1": {"trigger": "message", "message": "m1", "at": _heard(age)},
    }}


def _waiting(*, age: float = 0) -> dict:
    return {**_running(age=age), "requests": {
        "req:1": {"type": "question", "turn": "t1", "at": _heard(age)},
    }}


def _queued_journal(*, age: float = 0) -> dict:
    return {**state.empty(), "heard": _heard(age), "queue": [{
        "messageId": "m1", "state": "queued", "attempt": 1, "origin": "operator",
        "at": _heard(age), "text": "later",
    }]}


async def _queue_with_mc(chat_id: uuid.UUID) -> None:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(ChatSentMessage(
            id=uuid.uuid4(), chat_id=chat_id, message_id="m-mc", attempt=1,
            text="later", attachments=[], origin="operator", accepted_at=utcnow(), asked_at=utcnow(),
        ))
        await s.commit()


# Functions, not their result: made while pytest collects, "heard just now" is
# over ``STALE_AFTER`` by the time a long suite gets here.
@pytest.mark.parametrize("facts", [_running, _waiting, _queued_journal],
                         ids=["running", "waiting", "queued"])
async def test_core_chat_refuses_to_clear_while_it_works_or_waits(facts, auth_client):
    chat_id = await _core_chat(facts=facts())
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "busy"}, r.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Chat, chat_id)).cleared_at is None


async def test_core_chat_refuses_to_clear_while_a_message_waits_with_mc(auth_client):
    chat_id = await _core_chat(facts=state.empty() | {"heard": _heard()})
    await _queue_with_mc(chat_id)
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "busy"}, r.text


async def test_core_chat_clears_when_idle(auth_client):
    chat_id = await _core_chat(facts=state.empty() | {"heard": _heard()})
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 200, r.text
    assert r.json()["clearedAt"] is not None


async def test_core_chat_clears_when_its_computer_sleeps(auth_client, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", True)
    chat_id = await _core_chat(facts=_running(), place_state="paused")
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 200, r.text
    assert r.json()["clearedAt"] is not None


@pytest.mark.parametrize("place_state", [None, "off"])
async def test_core_chat_clears_after_a_turn_without_an_end_went_stale(place_state, auth_client, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", True)
    chat_id = await _core_chat(facts=_running(age=200), place_state=place_state)
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("said", [
    {"ok": True, "busy": True},
    {"ok": True, "busy": False, "queue": [{"text": "x"}]},
    {"ok": True, "busy": False, "elicitations": [{"id": "e"}]},
    {"ok": True, "busy": False, "current": {}},
], ids=["turn", "queue", "question", "current"])
async def test_place_chat_refuses_while_its_daemon_says_it_works(said, tmp_path, monkeypatch, make_agent, client):
    from tests.test_chat_place_send import make_rig

    rig = await make_rig(tmp_path, monkeypatch, make_agent, client)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        (await s.get(ChatPlace, rig.place)).state = "on"
        await s.commit()
    name = rig.manager.name(rig.place)
    rig.docker.containers[name] = {"State": {"Status": "running"}}
    rig.states.states[name] = said
    r = await rig.client.post(f"{rig.url}/clear", headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "busy"}, r.text


async def test_an_old_agents_transcript_still_counts_when_the_core_has_the_chat(auth_client, monkeypatch):
    from app.services import chat_turn_state

    async def _busy(_session, chats):
        return {c.id: {"state": chat_turn_state.TURN_BUSY, "at": None} for c in chats}

    monkeypatch.setattr(chat_turn_state, "turn_states", _busy)
    chat_id = await _core_chat(facts=state.empty() | {"heard": _heard()})
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "busy"}, r.text


@pytest.mark.parametrize("place_state", [None, "failed"])
async def test_a_message_that_never_arrived_does_not_hold_the_history(place_state, auth_client, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", True)
    chat_id = await _core_chat(facts=_queued_journal(age=3600), place_state=place_state)
    r = await auth_client.post(f"{_BASE}/chats/{chat_id}/clear")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("word", ["lost", "unproven"])
def test_a_message_given_up_holds_nothing(word):
    from app.routers.chat_record import _core_busy

    assert not _core_busy({"queue": [{"state": word, "at": _heard()}], "working": "no"})
    assert _core_busy({"queue": [{"state": "queued", "at": _heard()}], "working": "no"})


async def test_a_daemon_that_does_not_answer_holds_nothing(tmp_path, monkeypatch, make_agent, client):
    from tests.test_chat_place_send import make_rig

    rig = await make_rig(tmp_path, monkeypatch, make_agent, client)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        (await s.get(ChatPlace, rig.place)).state = "on"
        await s.commit()

    async def _silent(_place):
        return None

    monkeypatch.setattr(rig.manager, "busy", _silent)
    r = await rig.client.post(f"{rig.url}/clear", headers=rig.auth)
    assert r.status_code == 200, r.text
