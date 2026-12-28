"""ADR-124: GitHub projects through the routes of a chat: the list, a new chat
on a project, another one, once more, the refused GitHub switch, and what the
chat's view shows. The place manager runs against the stand-ins of
``place_fakes``, git against repositories on this disk."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

import pytest
from sqlalchemy import event
from sqlmodel import func, select

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.services import chat_record  # noqa: F401 — before chat_core.read, which cannot be the first of the two
from app.services import place_disk
from app.services.chat_core import read
from app.services.secrets_helper import upsert_secret_by_key
from tests.conftest import test_engine
from tests.place_fakes import row
from tests.project_kit import KEY, hub, make_repo, with_hub
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig

LIST, CHATS = "/api/v1/chat-projects", "/api/v1/chat-record/chats"


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, fake_redis):
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=fake_redis)
    monkeypatch.setattr(settings, "chat_projects", True)
    rig.hub, rig.redis = hub(tmp_path, monkeypatch), fake_redis
    rig.hub.make("acme/website", {"README.md": "one"})
    rig.hub.make("acme/website", {"new.txt": "n"}, branch="redesign")
    rig.hub.make("acme/handbook", {"book.md": "b"}, public=True)
    with_hub(rig.manager, rig.hub, tmp_path)
    rig.website, rig.handbook = await make_repo("acme/website"), await make_repo("acme/handbook")

    async def listed():
        return await client.get(LIST, headers=rig.auth)

    async def new(project=None, **body):
        extra = {} if project is None else {"project": project}
        return await client.post(CHATS, json={"agentId": str(rig.agent.id), "core": True, **extra, **body}, headers=rig.auth)

    async def on(branch="main", **body):
        """A new chat on the website; its place."""
        r = await new({"id": str(rig.website.id), "branch": branch}, **body)
        assert r.status_code == 201, r.text
        place = await place_of(r.json()["id"])
        # On SQLite every session of a test is one connection: a session of the
        # copy that ends in the background rolls back what the test has not
        # committed yet (a user it is making, say). In MC each has its own.
        if rig.hub.gate is None:
            await rig.manager.projects.settled()
        return r.json()["id"], place

    async def place_of(chat_id) -> uuid.UUID:
        async with _db() as s:
            return (await s.get(Chat, uuid.UUID(chat_id))).place_id

    async def ask(method, chat_id, path="", body=None):
        return await client.request(method, f"{CHATS}/{chat_id}/project{path}", json=body, headers=rig.auth)

    async def state(chat_id) -> dict:
        async with _db() as s:
            return await read.state_of(s, await s.get(Chat, uuid.UUID(str(chat_id))), rig.user)

    rig.listed, rig.new, rig.on, rig.place_of, rig.ask, rig.state = listed, new, on, place_of, ask, state
    rig.settled = rig.manager.projects.settled
    yield rig
    if rig.hub.gate is not None:
        rig.hub.gate.set()
    await rig.settled()


def _no(r) -> tuple[int, str]:
    return r.status_code, r.json()["detail"]["reason"]


async def test_the_list_and_what_may_ask_for_it(rig, client, monkeypatch):
    r = await rig.listed()
    assert r.status_code == 200
    got = {p["name"]: p for p in r.json()["projects"]}
    assert got.keys() == {"website", "handbook"} and got["handbook"]["public"] is True
    assert {b["name"] for b in got["website"]["branches"]} == {"main", "redesign"} and got["website"]["main"] == "main"
    assert KEY not in r.text
    assert (await client.get(LIST)).status_code == 401
    assert (await client.get(LIST, headers=(await _user("viewer"))[1])).status_code == 403
    await rig.redis.flushall()
    rig.hub.down = True
    assert _no(await rig.listed()) == (503, "projects_unreachable")
    for name, off in (("chat_projects", False), ("places_per_chat", False), ("chat_core_mode", "off")):
        with monkeypatch.context() as m:
            m.setattr(settings, name, off)
            assert _no(await rig.listed()) == (404, "projects_off"), name


async def test_a_message_waits_for_the_copy_and_goes_out_by_itself(rig):
    await rig.listed()
    rig.hub.gate = asyncio.Event()
    chat_id, place = await rig.on("redesign")
    doc = await rig.state(chat_id)
    assert doc["project"] == {"name": "website", "public": False, "branch": "redesign", "main": "main", "at": None,
                              "copy": "fetching", "waits": None, "why": None, "tooBig": None, "from": None,
                              "changes": None, "proposal": None}
    mid = str(uuid.uuid4())
    r = await rig.client.post(f"{CHATS}/{chat_id}/messages", json={"messageId": mid, "text": "count", "attachments": []},
                              headers=rig.auth)
    assert r.status_code in (200, 202) and r.json()["place"] == {"status": "waiting", "reason": "project_fetching"}, r.text
    assert [m["messageId"] for m in (await rig.state(chat_id))["queue"]] == [mid]
    assert not rig.daemon.order and not {"run", "start"} & {c[0] for c in rig.docker.calls}
    rig.hub.gate.set()
    await rig.settled()
    assert rig.daemon.order == [mid], "nobody had to do anything"
    project = (await rig.state(chat_id))["project"]
    assert (project["copy"], project["at"]) == ("ready", "2030-01-02T01:04:05+00:00")
    assert (rig.manager.folder(place) / "work/project/new.txt").exists()
    assert (await row(place)).state == "on"


async def test_the_project_says_why_its_copy_waits_for_disk_without_a_message(rig):
    await rig.listed()
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    chat_id, _place = await rig.on("redesign")
    doc = await rig.state(chat_id)
    assert (doc["project"]["copy"], doc["project"]["waits"]) == ("fetching", "disk")
    rig.manager._disk = lambda _path: place_disk.UNKNOWN
    doc = await rig.state(chat_id)
    assert (doc["project"]["copy"], doc["project"]["waits"]) == ("fetching", "disk_unknown")
    rig.manager._disk = lambda _path: None
    await rig.manager.projects.round()
    await rig.settled()
    doc = await rig.state(chat_id)
    assert (doc["project"]["copy"], doc["project"]["waits"]) == ("ready", None)


async def test_the_project_says_why_its_copy_waits_for_disk_with_a_waiting_message(rig):
    await rig.listed()
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    chat_id, _place = await rig.on("redesign")
    mid = str(uuid.uuid4())
    r = await rig.client.post(f"{CHATS}/{chat_id}/messages", json={"messageId": mid, "text": "count", "attachments": []},
                              headers=rig.auth)
    assert r.status_code in (200, 202) and r.json()["place"] == {"status": "waiting", "reason": "project_fetching"}, r.text
    doc = await rig.state(chat_id)
    assert (doc["project"]["copy"], doc["project"]["waits"]) == ("fetching", "disk")
    assert doc["place"]["disk"] == "low" and doc["place"]["state"] == "new"
    assert [m["messageId"] for m in doc["queue"]] == [mid]
    rig.manager._disk = lambda _path: None
    await rig.manager.projects.round()
    await rig.settled()
    doc = await rig.state(chat_id)
    assert (doc["project"]["copy"], doc["project"]["waits"]) == ("ready", None)
    assert (doc["place"]["state"], doc["place"]["disk"], doc["place"]["waiting"]) == ("on", None, 0)
    assert rig.daemon.order == [mid]


async def test_an_open_view_hears_the_project_wait_for_disk_and_the_room_again(rig, fake_redis, monkeypatch):
    import fakeredis.aioredis

    from app.services import sse
    from app.services.chat_core import stream

    server = fake_redis.connection_pool.connection_kwargs["server"]
    monkeypatch.setattr(sse.aioredis, "from_url",
                        lambda *_a, **_k: fakeredis.aioredis.FakeRedis(server=server, decode_responses=True))
    monkeypatch.setattr(settings, "sse_ping_interval", 0.2)
    await rig.listed()
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    chat_id, _place = await rig.on("redesign")
    async with _db() as s:
        chat = await s.get(Chat, uuid.UUID(chat_id))
    seen = []

    async def read():
        async for frame in stream.frames(rig.user, chat, 0):
            if frame["event"] == "state":
                seen.append(json.loads(frame["data"]).get("project"))

    reader = asyncio.create_task(read())
    try:
        async def until(want, timeout=5.0):
            async def wait():
                while not (seen and want(seen[-1])):
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(wait(), timeout)

        await until(lambda p: p and p["copy"] == "fetching" and p["waits"] == "disk")
        rig.manager._disk = lambda _path: None
        await until(lambda p: p and p["copy"] == "fetching" and p["waits"] is None)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def test_the_same_chat_asked_for_twice_is_one_chat_and_one_copy(rig):
    chat_id = str(uuid.uuid4())
    project = {"id": str(rig.website.id), "branch": "main"}
    one, two = await rig.new(project, id=chat_id), await rig.new(project, id=chat_id)
    assert (one.status_code, two.status_code) == (201, 201) and one.json()["id"] == two.json()["id"] == chat_id
    await rig.settled()
    async with _db() as s:
        assert (await s.exec(select(func.count()).select_from(ChatPlace).where(ChatPlace.repo_id.is_not(None)))).one() == 1
    assert rig.hub.fetches == 1


async def test_a_project_that_cannot_be_had_makes_no_chat(rig, make_agent, monkeypatch):
    async def chats() -> int:
        async with _db() as s:
            return (await s.exec(select(func.count()).select_from(Chat))).one()

    await rig.listed()
    before = await chats()
    main = {"id": str(rig.website.id), "branch": "main"}
    assert _no(await rig.new({"id": str(uuid.uuid4()), "branch": "main"})) == (409, "project_unknown")
    assert _no(await rig.new({**main, "branch": "mc/secret"})) == (409, "branch_unknown")
    assert _no(await rig.new(main, core=False)) == (409, "no_computer")
    far = await make_agent(name="S", slug="s", harness="omp")  # no runtime a place could reach
    assert _no(await rig.new(main, agentId=str(far.id))) == (409, "no_computer")
    monkeypatch.setattr(settings, "chat_projects", False)
    assert _no(await rig.new(main)) == (404, "projects_off")
    assert (await rig.new({"id": "x", "branch": "main"})).status_code == 422
    assert await chats() == before


async def test_another_project_or_none_until_there_is_a_copy(rig):
    await rig.listed()
    rig.hub.down = True
    chat_id, place = await rig.on()
    await rig.settled()
    assert (await rig.state(chat_id))["project"]["copy"] == "unreachable"
    assert (await rig.ask("POST", chat_id, "/fetch")).status_code == 202
    await rig.settled()
    assert (await rig.state(chat_id))["project"]["copy"] == "unreachable"
    rig.hub.down = False
    book = {"id": str(rig.handbook.id), "branch": "main"}
    assert _no(await rig.ask("PUT", chat_id, body={"project": {**book, "branch": "nope"}})) == (409, "branch_unknown")
    r = await rig.ask("PUT", chat_id, body={"project": book})
    assert r.status_code == 200, r.text
    await rig.settled()
    project = (await rig.state(chat_id))["project"]
    assert (project["name"], project["public"], project["copy"]) == ("handbook", True, "ready")
    inside = rig.manager.folder(place) / "work/project"
    assert (inside / "book.md").exists()
    for body in ({"project": {"id": str(rig.website.id), "branch": "main"}}, {"project": None}):
        assert _no(await rig.ask("PUT", chat_id, body=body)) == (409, "copy_exists")
    assert _no(await rig.ask("POST", chat_id, "/fetch")) == (409, "copy_exists")
    assert (await rig.state(chat_id))["project"]["name"] == "handbook" and (inside / "book.md").exists()


async def test_without_a_project_after_all_what_waits_goes_out(rig):
    rig.hub.down = True
    chat_id, _place = await rig.on()
    await rig.settled()
    mid = str(uuid.uuid4())
    r = await rig.client.post(f"{CHATS}/{chat_id}/messages", json={"messageId": mid, "text": "hi", "attachments": []},
                              headers=rig.auth)
    assert r.json()["place"] == {"status": "waiting", "reason": "project_unreachable"}
    assert (await rig.ask("PUT", chat_id, body={"project": None})).status_code == 200
    await rig.settled()
    assert rig.daemon.order == [mid] and "project" not in await rig.state(chat_id)


async def test_who_may_change_it(rig, client, monkeypatch):
    chat_id, _place = await rig.on()
    await rig.settled()
    viewer = (await _user("viewer"))[1]
    for method, path in (("PUT", ""), ("POST", "/fetch")):
        url = f"{CHATS}/{chat_id}/project{path}"
        assert (await client.request(method, url, json={"project": None})).status_code == 401
        assert (await client.request(method, url, json={"project": None}, headers=viewer)).status_code == 403
        assert _no(await rig.ask(method, uuid.uuid4(), path, {"project": None})) == (404, "chat_gone")
        assert _no(await rig.ask(method, rig.chat.id, path, {"project": None})) == (409, "no_project")
    for body in ({}, {"project": {"id": str(rig.website.id)}}, {"project": None, "url": "https://evil.example"}):
        assert _no(await rig.ask("PUT", chat_id, body=body)) == (422, "bad_request"), body
    monkeypatch.setattr(settings, "chat_projects", False)
    assert _no(await rig.ask("POST", chat_id, "/fetch")) == (404, "projects_off")


async def test_the_server_refuses_the_github_switch_in_a_projects_chat(rig):
    chat_id, place = await rig.on()
    await rig.settled()
    async def switch(chat, on):
        return await rig.client.post(f"{CHATS}/{chat}/computer/github", json={"on": on}, headers=rig.auth)

    assert _no(await switch(chat_id, True)) == (409, "project_no_github")
    assert (await row(place)).github is False and (await rig.state(chat_id))["place"]["github"] is False
    assert (await switch(chat_id, False)).json() == {"on": False}
    assert (await switch(rig.chat.id, True)).json() == {"on": True}, "a chat without a project keeps it"


async def test_a_chat_without_a_project_says_and_shows_nothing_new(rig, monkeypatch):
    r = await rig.new()
    assert r.status_code == 201 and "project" not in r.json()
    with_it_on = json.dumps(await rig.state(rig.chat.id), sort_keys=True, default=str)
    assert "project" not in json.loads(with_it_on)
    monkeypatch.setattr(settings, "chat_projects", False)
    off = json.loads(json.dumps(await rig.state(rig.chat.id), sort_keys=True, default=str))
    assert off.keys() == json.loads(with_it_on).keys() and off["place"] == json.loads(with_it_on)["place"]
    assert (await rig.send()).status_code == 200
    folder = rig.manager.folder(rig.place)
    assert not (folder / "work" / "project").exists() and rig.hub.looks == rig.hub.fetches == 0


async def test_the_list_and_single_view_show_only_the_project_name(rig):
    chat_id, _place = await rig.on()
    r = await rig.client.get(CHATS, headers=rig.auth)
    assert r.status_code == 200, r.text
    row = next(c for c in r.json()["chats"] if c["id"] == chat_id)
    assert row["project"] == {"name": "website"}
    assert set(row["project"]) == {"name"}
    async with _db() as s:
        view = await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(chat_id)))
    assert view["project"] == {"name": "website"} and set(view["project"]) == {"name"}
    assert "acme/website" not in r.text


async def test_without_a_project_or_with_projects_off_there_is_no_project_field(rig, monkeypatch):
    project_id, _place = await rig.on()
    plain = await rig.new()
    plain_id = plain.json()["id"]

    async def rows() -> dict[str, dict]:
        r = await rig.client.get(CHATS, headers=rig.auth)
        assert r.status_code == 200, r.text
        return {c["id"]: c for c in r.json()["chats"]}

    got = await rows()
    assert got[project_id]["project"] == {"name": "website"} and "project" not in got[plain_id]
    async with _db() as s:
        assert "project" in await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(project_id)))
        assert "project" not in await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(plain_id)))
    for name, off in (("chat_projects", False), ("places_per_chat", False), ("chat_core_mode", "off")):
        with monkeypatch.context() as m:
            m.setattr(settings, name, off)
            got = await rows()
            assert "project" not in got[project_id] and "project" not in got[plain_id], name
            async with _db() as s:
                view = await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(project_id)))
            assert "project" not in view, name


async def test_the_list_hides_another_users_chat_and_project(rig):
    chat_id, _place = await rig.on()
    _viewer, auth = await _user("viewer")
    r = await rig.client.get(CHATS, headers=auth)
    assert r.status_code == 200, r.text
    got = {c["id"]: c for c in r.json()["chats"]}
    assert chat_id not in got and all("project" not in c for c in got.values())
    assert "website" not in r.text


async def test_a_deleted_place_leaves_no_project_in_the_list_or_view(rig):
    chat_id, place = await rig.on()
    await rig.settled()
    async with _db() as s:
        await s.delete(await s.get(ChatPlace, place))
        await s.commit()
    r = await rig.client.get(CHATS, headers=rig.auth)
    row = next(c for c in r.json()["chats"] if c["id"] == chat_id)
    assert "project" not in row
    async with _db() as s:
        view = await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(chat_id)))
    assert "project" not in view


async def test_the_list_needs_only_one_project_query_for_one_or_many_chats(rig):
    await rig.on()
    await rig.settled()

    async def count() -> int:
        n = 0

        def seen(*_a, **_k):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", seen)
        try:
            async with _db() as s:
                rows = await chat_record.list_chats(s, rig.user, limit=100)
                assert any(r.get("project") == {"name": "website"} for r in rows)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", seen)
        return n

    one = await count()
    async with _db() as s:
        for i in range(3):
            place = ChatPlace(project_name="acme/website", project_branch="main")
            s.add(place)
            await s.flush()
            s.add(Chat(title=f"P{i}", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                       place_id=place.id, next_seq=1))
        await s.commit()
    assert await count() == one


async def test_the_key_is_in_no_answer_no_log_and_no_folder_of_the_chat(rig, caplog):
    caplog.set_level(logging.DEBUG)
    async with _db() as s:
        await upsert_secret_by_key(s, "github_token", KEY, provider="github")
        await s.commit()
    said = [(await rig.listed()).text]
    chat_id, place = await rig.on()
    await rig.settled()
    said += [(await rig.ask("POST", chat_id, "/fetch")).text, json.dumps(await rig.state(chat_id), default=str)]
    r = await rig.client.post(f"{CHATS}/{chat_id}/messages",
                              json={"messageId": str(uuid.uuid4()), "text": "hi", "attachments": []}, headers=rig.auth)
    said.append(r.text)
    assert (await row(place)).state == "on"
    files = [p for p in rig.manager.folder(place).rglob("*") if p.is_file() and not p.is_symlink()]
    assert any(p.name == "config" for p in files)
    assert not [p for p in files if KEY.encode() in p.read_bytes()]
    assert KEY not in "".join(said) and KEY not in caplog.text and KEY not in repr(rig.docker.calls)


async def test_a_disconnected_repository_leaves_the_chat_its_copy(rig):
    chat_id, place = await rig.on()
    await rig.settled()
    r = await rig.client.delete(f"/api/v1/repos/{rig.website.id}", headers=rig.auth)
    assert r.status_code == 204
    async with _db() as s:  # SQLite does not follow foreign keys here; Postgres does (its own test)
        p = await s.get(ChatPlace, place)
        p.repo_id = None
        s.add(p)
        await s.commit()
    project = (await rig.state(chat_id))["project"]
    assert (project["name"], project["public"], project["copy"], project["main"]) == ("website", True, "ready", None)
    assert (await rig.manager.ensure_on(place)).status == "ready"


async def test_an_open_view_hears_that_the_copy_is_there(rig, monkeypatch):
    from app.services.chat_core import signal

    woken = []
    monkeypatch.setattr(signal, "mark_changed", lambda s, chat_id: woken.append(str(chat_id)))
    rig.hub.gate = asyncio.Event()
    chat_id, _place = await rig.on()
    woken.clear()
    rig.hub.gate.set()
    await rig.settled()
    assert chat_id in woken
