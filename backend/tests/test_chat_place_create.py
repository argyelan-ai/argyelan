"""ADR-121, P6 step 2: a new chat of the chat core gets a place of its own
while places are on: the place row and ``chats.place_id`` in the transaction
of the chat, and its agent's program is not asked. Any other chat is made as
before, and the answer says why it has none. With places off the create is
the one of before."""
from __future__ import annotations

import uuid

import pytest
from sqlmodel import func, select

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.runtime import Runtime
from app.routers import chat_record as chat_record_router
from app.services import chat_journals
from app.utils import utcnow
from tests.place_fakes import make_runtime
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db

CHATS = "/api/v1/chat-record/chats"


@pytest.fixture
def switches(monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(settings, "places_per_chat", True)
    return monkeypatch


@pytest.fixture
def asked(monkeypatch):
    """Whom the create asked whether its program writes a journal."""
    who: list[str] = []

    async def writes_one(agent):
        who.append(agent.slug)

    monkeypatch.setattr(chat_journals, "writes_one", writes_one)
    return who


async def _admin():
    return (await _user("admin"))[1]


async def _places() -> int:
    async with _db() as s:
        return (await s.exec(select(func.count()).select_from(ChatPlace))).one()


async def _chat(chat_id) -> Chat:
    async with _db() as s:
        return await s.get(Chat, uuid.UUID(str(chat_id)))


async def test_a_new_chat_of_the_core_gets_a_place_of_its_own(client, switches, asked, make_agent):
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id, workspace_path="/w")
    r = await client.post(CHATS, json={"agentId": str(agent.id), "core": True}, headers=await _admin())
    assert r.status_code == 201, r.text
    assert r.json()["place"] == {"own": True}
    chat = await _chat(r.json()["id"])
    async with _db() as s:
        place = await s.get(ChatPlace, chat.place_id)
    assert place is not None and place.state == "off"
    assert chat.core_since is not None and chat.runtime_id == runtime.id and chat.workspace_path is None
    assert asked == [], "nobody asks the agent's program: the chat does not run there"
    assert chat.title == "Chat", "a name only MC knows it gave: the agent's would look given by hand once it is gone"


@pytest.fixture(params=["harness", "no_runtime", "far_runtime", "sealed", "not_core"])
def case(request):
    return request.param


async def test_any_other_chat_is_made_as_before_and_says_why(client, switches, asked, make_agent, make_board, case):
    runtime = await make_runtime()
    if case == "far_runtime":
        async with _db() as s:
            far = await s.get(Runtime, runtime.id)
            far.endpoint = "https://models.example.com/v1"
            s.add(far)
            await s.commit()
    sealed = {"sealed": True, "board_id": (await make_board(slug="s")).id, "scopes": ["tasks:read"]} \
        if case == "sealed" else {}
    agent = await make_agent(name="A", slug="a", harness="claude" if case == "harness" else "omp",
                             runtime_id=None if case == "no_runtime" else runtime.id, **sealed)
    r = await client.post(CHATS, json={"agentId": str(agent.id), "core": case != "not_core"}, headers=await _admin())
    assert r.status_code == 201, r.text
    assert (await _chat(r.json()["id"])).place_id is None
    assert await _places() == 0
    if case == "not_core":
        assert "place" not in r.json() and asked == []
        return
    why = {"harness": "harness_has_no_place", "no_runtime": "no_runtime",
           "far_runtime": "runtime_not_reachable_for_places", "sealed": "agent_is_sealed"}[case]
    assert r.json()["place"] == {"own": False, "why": why}
    assert asked == ["a"], "made as before: its program is asked"


async def test_with_places_off_the_create_is_the_one_of_before(client, switches, asked, make_agent):
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id, workspace_path="/w")
    switches.setattr(settings, "places_per_chat", False)
    r = await client.post(CHATS, json={"agentId": str(agent.id), "core": True}, headers=await _admin())
    assert r.status_code == 201, r.text
    assert "place" not in r.json()
    chat = await _chat(r.json()["id"])
    assert chat.place_id is None and chat.workspace_path == "/w" and asked == ["omp-a"]
    assert await _places() == 0


async def test_the_same_id_again_gives_the_same_chat_and_one_place(client, switches, asked, make_agent):
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id)
    body, auth = {"agentId": str(agent.id), "core": True, "id": str(uuid.uuid4())}, await _admin()
    first = await client.post(CHATS, json=body, headers=auth)
    second = await client.post(CHATS, json=body, headers=auth)
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"] and second.json()["place"] == {"own": True}
    assert await _places() == 1


async def test_a_create_that_loses_the_race_leaves_no_half_place(client, switches, asked, make_agent, monkeypatch):
    """Two asks with one id at once: the second one's insert fails, and its
    place row goes with its transaction."""
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id)
    chat_id, auth = uuid.uuid4(), await _admin()
    made_with = chat_record_router._chat_made_with
    looks = []

    async def late(session, owner, agent_id, cid):
        looks.append(cid)
        if len(looks) == 1:
            # The other ask commits now, after this one looked.
            async with _db() as s:
                other = ChatPlace()
                s.add(other)
                await s.flush()
                s.add(Chat(id=cid, title="the other", harness="omp", legacy_agent_id=agent_id, place_id=other.id))
                await s.commit()
            return None
        return await made_with(session, owner, agent_id, cid)

    monkeypatch.setattr(chat_record_router, "_chat_made_with", late)
    r = await client.post(CHATS, json={"agentId": str(agent.id), "core": True, "id": str(chat_id)}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["id"] == str(chat_id) and len(looks) == 2
    assert await _places() == 1, "the losing ask made no place of its own"


async def test_the_same_id_again_says_again_why_it_has_no_place(client, switches, asked, make_agent):
    agent = await make_agent(name="A", slug="a", harness="omp", runtime_id=None)
    body, auth = {"agentId": str(agent.id), "core": True, "id": str(uuid.uuid4())}, await _admin()
    first = await client.post(CHATS, json=body, headers=auth)
    second = await client.post(CHATS, json=body, headers=auth)
    assert first.status_code == second.status_code == 201, second.text
    assert first.json()["place"] == second.json()["place"] == {"own": False, "why": "no_runtime"}


async def test_the_losing_side_of_a_race_hears_why_the_chat_has_no_place(client, switches, asked, make_agent,
                                                                         monkeypatch):
    agent = await make_agent(name="A", slug="a", harness="omp", runtime_id=None)
    chat_id, auth = uuid.uuid4(), await _admin()
    made_with = chat_record_router._chat_made_with
    looks = []

    async def late(session, owner, agent_id, cid):
        looks.append(cid)
        if len(looks) == 1:
            async with _db() as s:
                s.add(Chat(id=cid, title="the other", harness="omp", legacy_agent_id=agent_id))
                await s.commit()
            return None
        return await made_with(session, owner, agent_id, cid)

    monkeypatch.setattr(chat_record_router, "_chat_made_with", late)
    r = await client.post(CHATS, json={"agentId": str(agent.id), "core": True, "id": str(chat_id)}, headers=auth)
    assert r.status_code == 201, r.text
    assert len(looks) == 2 and r.json()["place"] == {"own": False, "why": "no_runtime"}


# ── the session list offers agents whose chats run in their own place ──────


class _Proc:
    def __init__(self, out: bytes):
        self._out = out
        self.returncode = 0

    async def communicate(self):
        return self._out, b""


async def _docker_rows(client, headers, listing: bytes = b"") -> dict[str, dict]:
    from unittest.mock import patch

    async def fake_exec(*args, **kwargs):
        return _Proc(listing)

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        r = await client.get("/api/v1/docker-sessions/agents", headers=headers)
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()}


async def test_a_container_less_agent_with_a_place_is_listed_with_null_state(client, switches, make_agent):
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id)
    rows = await _docker_rows(client, await _admin())
    assert str(agent.id) in rows
    assert rows[str(agent.id)]["container_state"] is None
    # A stopped agent container keeps its state, never the null marker.
    stopped = await _docker_rows(client, await _admin(), f"mc-agent-omp\texited\n".encode())
    assert stopped[str(agent.id)]["container_state"] == "exited"


async def test_container_less_listing_asks_the_same_place_question_as_create(
    client, switches, make_agent, make_board
):
    runtime = await make_runtime()
    good = await make_agent(name="Omp", slug="omp-good", harness="omp", runtime_id=runtime.id)
    archived = await make_agent(name="Gone", slug="gone", harness="omp", runtime_id=runtime.id,
                                archived_at=utcnow())
    no_place = await make_agent(name="Claude", slug="claude", harness="claude", runtime_id=runtime.id)
    sealed = await make_agent(name="Seal", slug="seal", harness="omp", runtime_id=runtime.id, sealed=True,
                              board_id=(await make_board(slug="s")).id, scopes=["tasks:read"])
    rows = await _docker_rows(client, await _admin())
    assert str(good.id) in rows
    for agent in (archived, no_place, sealed):
        assert str(agent.id) not in rows, agent.name

    switches.setattr(settings, "places_per_chat", False)
    assert str(good.id) not in await _docker_rows(client, await _admin())
    switches.setattr(settings, "places_per_chat", True)

    switches.setattr(settings, "chat_core_mode", "off")
    assert str(good.id) not in await _docker_rows(client, await _admin())


async def test_container_less_listing_requires_can_start_core_chat(
    client, switches, make_agent, monkeypatch
):
    from app.services import acp_chat_chats

    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-nocore", harness="omp", runtime_id=runtime.id)
    monkeypatch.setattr(acp_chat_chats, "can_start_core_chat", lambda _a: False)
    rows = await _docker_rows(client, await _admin())
    assert str(agent.id) not in rows


async def test_docker_ps_failure_still_answers_container_less_agents(client, switches, make_agent):
    from unittest.mock import patch

    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-docker-fail", harness="omp", runtime_id=runtime.id)

    async def failing_exec(*args, **kwargs):
        raise OSError("docker unavailable")

    with patch("asyncio.create_subprocess_exec", side_effect=failing_exec):
        r = await client.get("/api/v1/docker-sessions/agents", headers=await _admin())
    assert r.status_code == 200, r.text
    rows = {row["id"]: row for row in r.json()}
    assert str(agent.id) in rows
    assert rows[str(agent.id)]["container_state"] is None
