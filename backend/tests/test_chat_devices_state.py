"""The state document's ``devices`` view and the chat list's waiting line
(docs/specs/chat-devices.md, "In the chat's state document"). Rows are put
into the device tables directly."""
from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sa_event

from app import database
from app.config import settings
from app.models.chat_device import DeviceRun, DeviceVisit
from app.models.chat_record import Chat
from app.models.host import Host
from app.services.chat_core import glance, read, state
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_chat_core_write import _db


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr(settings, "chat_devices", True)
    monkeypatch.setattr(database, "async_session_maker", _db)


def _idle() -> dict:
    return state.merge([("s", state.empty())])


async def _chat(*, title: str = "t") -> Chat:
    async with _db() as s:
        chat = Chat(title=title, harness="omp", state=_idle(), state_rev=7, next_rev=8, next_seq=1,
                    pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
        return chat


async def _host(slug: str = "pc") -> Host:
    async with _db() as s:
        host = Host(slug=slug, display_name=slug.upper(), kind="local", ui_order=0)
        s.add(host)
        await s.commit()
        return host


async def _ask(chat: Chat, host: Host, **more) -> DeviceVisit:
    now = utcnow()
    visit = DeviceVisit(
        id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, state="asked",
        wants=more.pop("wants", "access"), why=more.pop("why", "read the log"),
        command=more.pop("command", "Get-EventLog System"), asked_at=now,
        ask_until=now + timedelta(hours=24), **more,
    )
    async with _db() as s:
        s.add(visit)
        await s.commit()
    return visit


async def _open(chat: Chat, host: Host, *, minutes: int = 60, **more) -> DeviceVisit:
    now = utcnow()
    visit = DeviceVisit(
        id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, state="open",
        wants=more.pop("wants", "access"), span="hour", opened_at=now,
        until=now + timedelta(minutes=minutes), **more,
    )
    async with _db() as s:
        s.add(visit)
        await s.commit()
    return visit


def _spy_device_queries() -> tuple[list[str], object]:
    seen: list[str] = []

    def spy(_conn, _cursor, statement, *_args):
        if "device_" in statement.lower():
            seen.append(statement)

    sa_event.listen(test_engine.sync_engine, "before_cursor_execute", spy)
    return seen, spy


def _stop(spy) -> None:
    sa_event.remove(test_engine.sync_engine, "before_cursor_execute", spy)


async def _doc(chat: Chat) -> dict:
    async with _db() as s:
        return await read.state_of(s, await s.get(Chat, chat.id), None)


# ── The state document's devices ─────────────────────────────────────────


async def test_an_ask_outlives_the_end_of_a_turn_and_a_reload():
    chat, host = await _chat(), await _host()
    ask = await _ask(chat, host, why="see <redacted>", command="mc device run pc --why x")
    doc = await _doc(chat)
    assert doc["rev"] == 7
    assert doc["devices"] == [{
        "id": str(host.id), "name": "pc", "visit": str(ask.id), "from": None, "until": None,
        "ending": None,
        "ask": {"visit": str(ask.id), "wants": "access", "why": "see <redacted>",
                "command": "mc device run pc --why x", "at": ask.asked_at.isoformat()},
    }]
    # A fresh session reads the same rows: a reload keeps the ask.
    async with _db() as s:
        fresh = await s.get(Chat, chat.id)
        again = await read.state_of(s, fresh, None)
    assert again["devices"][0]["ask"]["visit"] == str(ask.id)


async def test_an_ask_of_another_chat_never_shows_up():
    one, two = await _chat(), await _chat()
    host = await _host()
    mine = await _ask(one, host)
    await _ask(two, host, wants="more")
    await _open(two, await _host("other"))  # a device only the other chat has
    doc = await _doc(one)
    assert [(d["name"], d["visit"]) for d in doc["devices"]] == [("pc", str(mine.id))]
    assert doc["devices"][0]["ask"]["wants"] == "access"
    assert "devices" not in await _doc(await _chat())


async def test_after_no_the_device_is_gone():
    chat, host = await _chat(), await _host()
    visit = await _ask(chat, host)
    assert "devices" in await _doc(chat)
    visit.state, visit.ended_at = "declined", utcnow()
    async with _db() as s:
        s.add(visit)
        await s.commit()
    assert "devices" not in await _doc(chat)


async def test_a_window_whose_time_is_over_is_not_shown_as_open():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host, minutes=60)
    async with _db() as s:
        visit.until = utcnow() - timedelta(minutes=1)
        s.add(visit)
        await s.commit()
    assert "devices" not in await _doc(chat)


async def test_a_command_in_an_open_window_is_no_ending():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host)
    run = DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600, state="running",
                    holds=True, holds_until=utcnow() + timedelta(minutes=11), started_at=utcnow())
    async with _db() as s:
        s.add(run)
        await s.commit()
    doc = await _doc(chat)
    assert doc["devices"] == [{
        "id": str(host.id), "name": "pc", "visit": str(visit.id),
        "from": visit.opened_at.isoformat(), "until": visit.until.isoformat(),
        "ending": None, "ask": None,
    }]


async def test_an_unknown_end_stays_after_the_window_ended():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host)
    async with _db() as s:
        visit.state, visit.ended_at, visit.ended_why = "ended", utcnow(), "person"
        s.add(visit)
        run = DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600, state="unknown",
                        holds=True, holds_until=utcnow() + timedelta(minutes=11), started_at=utcnow())
        s.add(run)
        await s.commit()
    doc = await _doc(chat)
    assert doc["devices"][0]["ending"] == "unsure"
    # The device is free again (proven, its time over, or the person settled
    # it). The run keeps its word for good; the chat must not show it for good.
    async with _db() as s:
        run.holds = False
        s.add(run)
        await s.commit()
    assert "devices" not in await _doc(chat)


async def test_a_broken_connection_in_an_open_window_takes_no_access_away():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host)
    async with _db() as s:
        s.add(DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600, state="unknown",
                        holds=True, holds_until=utcnow() + timedelta(minutes=11), started_at=utcnow()))
        await s.commit()
    (entry,) = (await _doc(chat))["devices"]
    assert entry["ending"] is None and entry["until"] == visit.until.isoformat()


async def test_an_old_unknown_run_says_nothing_about_a_new_window():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host)
    async with _db() as s:
        for _ in range(3):
            s.add(DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600, state="unknown",
                            holds=False, holds_until=utcnow(), started_at=utcnow()))
        await s.commit()
    (entry,) = (await _doc(chat))["devices"]
    assert entry["ending"] is None


async def test_switch_off_makes_no_query_and_no_field(monkeypatch):
    chat, host = await _chat(), await _host()
    await _ask(chat, host)
    monkeypatch.setattr(settings, "chat_devices", False)
    seen, spy = _spy_device_queries()
    try:
        doc = await _doc(chat)
    finally:
        _stop(spy)
    assert "devices" not in doc
    assert seen == []


async def test_switch_on_reads_the_devices_in_one_query():
    chat, host = await _chat(), await _host()
    await _ask(chat, host)
    seen, spy = _spy_device_queries()
    try:
        doc = await _doc(chat)
    finally:
        _stop(spy)
    assert len(seen) == 1
    assert doc["devices"][0]["ask"]["visit"]


# ── The chat list ────────────────────────────────────────────────────────


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role="admin")


async def _live() -> list[dict]:
    async with _db() as s:
        return await glance.overview(s, _admin())


async def test_the_chat_list_shows_a_chat_with_an_ask_and_no_turn():
    chat, host = await _chat(), await _host()
    ask = await _ask(chat, host)
    rows = await _live()
    assert len(rows) == 1
    row = rows[0]
    assert row["chatId"] == str(chat.id)
    assert (row["waiting"], row["working"], row["step"]) == (True, False, None)
    assert row["waitingSince"] == ask.asked_at.isoformat()


async def test_the_chat_list_reads_all_open_asks_in_one_query():
    one, two = await _chat(), await _chat()
    host = await _host()
    await _ask(one, host)
    await _ask(two, host, wants="more")
    seen, spy = _spy_device_queries()
    try:
        rows = await _live()
    finally:
        _stop(spy)
    assert len(seen) == 1
    assert {r["chatId"] for r in rows} == {str(one.id), str(two.id)}


async def test_it_waits_since_the_earliest_of_its_questions():
    chat = await _chat()
    early, late = utcnow() - timedelta(hours=3), utcnow() - timedelta(hours=1)
    for slug, at in (("pc1", late), ("pc2", early), ("pc3", late)):
        visit = await _ask(chat, await _host(slug))
        async with _db() as s:
            visit.asked_at = at
            s.add(visit)
            await s.commit()
    (row,) = await _live()
    assert row["waitingSince"] == early.isoformat()
    # By the time, not by the text: 09:30+02:00 is before 08:00+00:00.
    asked = {"requests": [{"at": "2027-01-01T09:30:00+02:00"}]}
    assert glance._since(asked, "2027-01-01T08:00:00+00:00") == "2027-01-01T09:30:00+02:00"


async def test_the_chat_leaves_the_list_after_no():
    chat, host = await _chat(), await _host()
    visit = await _ask(chat, host)
    assert len(await _live()) == 1
    visit.state, visit.ended_at = "declined", utcnow()
    async with _db() as s:
        s.add(visit)
        await s.commit()
    assert await _live() == []


async def test_switch_off_lists_no_ask_chat(monkeypatch):
    chat, host = await _chat(), await _host()
    await _ask(chat, host)
    monkeypatch.setattr(settings, "chat_devices", False)
    seen, spy = _spy_device_queries()
    try:
        rows = await _live()
    finally:
        _stop(spy)
    assert rows == [] and seen == []


# ── A change moves the revision and wakes the chat ───────────────────────


async def test_a_change_moves_the_state_rev_and_wakes_the_chat(monkeypatch):
    from app.services import chat_devices_state
    from app.services.chat_core import signal

    chat, host = await _chat(), await _host()
    sent: list[set] = []

    async def record(ids):
        sent.append(ids)

    monkeypatch.setattr(signal, "_publish", record)
    async with _db() as s:
        s.add(DeviceVisit(
            id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, state="asked",
            wants="access", asked_at=utcnow(), ask_until=utcnow() + timedelta(hours=24)))
        await chat_devices_state.changed(s, chat.id)
        await s.commit()
        await __import__("asyncio").sleep(0)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
    assert row.state_rev == 8 and row.next_rev == 9
    assert sent == [{chat.id}]


# ── Expiry edges and the measurement ─────────────────────────────────────


async def test_an_expired_ask_is_no_open_ask():
    chat, host = await _chat(), await _host()
    visit = await _ask(chat, host)
    async with _db() as s:
        visit.ask_until = utcnow() - timedelta(minutes=1)
        s.add(visit)
        await s.commit()
    assert "devices" not in await _doc(chat)
    assert await _live() == []


async def test_a_window_with_a_running_command_stays_until_its_end():
    chat, host = await _chat(), await _host()
    visit = await _open(chat, host, minutes=-1)
    run = DeviceRun(id=uuid.uuid4(), visit_id=visit.id, host_id=host.id, limit_s=600, state="running",
                    holds=True, holds_until=utcnow() + timedelta(minutes=11), started_at=utcnow())
    async with _db() as s:
        s.add(run)
        await s.commit()
    doc = await _doc(chat)
    entry = doc["devices"][0]
    assert entry["visit"] == str(visit.id) and entry["ending"] == "running"
    assert entry["until"] == visit.until.isoformat()


async def test_an_ask_for_more_time_sits_beside_the_open_window():
    chat, host = await _chat(), await _host()
    window = await _open(chat, host)
    ask = DeviceVisit(
        id=uuid.uuid4(), host_id=host.id, host_name=host.slug, chat_id=chat.id, state="asked",
        wants="more", why="need more", command="dir", asked_at=utcnow(), ask_until=utcnow() + timedelta(hours=24))
    async with _db() as s:
        s.add(ask)
        await s.commit()
    entry = (await _doc(chat))["devices"][0]
    assert entry["visit"] == str(window.id) and entry["ask"]["visit"] == str(ask.id)
    assert entry["ask"]["wants"] == "more"


async def test_a_chat_with_no_state_yet_still_waits_for_its_ask():
    chat, host = await _chat(), await _host()
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.state = None
        row.state_rev = None
        s.add(row)
        await s.commit()
    await _ask(chat, host)
    rows = await _live()
    assert len(rows) == 1 and rows[0]["waiting"] is True and rows[0]["chatId"] == str(chat.id)


async def test_two_devices_still_take_one_query():
    chat = await _chat()
    one, two = await _host("pc1"), await _host("pc2")
    await _ask(chat, one)
    await _open(chat, two)
    seen, spy = _spy_device_queries()
    try:
        doc = await _doc(chat)
    finally:
        _stop(spy)
    assert len(seen) == 1 and len(doc["devices"]) == 2
