"""``WS …/chats/{id}/computer/screen``: watching a chat's own computer (bauplan B3, interface A).

Same right to see as the chat's ``entries``; a chat of somebody else, an
unknown one and a malformed id close the same way. A place that is off is
never started by watching. Nothing a client sends reaches the helper; only
``seen`` has an effect at all.

The socket is driven over ASGI in the test's own event loop: on SQLite all
sessions share one connection, and a client on another loop would write
into it from another thread.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.routers import chat_computer
from app.services import place_screen, stream_tickets
from app.services.place_screen import ScreenHub
from app.utils import utcnow
from tests.place_fakes import row
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig
from tests.test_place_screen import JPEG, Spawner

WAIT = 3.0


class Socket:
    """One browser WebSocket, spoken to the app as ASGI messages."""

    def __init__(self, app, path: str, query: str) -> None:
        self._in: asyncio.Queue = asyncio.Queue()
        self._out: asyncio.Queue = asyncio.Queue()
        scope = {"type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws", "http_version": "1.1",
                 "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query.encode(),
                 "headers": [(b"host", b"test")], "client": ("127.0.0.1", 50000), "server": ("test", 80),
                 "subprotocols": [], "state": {}}
        self._in.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self._in.get, self._out.put))

    async def message(self) -> dict:
        return await asyncio.wait_for(self._out.get(), WAIT)

    async def opened(self) -> int | None:
        """None when the server accepted, else the code it closed with."""
        first = await self.message()
        return None if first["type"] == "websocket.accept" else first["code"]

    async def item(self):
        """The next thing the server sends: a JSON document or bytes; a
        close as ``("closed", code, reason)``."""
        got = await self.message()
        if got["type"] == "websocket.close":
            return ("closed", got.get("code"), got.get("reason"))
        assert got["type"] == "websocket.send", got
        return got["bytes"] if got.get("bytes") is not None else json.loads(got["text"])

    async def state(self, screen: str) -> dict:
        while True:
            got = await self.item()
            assert not isinstance(got, tuple), got
            if isinstance(got, dict) and got.get("type") == "state" and got["screen"] == screen:
                return got

    def send(self, text: str | None = None, data: bytes | None = None) -> None:
        msg = {"type": "websocket.receive"}
        msg["text" if text is not None else "bytes"] = text if text is not None else data
        self._in.put_nowait(msg)

    async def leave(self) -> None:
        self._in.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, WAIT)


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, fake_redis):
    from app.main import app

    r = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=fake_redis)

    async def _redis():
        return fake_redis

    monkeypatch.setattr(stream_tickets, "get_redis", _redis)
    import app.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_ws_session", _db)
    # The access look stays out of the way: on SQLite it would read while the
    # channel's keep writes the row. One test below makes it look.
    monkeypatch.setattr(chat_computer, "SCREEN_ACCESS_S", 3600.0)
    r.spawner = Spawner()
    r.hub = ScreenHub(spawn=r.spawner, keep_s=0.05, retry_s=(0.05,), end_wait_s=0.05)
    monkeypatch.setattr(place_screen, "hub", lambda: r.hub)
    r.path = f"{r.url}/computer/screen"

    async def ticket(user=None, path=None) -> str:
        return await stream_tickets.issue_ticket(user_id=str((user or r.user).id), token_version=0,
                                                 path=path or r.path)

    def open_(query: str, path: str | None = None) -> Socket:
        return Socket(app, path or r.path, query)

    r.ticket, r.open = ticket, open_
    yield r
    await r.hub.shutdown()


async def _watch(rig, user=None) -> Socket:
    ws = rig.open(f"ticket={await rig.ticket(user)}")
    assert await ws.opened() is None
    return ws


async def _on(rig) -> None:
    sent = await rig.send("hello")
    assert sent.status_code == 200, sent.text
    assert (await row(rig.place)).state == "on"


def _docker_starts(rig) -> list:
    return [c for c in rig.docker.calls if c[0] in ("run", "start", "unpause")]


# ── the ticket ──────────────────────────────────────────────────────────


def test_the_screen_path_can_have_a_ticket():
    chat = uuid.uuid4()
    assert stream_tickets.is_stream_path(f"/api/v1/chat-record/chats/{chat}/computer/screen")
    assert not stream_tickets.is_stream_path(f"/api/v1/chat-record/chats/{chat}/computer/files")


async def test_without_a_ticket_the_socket_is_refused(rig):
    assert await rig.open("").opened() == 4001
    assert await rig.open("ticket=made-up").opened() == 4001


async def test_a_ticket_opens_the_screen_once(rig):
    ticket = await rig.ticket()
    first = rig.open(f"ticket={ticket}")
    assert await first.opened() is None
    assert await rig.open(f"ticket={ticket}").opened() == 4001
    await first.leave()


async def test_a_ticket_for_another_path_is_refused(rig):
    other = f"/api/v1/chat-record/chats/{uuid.uuid4()}/computer/screen"
    assert await rig.open(f"ticket={await rig.ticket(path=other)}").opened() == 4001


# ── which chat ──────────────────────────────────────────────────────────


async def _closed(rig, path: str, user=None) -> tuple:
    ws = rig.open(f"ticket={await rig.ticket(user, path)}", path)
    assert await ws.opened() is None
    got = await ws.item()
    assert isinstance(got, tuple) and got[0] == "closed", got
    return got[1:]


async def test_a_foreign_an_unknown_and_a_malformed_chat_look_the_same(rig):
    viewer, _ = await _user("viewer")
    async with _db() as s:
        place = ChatPlace(state="on")
        s.add(place)
        await s.flush()
        theirs = Chat(title="theirs", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                      place_id=place.id, owner_user_id=viewer.id, next_seq=1, pinned=False, agent_default=False)
        s.add(theirs)
        await s.commit()
    other, _ = await _user("viewer")
    base = "/api/v1/chat-record/chats"
    seen = {await _closed(rig, f"{base}/{theirs.id}/computer/screen", other),
            await _closed(rig, f"{base}/{uuid.uuid4()}/computer/screen", other),
            await _closed(rig, f"{base}/not-a-chat/computer/screen", other)}
    assert seen == {(4404, "chat_gone")}
    assert rig.spawner.helpers == []


async def test_a_chat_without_a_computer_says_so(rig):
    async with _db() as s:
        chat = Chat(title="agent chat", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                    next_seq=1, pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
    got = await _closed(rig, f"/api/v1/chat-record/chats/{chat.id}/computer/screen")
    assert got == (4409, "no_computer")


async def test_a_viewer_may_watch_like_reading_entries(rig):
    viewer, _ = await _user("viewer")
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.owner_user_id = None  # a chat every viewer may see, as in the entries tests
        s.add(chat)
        await s.commit()
    ws = await _watch(rig, viewer)
    assert (await ws.state("off"))["reason"] == "computer_off"
    await ws.leave()


async def test_an_archived_chat_shows_the_screen_off(rig):
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.archived_at = utcnow()
        s.add(chat)
        await s.commit()
    ws = await _watch(rig)
    got = await ws.item()
    assert got["screen"] == "off" and got["reason"] == "chat_archived"
    assert (await ws.item())[:2] == ("closed", 1000)
    assert rig.spawner.helpers == []


# ── off and on ──────────────────────────────────────────────────────────


async def test_watching_a_computer_that_is_off_starts_nothing(rig):
    ws = await _watch(rig)
    got = await ws.state("off")
    assert got == {"type": "state", "screen": "off", "reason": "computer_off", "width": None, "height": None,
                   "page": None, "control": "agent"}
    await asyncio.sleep(0.2)
    assert rig.spawner.helpers == [] and _docker_starts(rig) == []
    assert (await row(rig.place)).state == "off"
    assert not await rig.manager.watched(rig.place)
    await ws.leave()


async def test_watching_a_computer_that_is_on_keeps_it_awake_and_shows_it(rig):
    await _on(rig)
    ws = await _watch(rig)
    await ws.state("starting")
    helper = await rig.spawner.nth(0)
    assert rig.spawner.names == [rig.manager.name(rig.place)]
    assert await rig.manager.watched(rig.place)
    helper.state()
    helper.picture()
    live = await ws.state("live")
    assert live["page"] == {"url": "https://example.org/", "title": "Example"}
    got = await ws.item()
    assert got == (1).to_bytes(4, "big") + JPEG
    await ws.leave()
    assert helper.returncode is not None and not rig.hub.running(rig.place)


async def test_two_people_watching_share_one_exec(rig):
    await _on(rig)
    one, two = await _watch(rig), await _watch(rig)
    helper = await rig.spawner.nth(0)
    helper.picture()
    for ws in (one, two):
        while not isinstance(got := await ws.item(), bytes):
            pass
        assert got[4:] == JPEG
    assert len(rig.spawner.helpers) == 1
    await one.leave()
    assert helper.returncode is None
    await two.leave()
    assert helper.returncode is not None


# ── what a client sends ────────────────────────────────────────────────


async def test_nothing_a_client_sends_reaches_the_helper_and_only_seen_counts(rig):
    await _on(rig)
    ws = await _watch(rig)
    helper = await rig.spawner.nth(0)
    helper.picture(JPEG + b"1")
    while not isinstance(got := await ws.item(), bytes):
        pass
    n = int.from_bytes(got[:4], "big")
    helper.picture(JPEG + b"2")
    for text in ('{"type":"take"}', '{"type":"done"}', '{"type":"text","text":"rm -rf /"}',
                 '{"type":"key","key":"Enter","mods":[]}',
                 '{"type":"mouse","kind":"down","x":0.5,"y":0.5,"button":0}',
                 '{"type":"seen","n":"%d"}' % n, '{"type":"seen","n":true}', '{"type":"seen","n":%d}' % (n + 1),
                 "not json", "[1,2]", '{"type":"seen","n":%d,"pad":"%s"}' % (n, "x" * 5000)):
        ws.send(text)
    ws.send(data=b"\x00binary input")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ws._out.get(), 0.2)  # no picture before a right "seen"
    ws.send('{"type":"seen","n":%d}' % n)
    while not isinstance(got := await ws.item(), bytes):
        pass
    assert got[4:] == JPEG + b"2"
    assert helper.stdin.written == []
    assert _docker_starts(rig) == _docker_starts(rig)[:1], "nothing was started by the client"
    await ws.leave()


# ── the chat goes away while watched ───────────────────────────────────


async def test_a_chat_that_cannot_be_seen_any_more_closes_the_screen(rig, monkeypatch):
    await _on(rig)
    gone = asyncio.Event()
    looked = asyncio.Event()

    async def access(user, chat_id, place_id):
        looked.set()
        return "chat_gone" if gone.is_set() else None

    monkeypatch.setattr(chat_computer, "SCREEN_ACCESS_S", 0.05)
    monkeypatch.setattr(chat_computer, "_still_sees", access)
    ws = await _watch(rig)
    helper = await rig.spawner.nth(0)
    await asyncio.wait_for(looked.wait(), WAIT)
    gone.set()
    while not isinstance(got := await ws.item(), tuple):
        pass
    assert got[1:] == (4404, "chat_gone")
    await asyncio.wait_for(ws.task, WAIT)
    for _ in range(100):  # the watcher has left: its helper ends
        if helper.returncode is not None:
            break
        await asyncio.sleep(0.01)
    assert helper.returncode is not None


async def test_switched_off_while_watched_says_so_and_not_that_the_chat_is_gone(rig, monkeypatch):
    ws = await _watch(rig)
    await ws.state("off")
    monkeypatch.setattr(chat_computer.chat_record, "enabled", lambda: False)
    chat = await chat_computer._still_sees(rig.user, str(rig.chat.id), rig.place)
    assert chat == "chat_record_disabled"
    await ws.leave()


async def test_a_chat_archived_while_watched_says_so(rig, monkeypatch):
    async def access(user, chat_id, place_id):
        return "chat_archived"

    monkeypatch.setattr(chat_computer, "SCREEN_ACCESS_S", 0.05)
    monkeypatch.setattr(chat_computer, "_still_sees", access)
    ws = await _watch(rig)
    while True:
        got = await ws.item()
        assert isinstance(got, dict), got
        if got.get("reason") == "chat_archived":
            break
    assert got["screen"] == "off"
    assert (await ws.item())[:2] == ("closed", 1000)


async def test_an_access_look_that_fails_closes_with_a_code_the_view_retries(rig, monkeypatch, caplog):
    async def access(user, chat_id, place_id):
        raise ConnectionError("no database: secret-dsn")

    monkeypatch.setattr(chat_computer, "SCREEN_ACCESS_S", 0.05)
    monkeypatch.setattr(chat_computer, "_still_sees", access)
    ws = await _watch(rig)
    while not isinstance(got := await ws.item(), tuple):
        pass
    assert got[1] == 1011
    assert "chat_screen_failed" in caplog.text and "ConnectionError" in caplog.text
    assert "secret-dsn" not in caplog.text


# ── backend shutdown ───────────────────────────────────────────────────


async def test_backend_shutdown_closes_every_screen(rig):
    await _on(rig)
    ws = await _watch(rig)
    helper = await rig.spawner.nth(0)
    await rig.hub.shutdown()
    while not isinstance(got := await ws.item(), tuple):
        pass
    assert got[1] == 1001
    assert helper.returncode is not None and rig.spawner.alive() == []
