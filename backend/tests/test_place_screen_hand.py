"""ADR-122 §5: a person takes over the browser of a place, in the screen
keeper (``docker/omp-bridge/place_screen_keeper.py``, :class:`Hand`).

The keeper runs against the stand-in browser of ``test_place_screen_keeper``;
the agent door and the control socket run for real on loopback and in a short
temp folder.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile

import pytest

from app.routers import chat_computer

from tests.test_place_screen_keeper import (
    BRIDGE,
    WAIT,
    FakeBrowser,
    _agent,
    _free_port,
    _http,
    _list_targets,
    _ws_connect,
    keeper_mod,
)

MARKER = "Zebrafink-Grün-7731"  # lang-de-ok


class Screen:
    """The screen as the hand sees it: ``ensure`` starts it, or says why not."""

    def __init__(self, keeper, fails: bool = False) -> None:
        self.keeper, self.fails, self.started = keeper, fails, 0

    async def ensure(self):
        self.started += 1
        if self.fails:
            raise keeper_mod.CdpError("browser_failed")
        self.keeper.screen = "live"

    async def stop(self):
        self.keeper.set_screen("off")


class FakeX:
    """The keeper's X input child as the hand sees it: every act in order.
    ``popups``: how many menus or popup windows are open now."""

    def __init__(self) -> None:
        self.acts: list[dict] = []
        self.popups = 0

    async def ask(self, req: dict) -> dict:
        self.acts.append(req)
        if req["op"] == "popups":
            return {"n": self.popups}
        if req["op"] == "key" and req["sym"] == "Escape" and not req["down"]:
            self.popups = max(0, self.popups - 1)
        return {"ok": True}

    async def end(self) -> None:
        self.acts.append({"op": "end"})

    def did(self) -> list[dict]:
        """What the person did on the display: not the questions, not the let-go."""
        return [a for a in self.acts if a["op"] not in ("popups", "release", "forget")]


class Rig:
    def __init__(self, keeper, fake, door, port, control, path) -> None:
        self.keeper, self.fake, self.door, self.port, self.control, self.path = keeper, fake, door, port, control, path
        self.reader = self.writer = None
        self.x: FakeX = control.hand.x

    async def ask(self, req: dict) -> dict:
        if self.writer is None:
            self.reader, self.writer = await asyncio.open_unix_connection(self.path)
        self.writer.write(json.dumps(req).encode() + b"\n")
        return json.loads(await asyncio.wait_for(self.reader.readline(), WAIT))

    async def put(self, event: dict) -> dict:
        """As MC sends it: with the number of the take it belongs to."""
        return await self.ask({"op": "input", "event": event, "take": self.control.hand.takes})

    def sent(self, method: str) -> list[dict]:
        return [m for m in self.fake.seen if m["method"] == method]

    def inputs(self) -> list[dict]:
        """Everything that reached the browser or the display as input."""
        cdp = [m for m in self.fake.seen if m["method"].startswith("Input.") or m["method"] == "Page.handleJavaScriptDialog"]
        return cdp + self.x.did()


async def _rig(*, fake_class=FakeBrowser, fails: bool = False, hold_s: float | None = None) -> Rig:
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = fake_class(keeper)
    keeper.screen = "live"
    fake.open_tab("https://example.org/form")
    await asyncio.sleep(0.01)
    port = _free_port()
    screen = Screen(keeper, fails)
    door = keeper_mod.Door(keeper, screen.ensure, port=port)
    await door.open()
    folder = tempfile.mkdtemp(prefix="ph", dir="/tmp")
    path = os.path.join(folder, "c.sock")
    control = keeper_mod.Control(keeper, screen, door, path)
    control.hand.x = FakeX()
    keeper.display = 1
    if hold_s is not None:
        control.hand.hold_s = hold_s
    await control.open()
    return Rig(keeper, fake, door, port, control, path)


@pytest.fixture
async def rig():
    r = await _rig()
    yield r
    await _end(r)


async def _end(r: Rig) -> None:
    if r.writer is not None:
        r.writer.close()
    r.control.server.close()
    if r.keeper.door_open:
        with contextlib.suppress(keeper_mod.CdpError):
            await r.door.cut()
    os.unlink(r.path)
    os.rmdir(os.path.dirname(r.path))


# ── take ────────────────────────────────────────────────────────────────


async def test_take_cuts_the_agent_and_only_then_gives_control(rig):
    a = await _agent(rig.keeper)
    state = await rig.ask({"op": "take"})
    assert state["type"] == "state" and state["control"] == "person" and state["door"] == "closed"
    assert not a.client.sessions and not [c for c in rig.keeper.clients if c.kind == "agent"]
    assert a.client.refusing, "it stays open a while to hear why"
    got = await _http(rig.port, f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{rig.port}\r\n\r\n".encode())
    assert got.startswith(b"HTTP/1.1 503") and b"person_has_control" in got


async def test_input_before_the_take_never_reaches_the_browser(rig):
    """Sabotage 1: input before the cut is confirmed."""
    assert await rig.put({"type": "text", "text": MARKER}) == {"type": "error", "reason": "not_in_control"}
    assert await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 1}) \
        == {"type": "error", "reason": "not_in_control"}
    assert rig.inputs() == []


class NoDetach(FakeBrowser):
    """Never answers a detach: the cut cannot be confirmed."""

    def receive(self, raw: bytes) -> None:
        msg = json.loads(raw)
        if msg["method"] == "Target.detachFromTarget":
            self.seen.append(msg)
            return
        super().receive(raw)


async def test_a_cut_that_is_not_confirmed_gives_nothing_and_the_door_opens_again(monkeypatch):
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.2)
    r = await _rig(fake_class=NoDetach)
    try:
        await _agent(r.keeper)
        assert await r.ask({"op": "take"}) == {"type": "error", "reason": "cut_unconfirmed"}
        assert r.keeper.person is False and r.keeper.door_state() == "open"
        assert await r.put({"type": "text", "text": MARKER}) == {"type": "error", "reason": "not_in_control"}
        assert r.inputs() == []
    finally:
        await _end(r)


async def test_the_keeper_itself_refuses_input_once_the_door_is_open_again(rig):
    """Sabotage 3: the door open after take. The keeper checks at each event,
    whatever MC believes."""
    assert (await rig.ask({"op": "take"}))["control"] == "person"
    rig.keeper.door_open = True  # opened behind the hand's back
    assert await rig.put({"type": "text", "text": MARKER}) == {"type": "error", "reason": "not_in_control"}
    rig.keeper.door_open, rig.keeper.cut_failed = False, True
    assert await rig.put({"type": "text", "text": MARKER}) == {"type": "error", "reason": "not_in_control"}
    assert rig.inputs() == []


async def test_opening_the_door_ends_the_persons_control(rig):
    await rig.ask({"op": "take"})
    assert (await rig.ask({"op": "door", "open": True}))["door"] == "open"
    assert rig.keeper.person is False
    assert await rig.put({"type": "key", "key": "Enter", "mods": []}) == {"type": "error", "reason": "not_in_control"}


async def test_take_with_no_browser_starts_it_and_says_why_if_it_cannot():
    r = await _rig(fails=True)
    try:
        assert await r.ask({"op": "take"}) == {"type": "error", "reason": "no_browser"}
        assert r.control.screen.started == 1 and r.keeper.door_state() == "open" and not r.keeper.person
    finally:
        await _end(r)


async def test_a_taken_door_cannot_be_taken_over(rig):
    rig.keeper.door_taken = True
    assert await rig.ask({"op": "take"}) == {"type": "error", "reason": "door_taken"}
    assert rig.keeper.person is False
    rig.keeper.door_taken = False


async def test_a_call_of_the_agent_that_waits_hears_why_it_ends(rig):
    a = await _agent(rig.keeper)
    real = rig.fake.receive

    def slow(raw: bytes) -> None:
        msg = json.loads(raw)
        if msg["method"] == "Runtime.evaluate":
            rig.fake.seen.append(msg)
            return  # never answered
        real(raw)

    rig.keeper.transport = slow
    rig.keeper.from_client(a.client, {"id": 9, "method": "Runtime.evaluate", "params": {"expression": "1"}})
    await asyncio.sleep(0.02)
    assert a.client.in_flight == 1
    rig.keeper.transport = real
    await rig.ask({"op": "take"})
    answer = await a.answer(9)
    assert "person_has_control" in answer["error"]["message"]
    assert a.client.in_flight == 0, "answered: no longer counted against its limit"


# ── input ───────────────────────────────────────────────────────────────


async def test_shares_of_the_picture_are_display_pixels_and_reach_the_bars(rig):
    """The picture is the whole display (1280 x 800): tabs, address bar and
    the browser's own dialogs are in it, so a click there must reach them."""
    await rig.ask({"op": "take"})
    assert await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 2}) \
        == {"type": "input", "ok": True}
    assert rig.x.did() == [{"op": "move", "x": 640, "y": 400}, {"op": "button", "button": 1, "down": True}]
    await rig.put({"type": "mouse", "kind": "move", "x": 1.0, "y": 1.0})
    await rig.put({"type": "mouse", "kind": "up", "x": 1.0, "y": 1.0, "button": "left", "clicks": 1})
    assert rig.x.did()[2:] == [{"op": "move", "x": 1279, "y": 799}, {"op": "move", "x": 1279, "y": 799},
                               {"op": "button", "button": 1, "down": False}], "a drag, clamped to the display"
    rig.x.acts.clear()
    await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.05, "button": "right", "clicks": 1})
    assert rig.x.did() == [{"op": "move", "x": 640, "y": 40}, {"op": "button", "button": 3, "down": True}], \
        "the address bar, with the right button"
    assert not rig.sent("Input.dispatchMouseEvent"), "nothing over CDP"


@pytest.fixture(params=[(0, 240, 5, 5), (0, -60, 4, 1), (-120, 0, 6, 2), (100, 0, 7, 2), (0, 10, 5, 1), (0, 2000, 5, 40)],
                ids=lambda c: f"dx{c[0]}-dy{c[1]}")
def wheel_case(request):
    return request.param


async def test_the_wheel_turns_in_notches_of_the_display(rig, wheel_case):
    dx, dy, button, notches = wheel_case
    await rig.ask({"op": "take"})
    await rig.put({"type": "mouse", "kind": "wheel", "x": 0.25, "y": 0.75, "dx": dx, "dy": dy})
    assert rig.x.did() == [{"op": "move", "x": 320, "y": 600}, {"op": "wheel", "button": button, "n": notches}]


def typed(rig) -> list[str]:
    return [a["text"] for a in rig.x.did() if a["op"] == "text"]


@pytest.fixture(params=["page_field", "address_bar", "dialog", "menu"])
def focus_on(request):
    return request.param


async def test_text_goes_through_the_display_wherever_the_focus_is(rig, focus_on):
    """One way for all: X key events, where the person sees the focus. Not
    into the page over CDP: in a place the page said it had the focus while
    the address bar had it, and the address went into the page's field."""
    await rig.ask({"op": "take"})
    if focus_on == "dialog":
        rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": rig.keeper.watch[rig.keeper.front],
                        "params": {"type": "prompt", "message": "Name?"}})
        await asyncio.sleep(0.02)
    elif focus_on == "menu":
        rig.x.popups = 1
    text = "Grüße aus Zürich 🦊 " + MARKER  # lang-de-ok
    assert await rig.put({"type": "text", "text": text}) == {"type": "input", "ok": True}
    assert typed(rig) == [text]
    assert not rig.sent("Input.insertText") and not rig.sent("Runtime.evaluate")
    assert (await rig.put({"type": "text", "text": "x" * 4001}))["reason"] == "bad_input"
    assert (await rig.put({"type": "text", "text": ""}))["reason"] == "bad_input"


async def test_long_text_goes_in_pieces(rig):
    await rig.ask({"op": "take"})
    text = "ä" * (keeper_mod.TEXT_PIECE * 2 + 5)  # lang-de-ok
    await rig.put({"type": "text", "text": text})
    assert [len(t) for t in typed(rig)] == [keeper_mod.TEXT_PIECE, keeper_mod.TEXT_PIECE, 5]
    assert "".join(typed(rig)) == text


@pytest.fixture(params=["an_earlier_take", "no_take", "a_later_take", "not_a_number"])
def stale_take(request):
    return request.param


async def test_a_line_of_another_take_never_types(rig, stale_take):
    """Person A's text, still on its way after A's done and B's take, must
    not type into B's control: each line carries the number of its take."""
    a = (await rig.ask({"op": "take"}))["take"]
    await rig.ask({"op": "done"})
    b = (await rig.ask({"op": "take"}))["take"]
    assert b == a + 1
    req: dict = {"op": "input", "event": {"type": "text", "text": "A"}}
    if stale_take != "no_take":
        req["take"] = {"an_earlier_take": a, "a_later_take": b + 1, "not_a_number": str(b)}[stale_take]
    assert await rig.ask(req) == {"type": "error", "reason": "not_in_control"}
    assert typed(rig) == []
    assert await rig.ask({**req, "take": b}) == {"type": "input", "ok": True}
    assert typed(rig) == ["A"]


async def test_text_stops_at_once_when_control_ends(rig):
    await rig.ask({"op": "take"})
    real = rig.x.ask
    calls = 0

    async def slow(req):
        nonlocal calls
        if req["op"] == "text":
            calls += 1
            if calls == 2:
                rig.keeper.person = False  # done came in between
        return await real(req)

    rig.x.ask = slow
    await rig.put({"type": "text", "text": "a" * (keeper_mod.TEXT_PIECE * 3)})
    assert len(typed(rig)) == 2


@pytest.fixture(params=[
    ("Enter", [], ["Return"]),
    ("Tab", ["shift"], ["Shift_L", "Tab"]),
    ("ArrowLeft", [], ["Left"]),
    ("PageDown", [], ["Next"]),
    ("a", ["ctrl"], ["Control_L", "a"]),
    ("z", ["shift", "ctrl"], ["Control_L", "Shift_L", "z"]),
    ("ArrowRight", ["ctrl", "shift"], ["Control_L", "Shift_L", "Right"]),
], ids=lambda c: "+".join([*c[1], c[0]]))
def key_case(request):
    return request.param


async def test_each_key_of_the_list_is_pressed_and_let_go_on_the_display(rig, key_case):
    key, mods, syms = key_case
    await rig.ask({"op": "take"})
    assert await rig.put({"type": "key", "key": key, "mods": mods}) == {"type": "input", "ok": True}
    downs = [{"op": "key", "sym": s, "down": True} for s in syms]
    ups = [{"op": "key", "sym": s, "down": False} for s in reversed(syms)]
    assert rig.x.did() == downs + ups
    assert not rig.sent("Input.dispatchKeyEvent")


@pytest.fixture(params=[
    {"type": "key", "key": "a", "mods": []},  # a letter is text
    {"type": "key", "key": "q", "mods": ["ctrl"]},
    {"type": "key", "key": "F5", "mods": []},
    {"type": "key", "key": "Enter", "mods": ["alt"]},
    {"type": "key", "key": "Enter", "mods": ["ctrl", "ctrl"]},
    {"type": "mouse", "kind": "down", "x": 1.5, "y": 0.5, "button": "left", "clicks": 1},
    {"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 4},
    {"type": "mouse", "kind": "wheel", "x": 0.5, "y": 0.5, "dx": 0, "dy": 2001},
    {"type": "mouse", "kind": "drag", "x": 0.5, "y": 0.5},
    {"type": "paste", "text": "x"},
], ids=lambda e: json.dumps(e, sort_keys=True)[:60])
def wrong_input(request):
    return request.param


#: Shortcuts of the browser that open what a person must not reach (the
#: inspector, the task manager, clearing data, tabs and windows), and every
#: other combination outside the table.
@pytest.fixture(params=[("c", ["ctrl", "shift"]), ("Escape", ["shift"]), ("Delete", ["ctrl", "shift"]),
                        ("v", ["ctrl", "shift"]), ("Escape", ["ctrl"]), ("PageUp", ["ctrl"]),
                        ("PageDown", ["ctrl", "shift"]), ("Backspace", ["shift"]), ("Enter", ["ctrl", "shift"]),
                        ("a", ["ctrl", "shift"]), ("x", ["shift"]), ("z", [])],
                ids=lambda c: "+".join([*c[1], c[0]]))
def forbidden_shortcut(request):
    return request.param


async def test_a_shortcut_outside_the_table_is_refused_by_the_keeper_and_dropped_by_mc(rig, forbidden_shortcut):
    key, mods = forbidden_shortcut
    event = {"type": "key", "key": key, "mods": mods}
    await rig.ask({"op": "take"})
    assert await rig.put(event) == {"type": "error", "reason": "bad_input"}
    assert rig.inputs() == []
    assert chat_computer._client_message(json.dumps(event)) is None


def _table() -> set:
    named = ["Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
             "Home", "End", "PageUp", "PageDown"]
    arrows = ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"]
    return ({(k, ()) for k in named} | {(k, ("ctrl",)) for k in "acvxz"} | {("z", ("ctrl", "shift"))}
            | {(k, ("shift",)) for k in ["Tab", "Enter", *arrows, "Home", "End", "PageUp", "PageDown"]}
            | {(k, ("ctrl",)) for k in [*arrows, "Home", "End", "Backspace", "Delete", "Enter", "Tab"]}
            | {(k, ("ctrl", "shift")) for k in [*arrows, "Home", "End", "Tab"]})


def test_the_keeper_and_mc_allow_the_same_keys_exactly():
    assert set(keeper_mod.KEY_COMBOS) == _table()
    assert set(chat_computer.SCREEN_KEY_COMBOS) == _table()
    for key, mods in _table():
        for order in (list(mods), list(reversed(mods))):
            event = {"type": "key", "key": key, "mods": order}
            assert keeper_mod.checked_input(event) == chat_computer._client_message(json.dumps(event))


_TEMPLATES = [
    {"type": "mouse", "kind": "move", "x": 0.5, "y": 0.5},
    {"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 1},
    {"type": "mouse", "kind": "wheel", "x": 0.5, "y": 0.5, "dx": 0, "dy": 10},
    {"type": "text", "text": "abc"},
    {"type": "key", "key": "Tab", "mods": ["shift"]},
    {"type": "seen", "n": 3},
]
#: Every JSON type, and the values that broke a check: an integer too big
#: for a float, unhashable ones, a lone surrogate.
_ODD = [None, True, False, 0, -1, 10 ** 400, -(10 ** 400), 1.5, float("nan"), float("inf"), "", "x", "\ud800",
        [], ["ctrl"], [["ctrl"]], [{"a": 1}], {}, {"a": 1}]


@pytest.fixture(params=[(i, field) for i, t in enumerate(_TEMPLATES) for field in t],
                ids=lambda c: f"{_TEMPLATES[c[0]]['type']}-{c[1]}")
def odd_field(request):
    return request.param


def test_any_value_in_any_field_is_dropped_or_refused_never_a_crash(odd_field):
    """MC drops what is not interface A (None), the keeper refuses it
    (bad_input); neither may raise, or the socket would end."""
    i, field = odd_field
    for value in [*_ODD, "missing"]:
        event = dict(_TEMPLATES[i])
        if value == "missing":
            del event[field]
        else:
            event[field] = value
        got = chat_computer._client_message(json.dumps(event))
        assert got is None or isinstance(got, dict)
        if event.get("type") == "seen":
            continue
        try:
            keeper_mod.checked_input(event)
        except keeper_mod.CdpError as exc:
            assert str(exc) == "bad_input"


def test_text_that_is_no_unicode_is_dropped_not_sent():
    """A lone surrogate cannot be written as UTF-8: it was refused later as
    no_browser; now MC drops it and the keeper refuses it."""
    event = {"type": "text", "text": "a\ud800b"}
    assert chat_computer._client_message(json.dumps(event)) is None
    with pytest.raises(keeper_mod.CdpError):
        keeper_mod.checked_input(event)


async def test_input_outside_the_interface_is_refused_and_never_sent(rig, wrong_input):
    await rig.ask({"op": "take"})
    assert await rig.put(wrong_input) == {"type": "error", "reason": "bad_input"}
    assert rig.inputs() == []


async def test_input_keeps_its_order(rig):
    await rig.ask({"op": "take"})
    r, w = await asyncio.open_unix_connection(rig.path)
    events = [{"type": "mouse", "kind": "move", "x": 0.2, "y": 0.5},
              {"type": "mouse", "kind": "down", "x": 0.2, "y": 0.5, "button": "left", "clicks": 1},
              {"type": "mouse", "kind": "up", "x": 0.2, "y": 0.5, "button": "left", "clicks": 1},
              {"type": "text", "text": "eins"}, {"type": "key", "key": "Tab", "mods": []},
              {"type": "text", "text": "zwei"}, {"type": "key", "key": "Enter", "mods": []}]
    order: list = []
    real_x = rig.x.ask

    async def note_x(req):
        if req["op"] != "popups":
            order.append(req["op"] + ":" + str(req.get("sym", req.get("button", req.get("text", "")))))
        return await real_x(req)

    rig.x.ask = note_x
    n = rig.control.hand.takes
    w.write(b"".join(json.dumps({"op": "input", "event": e, "take": n}).encode() + b"\n" for e in events))  # all at once
    for _ in events:
        assert json.loads(await asyncio.wait_for(r.readline(), WAIT)) == {"type": "input", "ok": True}
    w.close()
    assert order == ["move:", "move:", "button:1", "move:", "button:1", "text:eins", "key:Tab", "key:Tab",
                     "text:zwei", "key:Return", "key:Return"]


async def test_the_keeper_watches_every_tab_for_dialogs_from_the_start(rig):
    """Measured in a place: Chromium gives a dialog only to the sessions that
    had Page enabled when it opened. When those go (the cut), it hands the
    dialog to its own window, which CDP input cannot reach, and a new
    session's Page.enable waits behind it. So the keeper watches each tab
    itself, before anybody needs it."""
    tab = rig.keeper.front
    watch = rig.keeper.watch[tab]
    assert {"method": "Page.enable", "sessionId": watch} in [
        {"method": m["method"], "sessionId": m.get("sessionId")} for m in rig.fake.seen]
    later = rig.fake.open_tab("https://example.org/next")
    await asyncio.sleep(0.05)
    assert later in rig.keeper.watch and rig.keeper.watch[later] != watch
    rig.fake.tabs.pop(later)
    rig.fake._emit({"method": "Target.targetDestroyed", "params": {"targetId": later}})
    await asyncio.sleep(0.02)
    assert later not in rig.keeper.watch


async def test_a_dialog_the_agent_left_open_is_answered_on_the_display(rig):
    """Chromium draws it in its own window (measured): a click on its button,
    or Enter, reaches it through the display like any other. Nothing goes
    around it over CDP any more."""
    a = await _agent(rig.keeper)
    watch = rig.keeper.watch[rig.keeper.front]
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": watch,
                    "params": {"type": "prompt", "message": "Name?"}})
    await asyncio.sleep(0.02)
    await rig.ask({"op": "take"})
    assert not a.client.sessions
    await rig.put({"type": "text", "text": "Jürg"})  # lang-de-ok
    await rig.put({"type": "mouse", "kind": "down", "x": 0.6, "y": 0.29, "button": "left", "clicks": 1})
    await rig.put({"type": "key", "key": "Enter", "mods": []})
    assert typed(rig) == ["Jürg"]  # lang-de-ok
    assert {"op": "key", "sym": "Return", "down": True} in rig.x.did()
    assert not rig.sent("Page.handleJavaScriptDialog") and not rig.sent("Input.insertText")


# ── done, and the ends nobody chose ─────────────────────────────────────


async def test_done_shuts_input_first_and_then_opens_the_door(rig):
    await rig.ask({"op": "take"})
    await rig.put({"type": "text", "text": "a"})
    order = []
    real_open = rig.door.open

    async def open_and_note():
        order.append(("door_open", rig.keeper.person))
        await real_open()

    rig.door.open = open_and_note
    state = await rig.ask({"op": "done"})
    assert state["control"] == "agent" and state["door"] == "open"
    assert order == [("door_open", False)], "the person had no control left when the door opened"
    assert await rig.put({"type": "text", "text": MARKER}) == {"type": "error", "reason": "not_in_control"}
    reader, writer = await _ws_connect(rig.port, "/devtools/browser/x")
    writer.close()
    assert (await rig.ask({"op": "done"}))["control"] == "agent", "a second done changes nothing"


async def test_hold_renews_and_a_control_nobody_holds_ends_by_itself():
    r = await _rig(hold_s=0.3)
    try:
        await r.ask({"op": "take"})
        for _ in range(3):
            await asyncio.sleep(0.15)
            assert (await r.ask({"op": "hold"}))["control"] == "person"
        await asyncio.sleep(0.5)
        assert r.keeper.person is False and r.keeper.door_state() == "open"
        assert await r.ask({"op": "hold"}) == {"type": "error", "reason": "not_in_control"}
    finally:
        await _end(r)


async def test_a_keeper_that_starts_has_the_door_open_and_no_person():
    k = keeper_mod.Keeper()
    assert k.state()["control"] == "agent" and k.door_state() == "open"


async def test_stop_while_a_person_has_control_gives_back_first(rig):
    await rig.ask({"op": "take"})
    state = await rig.ask({"op": "stop"})
    assert state["control"] == "agent" and state["door"] == "open"


async def test_nothing_the_person_types_goes_into_the_keepers_log(rig, caplog):
    """Sabotage 5, in the keeper: every path an event takes, the good ones
    and the refused ones."""
    caplog.set_level(logging.DEBUG)
    await rig.put({"type": "text", "text": MARKER})
    await rig.ask({"op": "take"})
    await rig.put({"type": "text", "text": MARKER})
    await rig.put({"type": "text", "text": MARKER * 400})
    await rig.put({"type": "key", "key": MARKER, "mods": []})
    await rig.ask({"op": MARKER})
    await rig.put({"type": "text", "text": MARKER})
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": rig.keeper.watch[rig.keeper.front],
                    "params": {"type": "prompt"}})
    await asyncio.sleep(0.02)
    await rig.put({"type": "text", "text": MARKER})
    await rig.put({"type": "key", "key": "Enter", "mods": []})
    await rig.ask({"op": "done"})
    assert MARKER in typed(rig), "the marker did reach the display"
    assert caplog.records and MARKER not in caplog.text
    assert "Zebrafink" not in caplog.text


# ── the X input child ─────────────────────────────────────────────────


@pytest.fixture(params=[("a", 0x61), ("Ä", 0xC4), ("ß", 0xDF), ("€", 0x10020AC), ("🦊", 0x101F98A),  # lang-de-ok
                        ("\n", 0xFF0D), ("\t", 0xFF09), ("\x07", None), ("\x85", None)],
                ids=lambda c: hex(ord(c[0])))
def char_case(request):
    return request.param


def test_each_character_has_its_x_keysym(char_case):
    ch, sym = char_case
    assert keeper_mod.keysym_of(ch) == sym


_ECHO_CHILD = """
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "die":
        sys.exit(1)
    print(json.dumps({"ok": True, "display": os.environ["DISPLAY"], "auth": os.environ["XAUTHORITY"]}), flush=True)
"""


class XScreen:
    display, xauth = 4, "/run/place-screen/xauthority"


async def test_the_x_child_starts_when_needed_and_again_after_it_ended():
    """Xlib ends the process whose display went: that is the child, never
    the keeper, and the next act starts a new one on the screen's display."""
    x = keeper_mod.XInput(XScreen(), command=[sys.executable, "-I", "-c", _ECHO_CHILD])
    try:
        assert await x.ask({"op": "move", "x": 1, "y": 2}) == {"ok": True, "display": ":4",
                                                               "auth": "/run/place-screen/xauthority"}
        first = x.proc.pid
        with pytest.raises(keeper_mod.CdpError):
            await x.ask({"op": "die"})
        XScreen.display = 5
        assert (await x.ask({"op": "release"}))["display"] == ":5"
        assert x.proc.pid != first
    finally:
        XScreen.display = 4
        await x.end()


# ── what a person reaches in the browser's own bars and menus ──────────


@pytest.fixture(params=[("chrome://profile-picker/", True), ("chrome://settings/", True),
                        ("chrome://downloads/", True), ("chrome://extensions/", True),
                        ("chrome://newtab/", False), ("chrome://new-tab-page/", False),
                        ("chrome://new-tab-page-third-party/", False), ("https://example.org/", False)],
                ids=lambda c: c[0])
def browser_page(request):
    return request.param


async def test_the_browsers_own_pages_are_closed_at_once(rig, browser_page):
    """Its menus open them (Settings, Downloads, Extensions, the profile
    manager); the policy blocks their content, and the profile manager comes
    in a window of its own with nothing to close it (measured). The keeper
    closes each one; the new tab page stays."""
    url, closed = browser_page
    tab = rig.fake.open_tab(url)
    await asyncio.sleep(0.05)
    closes = [m["params"]["targetId"] for m in rig.sent("Target.closeTarget")]
    assert (tab in closes) is closed
    assert (tab in rig.keeper.targets) is not closed


@pytest.fixture(params=[
    # (what a person could reach from the browser's menus, the lines of root's policy that close it)
    ("file and chrome addresses", {"URLBlocklist": ["file://*", "chrome://*", "chrome-untrusted://*",
                                                   "chrome-extension://*", "chrome-search://*"]}),
    ("downloads elsewhere than /downloads", {"DownloadDirectory": "/downloads", "PromptForDownloadLocation": False}),
    ("the file chooser and save as", {"AllowFileSelectionDialogs": False}),
    ("installing extensions", {"ExtensionInstallBlocklist": ["*"], "BlockExternalExtensions": True}),
    ("sign-in to the browser and sync", {"BrowserSignin": 0, "SyncDisabled": True}),
    ("saving passwords, addresses and cards", {"PasswordManagerEnabled": False, "AutofillAddressEnabled": False,
                                               "AutofillCreditCardEnabled": False}),
    ("developer tools", {"URLBlocklist": ["devtools://*", "view-source:*"]}),
    ("printing to a file", {"PrintingEnabled": False}),
    ("open with another program", {"ExternalProtocolDialogShowAlwaysOpenCheckbox": False}),
    ("guest and incognito windows, new profiles", {"IncognitoModeAvailability": 1, "BrowserGuestModeEnabled": False,
                                                   "BrowserAddPersonEnabled": False,
                                                   "ProfilePickerOnStartupAvailability": 1}),
    ("ending the browser's processes", {"TaskManagerEndProcessEnabled": False}),
], ids=lambda c: c[0])
def closed_by_policy(request):
    return request.param


def test_roots_policy_closes_what_a_person_reaches_in_the_menus(closed_by_policy):
    """Each was tried in a place through the display (ADR-122 §5)."""
    _, lines = closed_by_policy
    policy = json.loads((BRIDGE / "place-screen-policy.json").read_text())
    for name, value in lines.items():
        if isinstance(value, list):
            assert set(value) <= set(policy[name]), name
        else:
            assert policy[name] == value, name


def test_only_the_new_tab_and_the_address_bars_list_are_let_through():
    """The address bar draws its suggestions as a page of its own. Without this
    line "This page is blocked" opened under everything a person typed there
    (first live run). Nothing else of the browser's own pages opens."""
    policy = json.loads((BRIDGE / "place-screen-policy.json").read_text())
    assert policy["URLAllowlist"] == ["chrome://newtab", "chrome://new-tab-page", "chrome://new-tab-page-third-party",
                                      "chrome://omnibox-popup.top-chrome"]


def test_no_program_outside_the_browser_opens_for_the_screens_user():
    """"Open with" and links of other programs go through xdg-open, and with
    no mail program it opened a second browser window (measured). User
    `screen` may not run it."""
    text = " ".join((BRIDGE / "Dockerfile").read_text().split())
    assert "dpkg-statoverride --update --add root agent 0750 /usr/bin/xdg-open" in text


async def test_tabs_a_person_opens_count_and_the_limit_holds(rig):
    await rig.ask({"op": "take"})
    for n in range(4):
        rig.fake.open_tab("chrome://newtab/")
    await asyncio.sleep(0.05)
    assert rig.keeper.tab_count() == rig.keeper.max_tabs, "the one over the limit was closed again"


@pytest.fixture(params=["its_only_tab", "one_of_two"])
def agents_page_closed(request):
    return request.param


async def test_the_agent_finds_a_sane_browser_when_the_person_closed_its_page(rig, agents_page_closed):
    """The person closes the agent's tab (or the window with it): the keeper
    survives, a tab is always there, and after done the agent sees the tabs
    that are left, with one in front."""
    agents = rig.keeper.front
    other = None
    await rig.ask({"op": "take"})
    if agents_page_closed == "one_of_two":
        other = rig.fake.open_tab("https://example.org/the-persons")
        await asyncio.sleep(0.02)
    rig.fake.tabs.pop(agents)  # its close button, on the display
    rig.fake._emit({"method": "Target.targetDestroyed", "params": {"targetId": agents}})
    for _ in range(100):
        if rig.keeper.tab_count() and rig.keeper.front not in (None, agents):
            break
        await asyncio.sleep(0.01)
    assert (await rig.ask({"op": "state"}))["screen"] == "live"
    await rig.ask({"op": "done"})
    tabs = [t for t, i in rig.keeper.targets.items() if keeper_mod.is_tab(i)]
    assert agents not in tabs and rig.keeper.front in tabs and len(tabs) == 1
    if other is not None:
        assert tabs == [other], "the person's tab is left as it is"
    assert rig.keeper.door_state() == "open" and rig.keeper.person is False


# ── give back: nothing stays pressed, no menu stays open ──────────────


def _released(rig) -> bool:
    return {"op": "release"} in rig.x.acts


@pytest.fixture(params=["done", "hold_runs_out", "stop", "door_open"])
def way_back(request):
    return request.param


async def test_every_way_back_lets_go_of_all_keys_and_closes_menus_first(way_back):
    """Sabotage: a key or button the person held, or a menu left open, would
    stay for the agent (it reaches the same display)."""
    r = await _rig(hold_s=0.2 if way_back == "hold_runs_out" else None)
    try:
        await r.ask({"op": "take"})
        await r.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 1})
        r.x.acts.clear()
        r.x.popups = 2
        order = []
        real_open = r.door.open

        async def open_and_note():
            order.append(("door_open", _released(r), {"op": "forget"} in r.x.acts, r.x.popups))
            await real_open()

        r.door.open = open_and_note
        if way_back == "done":
            await r.ask({"op": "done"})
        elif way_back == "stop":
            await r.ask({"op": "stop"})
        elif way_back == "door_open":
            await r.ask({"op": "door", "open": True})
        else:
            for _ in range(100):
                if not r.keeper.person and order:
                    break
                await asyncio.sleep(0.02)
        assert order == [("door_open", True, True, 0)], \
            "let go, the clipboard and selections forgotten, menus closed, before the agent's door opened"
        escapes = [a for a in r.x.did() if a.get("sym") == "Escape"]
        assert len(escapes) == 4, "one Escape for each open menu"
    finally:
        await _end(r)


async def test_the_keeper_ending_lets_go_and_ends_its_x_child(rig):
    await rig.ask({"op": "take"})
    await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 1})
    rig.x.acts.clear()
    await rig.control.hand.end()
    assert [a["op"] for a in rig.x.acts] == ["release", "forget", "end"]


async def test_the_take_forgets_what_the_agent_copied(rig):
    """The person must not paste the agent's clipboard by accident."""
    await rig.ask({"op": "take"})
    assert [a["op"] for a in rig.x.acts][:2] == ["release", "forget"]


async def test_a_line_that_drops_keeps_the_persons_clipboard(rig):
    await rig.ask({"op": "take"})
    rig.x.acts.clear()
    await rig.ask({"op": "release"})
    assert [a["op"] for a in rig.x.acts] == ["release"], "their control and their clipboard stay"


async def test_a_dialog_is_never_answered_by_the_give_back(rig):
    """Escape would say no to it: with a dialog open the menus stay, the
    dialog is the page's question to whoever comes next."""
    await rig.ask({"op": "take"})
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": rig.keeper.watch[rig.keeper.front],
                    "params": {"type": "confirm"}})
    await asyncio.sleep(0.02)
    rig.x.popups = 1
    await rig.ask({"op": "done"})
    assert _released(rig) and not [a for a in rig.x.did() if a.get("sym") == "Escape"]


async def test_a_line_that_drops_lets_go_but_keeps_control(rig):
    await rig.ask({"op": "take"})
    await rig.put({"type": "key", "key": "a", "mods": ["ctrl"]})
    rig.x.acts.clear()
    state = await rig.ask({"op": "release"})
    assert state["control"] == "person" and _released(rig)


async def test_release_without_control_is_refused(rig):
    assert await rig.ask({"op": "release"}) == {"type": "error", "reason": "not_in_control"}


async def test_take_starts_from_nothing_pressed(rig):
    await rig.ask({"op": "take"})
    assert rig.x.acts[:1] == [{"op": "release"}]


# ── the agent hears why ─────────────────────────────────────────────────


async def test_a_call_after_the_cut_hears_person_has_control_not_a_closed_session(rig):
    """Measured with omp: a connection closed at the cut made its next call
    fail with "Session closed", and it tried five or six times. The
    connection stays open a while and every call hears the reason."""
    a = await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    assert not a.client.closed and a.client.refusing
    root_before = a.client.root
    rig.keeper.from_client(a.client, {"id": 41, "method": "Target.getTargets", "params": {}})
    rig.keeper.from_client(a.client, {"id": 42, "method": "Runtime.evaluate", "sessionId": root_before,
                                      "params": {"expression": "1"}})
    for their_id in (41, 42):
        answer = await a.answer(their_id)
        assert answer["error"]["message"].startswith("person_has_control")
    n = len(rig.fake.seen)
    await asyncio.sleep(0.02)
    assert len(rig.fake.seen) == n, "nothing of it reached the browser"
    await rig.ask({"op": "done"})
    assert a.client.closed, "given back: it connects anew"


async def test_a_refusing_connection_ends_by_itself(monkeypatch):
    monkeypatch.setattr(keeper_mod, "REFUSE_S", 0.1)
    r = await _rig()
    try:
        a = await _agent(r.keeper)
        await r.ask({"op": "take"})
        await asyncio.sleep(0.3)
        assert a.client.closed and r.keeper.person
    finally:
        await _end(r)


# ── two leftovers of the security read ───────────────────────────────────


async def test_a_browser_that_marks_no_tab_in_the_strip_fails_the_cut_and_closes_nothing(monkeypatch):
    """Without the strip every page looks like a stray: closing them all is
    no cut, and the person must not get in either."""
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.3)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    tab = fake.open_tab("https://example.org/")
    _list_targets(fake, keeper, [{"targetId": tab, "type": "page", "url": "https://example.org/"},
                                 {"targetId": "TAB-OF-" + tab, "type": "tab", "url": "https://example.org/"}])
    await asyncio.sleep(0.01)
    with pytest.raises(keeper_mod.CdpError, match="cut_unconfirmed"):
        await keeper.cut()
    assert not [m for m in fake.seen if m["method"] == "Target.closeTarget"]
    assert keeper.state()["door"] == "cut_failed"


async def test_a_full_budget_closes_the_connection_that_holds_the_most(monkeypatch):
    """Not the one that happens to receive: a slow reader must not get a
    quick one closed."""
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    fake.open_tab("about:blank")
    port = _free_port()
    door = keeper_mod.Door(keeper, Screen(keeper).ensure, port=port)
    await door.open()
    monkeypatch.setattr(keeper_mod, "MAX_CLIENT_QUEUE", 64 * 1024 * 1024)
    slow_r, slow_w = await _ws_connect(port, "/devtools/browser/x")
    slow_w.transport.pause_reading()
    (slow,) = keeper.clients
    queued_big = asyncio.Event()
    closed_slow = asyncio.Event()
    real_send, real_close = slow._send, slow.close

    def note_send(msg):
        real_send(msg)
        if slow.queued > 1024 * 1024:
            queued_big.set()

    def note_close():
        real_close()
        closed_slow.set()

    slow._send, slow.close = note_send, note_close
    quick_r, quick_w = await _ws_connect(port, "/devtools/browser/x")
    (quick,) = [c for c in keeper.clients if c is not slow]
    big = "x" * (512 * 1024)
    for _ in range(12):  # 6 MiB for the slow one: it never reads
        keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": slow.root,
                                        "params": {"v": big}}).encode())
    await asyncio.wait_for(queued_big.wait(), timeout=WAIT * 3)
    assert slow.queued > 1024 * 1024 and not slow.closed
    # the budget is full now; the next bytes come for the quick one
    monkeypatch.setattr(keeper_mod, "MAX_AGENT_QUEUE", keeper.agent_queued + 500)
    keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": quick.root,
                                    "params": {"v": "y" * 1000}}).encode())
    await asyncio.wait_for(closed_slow.wait(), timeout=WAIT * 3)
    assert slow.closed and not quick.closed
    for w in (slow_w, quick_w):
        w.close()
    await door.cut()


# ── the helper: the only way from MC to the hand ────────────────────────


@pytest.fixture
async def helper_on_keeper():
    """The real helper, as a child process, against a real keeper's control
    socket (on the stand-in browser) in a short temp folder."""
    from tests.test_place_screen_keeper import _FAKE_FFMPEG

    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    keeper.display = 1
    fake.open_tab("https://example.org/form")
    await asyncio.sleep(0.01)
    screen = Screen(keeper)
    door = keeper_mod.Door(keeper, screen.ensure, port=_free_port())
    await door.open()
    folder = tempfile.mkdtemp(prefix="pq", dir="/tmp")
    ffmpeg = os.path.join(folder, "ffmpeg")
    with open(ffmpeg, "w") as f:
        f.write(_FAKE_FFMPEG)
    os.chmod(ffmpeg, 0o755)
    control = keeper_mod.Control(keeper, screen, door, os.path.join(folder, "control.sock"))
    control.hand.x = FakeX()
    await control.open()
    env = {"PATH": f"{folder}:/usr/bin:/bin", "PLACE_SCREEN_RUN": folder, "PLACE_SCREEN_FFMPEG": ffmpeg}
    rig = Rig(keeper, fake, door, 0, control, os.path.join(folder, "control.sock"))
    yield rig, env, folder
    control.server.close()
    with contextlib.suppress(keeper_mod.CdpError):
        await door.cut()
    for name in os.listdir(folder):
        os.unlink(os.path.join(folder, name))
    os.rmdir(folder)


async def _ask(env: dict, op: str) -> tuple[int, dict]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(BRIDGE / "place_screen.py"), "--op", op, env=env,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await asyncio.wait_for(proc.communicate(), WAIT * 2)
    lines = out.splitlines()
    assert len(lines) == 1, out
    return proc.returncode, json.loads(lines[0])


async def _frames(proc, until, limit: float = WAIT) -> list[dict]:
    """The helper's JSON messages until ``until(messages)`` holds."""
    got: list[dict] = []
    deadline = asyncio.get_running_loop().time() + limit
    while not until(got):
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, got
        head = await asyncio.wait_for(proc.stdout.readexactly(5), left)
        body = await asyncio.wait_for(proc.stdout.readexactly(int.from_bytes(head[1:], "big")), left)
        if head[:1] == b"J":
            got.append(json.loads(body))
    return got


async def test_mc_takes_over_types_and_gives_back_through_the_helper(helper_on_keeper):
    rig, env, _ = helper_on_keeper
    code, answer = await _ask(env, "take")
    assert (code, answer) == (0, {"type": "state", "control": "person", "door": "closed", "screen": "live",
                                  "take": rig.control.hand.takes})
    n = answer["take"]
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(BRIDGE / "place_screen.py"), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        states = await _frames(proc, lambda m: any(s.get("type") == "state" for s in m))
        assert next(s for s in states if s["type"] == "state")["control"] == "person"
        text = "Grüße 🦊 " + MARKER  # lang-de-ok
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "text", "text": text}, "take": n},
                                    ensure_ascii=False).encode() + b"\n")
        # a line without the number of its take, or with a word for it, does not pass
        for take in (None, "1", True):
            line = {"op": "input", "event": {"type": "text", "text": MARKER}}
            if take is not None:
                line["take"] = take
            proc.stdin.write(json.dumps(line).encode() + b"\n")
        # a watcher's stdin can neither give back nor take: only input passes
        proc.stdin.write(b'{"op":"done"}\n{"op":"door","open":true}\n' + b"x" * 70000 + b"\n")
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "key", "key": "Enter", "mods": []}, "take": n}).encode()
                         + b"\n")
        await proc.stdin.drain()
        for _ in range(100):
            if len([a for a in rig.x.did() if a["op"] == "key"]) == 2:
                break
            await asyncio.sleep(0.02)
        assert typed(rig) == [text]
        assert rig.keeper.person is True and rig.keeper.door_state() == "closed"
        assert (await _ask(env, "hold"))[1]["control"] == "person"
        code, answer = await _ask(env, "done")
        assert answer == {"type": "state", "control": "agent", "door": "open", "screen": "live"}
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "text", "text": MARKER}, "take": n}).encode() + b"\n")
        await proc.stdin.drain()
        got = await _frames(proc, lambda m: any(x.get("type") == "refused" for x in m))
        assert {"type": "refused", "op": "input", "reason": "not_in_control"} in got
        assert typed(rig) == [text]
        assert (await _ask(env, "hold"))[1] == {"type": "error", "reason": "not_in_control"}
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), WAIT)


async def test_a_question_without_a_keeper_says_so(helper_on_keeper):
    _, env, folder = helper_on_keeper
    env = {**env, "PLACE_SCREEN_RUN": os.path.join(folder, "nothing")}
    assert await _ask(env, "done") == (3, {"type": "error", "reason": "no_keeper"})


def test_two_keepers_do_not_count_their_takes_alike():
    """A line of the keeper before must not pass in the first take of the next."""
    first, second = (keeper_mod.Hand(None, None, None, x=object()).takes for _ in range(2))
    assert first != second


# ── what the agent is told after a hand-back ────────────────────────────


async def _handed(port: int, told: str | None = None) -> str | None:
    """The agent's own question at its door: was the browser just given back?"""
    path = "/mc/hand-back" + (f"?told={told}" if told else "")
    got = await _http(port, f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    head, body = got.split(b"\r\n\r\n", 1)
    assert head.split(b" ", 2)[1] == b"200", head
    return json.loads(body)["id"]


async def test_a_hand_back_is_said_at_the_door_until_the_agent_has_it(rig):
    assert await _handed(rig.port) is None
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    first = await _handed(rig.port)
    assert first and await _handed(rig.port) == first  # asking does not take it
    assert await _handed(rig.port, told="another") == first
    assert await _handed(rig.port, told=first) is None
    assert await _handed(rig.port) is None


async def test_no_hand_back_where_nobody_had_control(rig):
    await rig.ask({"op": "done"})
    await rig.ask({"op": "door", "open": True})
    assert await _handed(rig.port) is None


async def test_a_second_done_is_no_second_hand_back(rig):
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    first = await _handed(rig.port)
    await rig.ask({"op": "done"})
    assert await _handed(rig.port) == first
    assert await _handed(rig.port, told=first) is None
    await rig.ask({"op": "done"})
    assert await _handed(rig.port) is None


async def test_two_take_overs_before_the_agent_asks_are_one_hand_back(rig):
    ids = []
    for _ in range(2):
        await rig.ask({"op": "take"})
        await rig.ask({"op": "done"})
        ids.append(await _handed(rig.port))
    assert ids[0] != ids[1]
    assert await _handed(rig.port, told=ids[1]) is None


async def test_control_that_runs_out_is_a_hand_back_too():
    r = await _rig(hold_s=0.05)
    try:
        await r.ask({"op": "take"})
        await asyncio.sleep(0.3)
        assert await _handed(r.port)
    finally:
        await _end(r)


async def test_a_browser_that_ends_takes_the_page_and_the_hand_back_with_it(rig):
    """The page the person left is gone: what is said is that, not the hand-back."""
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    rig.keeper.detach()
    assert await _said(rig.port) == "started_anew"


async def test_a_browser_nobody_used_that_ends_keeps_what_is_untold(rig):
    """The agent's browser ended; the next one ends too before anybody used it."""
    await _agent(rig.keeper)
    rig.keeper.detach()
    first = await _handed(rig.port)
    rig.keeper.detach()
    assert await _said(rig.port) == "started_anew"
    assert await _handed(rig.port, told=await _handed(rig.port)) is None and first


async def test_the_question_starts_no_browser(rig):
    started = rig.control.screen.started
    await _handed(rig.port)
    assert rig.control.screen.started == started


async def _said(port: int) -> str | None:
    """What the agent's model is to hear: the kind of the untold event."""
    got = await _http(port, f"GET /mc/hand-back HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    return json.loads(got.split(b"\r\n\r\n", 1)[1]).get("kind")


async def test_a_hand_back_says_the_page_is_as_left(rig):
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "handed_back"


async def test_a_browser_the_agent_used_that_ends_is_a_browser_started_anew(rig):
    await _agent(rig.keeper)
    rig.keeper.detach()
    assert await _said(rig.port) == "started_anew"
    assert await _handed(rig.port, told=await _handed(rig.port)) is None


async def test_a_browser_the_agent_never_used_ends_without_a_word(rig):
    rig.keeper.detach()
    assert await _handed(rig.port) is None


async def test_the_browser_that_ends_after_a_hand_back_is_what_is_said(rig):
    """Only the latest: the page the person left is gone with it."""
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    rig.keeper.detach()
    assert await _said(rig.port) == "started_anew"


async def test_a_browser_that_ends_while_a_person_has_it_is_no_hand_back(rig):
    """The page the person worked on is gone with the browser."""
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    rig.keeper.detach()
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


def _restart(rig) -> None:
    """The browser ends and a new one is there, on its blank start page."""
    transport = rig.keeper.transport
    rig.keeper.detach()
    rig.keeper.attach(transport)
    rig.fake.open_tab("about:blank")


async def test_a_page_the_person_opened_in_the_new_browser_is_handed_back(rig):
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    _restart(rig)
    rig.fake.open_tab("https://example.org/form")
    await asyncio.sleep(0.01)
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "handed_back"


async def test_typing_on_the_blank_start_page_of_the_new_browser_is_no_page_of_the_person(rig):
    """What decides is the page, not that something was pressed."""
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    _restart(rig)
    assert (await rig.put({"type": "text", "text": MARKER}))["type"] != "error"
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


async def test_a_click_in_the_new_browser_is_no_page_of_the_person(rig):
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    _restart(rig)
    for kind in ("down", "up"):
        assert (await rig.put({"type": "mouse", "kind": kind, "x": 0.5, "y": 0.5, "button": "left"}))["type"] != "error"
    assert [a["op"] for a in rig.x.did()][-2:] == ["move", "button"], "the click arrived"
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


async def test_a_browser_that_ends_while_the_take_lets_go_is_not_the_persons(rig):
    """Take waits for the display before control is the person's: a browser
    that ends meanwhile took the page the take was for."""
    await _agent(rig.keeper)
    real, ended = rig.x.ask, []

    async def ask(req):
        if req["op"] == "forget" and not ended:
            ended.append(1)
            _restart(rig)
        return await real(req)

    rig.x.ask = ask
    await rig.ask({"op": "take"})
    assert ended and rig.keeper.person
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


async def test_what_is_typed_before_the_new_browser_runs_goes_nowhere(rig):
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    rig.keeper.detach()
    await rig.put({"type": "text", "text": MARKER})
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


async def test_a_browser_that_ends_while_done_waits_is_no_hand_back(rig):
    """Done gives control up at once and then waits for what the person still
    had going: the browser may end in that time."""
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    await rig.control.hand._lock.acquire()
    done = asyncio.create_task(rig.ask({"op": "done"}))
    await asyncio.sleep(0.1)
    assert not rig.keeper.person
    rig.keeper.detach()
    rig.control.hand._lock.release()
    await done
    assert await _said(rig.port) == "started_anew"


async def test_a_cut_without_a_person_leaves_the_page_and_says_nothing(rig):
    await _agent(rig.keeper)
    await rig.ask({"op": "door", "open": False})
    await rig.ask({"op": "door", "open": True})
    assert await _handed(rig.port) is None


async def test_after_such_a_browser_the_next_take_over_is_a_hand_back_again(rig):
    await rig.ask({"op": "take"})
    _restart(rig)
    await rig.ask({"op": "done"})
    await rig.ask({"op": "take"})
    rig.fake.open_tab("https://example.org/form")
    await asyncio.sleep(0.01)
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "handed_back"



async def test_a_blank_browser_the_person_only_looked_at_is_no_hand_back(rig):
    """It ended with nobody at it; the person takes the blank one, clicks and
    gives it back: what is untold stays that it started anew."""
    await _agent(rig.keeper)
    _restart(rig)
    await rig.ask({"op": "take"})
    for kind in ("down", "up"):
        assert (await rig.put({"type": "mouse", "kind": kind, "x": 0.5, "y": 0.5, "button": "left"}))["type"] != "error"
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


async def test_a_hand_back_that_was_told_ends_with_its_browser(rig):
    """Only the person used this browser; the model read the note, then the
    browser ended before the agent came back."""
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    assert await _handed(rig.port, told=await _handed(rig.port)) is None
    rig.keeper.detach()
    assert await _said(rig.port) == "started_anew"


async def test_chromiums_new_tab_page_is_no_page_of_the_person(rig):
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    _restart(rig)
    rig.fake.open_tab("chrome://newtab/")
    await asyncio.sleep(0.01)
    await rig.ask({"op": "done"})
    assert await _said(rig.port) == "started_anew"


# ── the first address on a blank tab ────────────────────────────────────

READY = [{"op": "key", "sym": "Control_L", "down": True}, {"op": "key", "sym": "l", "down": True},
         {"op": "key", "sym": "l", "down": False}, {"op": "key", "sym": "Control_L", "down": False},
         {"op": "key", "sym": "BackSpace", "down": True}, {"op": "key", "sym": "BackSpace", "down": False}]


def _typed(rig) -> list[dict]:
    return [a for a in rig.x.did() if a["op"] == "text"]


async def _only_blank(rig) -> None:
    for tab in [t for t, i in rig.keeper.targets.items() if keeper_mod.is_tab(i)]:
        rig.fake._emit({"method": "Target.targetDestroyed", "params": {"targetId": tab}})
    rig.fake.open_tab("about:blank")
    await asyncio.sleep(0.02)


async def test_on_a_blank_tab_an_address_typed_at_once_goes_into_an_empty_address_bar(rig):
    """In the window Chromium opens itself the cursor stands in the bar with
    "about:blank" selected: a click there only moved it, and the address went
    behind "about:blank". Now the bar is empty and has the cursor first."""
    await _only_blank(rig)
    await rig.ask({"op": "take"})
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "w"})
    await rig.put({"type": "text", "text": "x"})
    assert rig.x.did() == READY + [{"op": "text", "text": "w"}, {"op": "text", "text": "x"}], "once, before the first"


async def test_a_click_into_the_bar_of_a_blank_tab_comes_after_the_bar_is_ready(rig):
    await _only_blank(rig)
    await rig.ask({"op": "take"})
    rig.x.acts.clear()
    for kind in ("down", "up"):
        await rig.put({"type": "mouse", "kind": kind, "x": 0.3, "y": 0.08, "button": "left"})
    assert rig.x.did()[:6] == READY and [a["op"] for a in rig.x.did()[6:]] == ["move", "button", "move", "button"]


async def test_a_tab_with_a_page_is_left_as_it_is(rig):
    await rig.ask({"op": "take"})
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "w"})
    assert rig.x.did() == [{"op": "text", "text": "w"}]


async def test_a_new_tab_the_person_opens_is_ready_for_an_address(rig):
    """A page is there; the person opens a second tab: it came in front."""
    await rig.ask({"op": "take"})
    await rig.put({"type": "text", "text": "w"})
    rig.fake.open_tab("chrome://new-tab-page-third-party/")
    await asyncio.sleep(0.02)
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "x"})
    assert rig.x.did() == READY + [{"op": "text", "text": "x"}]


async def test_a_blank_tab_from_before_the_take_beside_a_page_is_left_as_it_is(rig):
    """The keeper does not know which of them the person sees."""
    rig.fake.open_tab("about:blank")
    await asyncio.sleep(0.02)
    await rig.ask({"op": "take"})
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "w"})
    assert rig.x.did() == [{"op": "text", "text": "w"}]


async def test_the_next_take_of_a_blank_tab_readies_it_again(rig):
    await _only_blank(rig)
    for _ in range(2):
        await rig.ask({"op": "take"})
        rig.x.acts.clear()
        await rig.put({"type": "text", "text": "w"})
        assert rig.x.did() == READY + [{"op": "text", "text": "w"}]
        await rig.ask({"op": "done"})


async def test_the_new_browser_while_the_person_has_it_is_ready_for_an_address(rig):
    await rig.ask({"op": "take"})
    _restart(rig)
    await asyncio.sleep(0.02)
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "w"})
    assert rig.x.did() == READY + [{"op": "text", "text": "w"}]


async def test_an_untold_hand_back_does_not_outlive_its_closed_page(rig):
    """Given back with a page, taken again before the model read it, every
    tab closed, given back: there is no page as they left it."""
    await _agent(rig.keeper)
    await rig.ask({"op": "take"})
    await rig.ask({"op": "done"})
    await rig.ask({"op": "take"})
    for tab in [t for t, i in rig.keeper.targets.items() if keeper_mod.is_tab(i)]:
        rig.fake._emit({"method": "Target.targetDestroyed", "params": {"targetId": tab}})
    await asyncio.sleep(0.05)
    await rig.ask({"op": "done"})
    assert await _said(rig.port) != "handed_back"


async def test_the_address_bar_has_the_cursor_before_it_is_emptied(rig):
    """Ctrl+L goes through the page first; a Backspace right after it went to
    the page, and so did the first letter."""
    await _only_blank(rig)
    await rig.ask({"op": "take"})
    at, ask = [], rig.x.ask

    async def timed(req):
        at.append((req.get("sym"), req.get("down"), asyncio.get_running_loop().time()))
        return await ask(req)

    rig.x.ask = timed
    await rig.put({"type": "text", "text": "w"})
    l_up = next(t for sym, down, t in at if sym == "Control_L" and down is False)
    back = next(t for sym, down, t in at if sym == "BackSpace" and down)
    assert back - l_up >= keeper_mod.READY_SETTLE_S * 0.9


@pytest.mark.parametrize("url", ["about:blank", ""])
async def test_a_tab_opened_in_the_back_beside_a_page_is_left_as_it_is(rig, url):
    """A middle click on a slow link: the new tab is blank and counts as in
    front, but the person still sees the page; Ctrl+L there would put what
    they type into the page's address bar."""
    await rig.ask({"op": "take"})
    await rig.put({"type": "text", "text": "w"})
    rig.fake.open_tab(url)
    await asyncio.sleep(0.02)
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "x"})
    assert rig.x.did() == [{"op": "text", "text": "x"}]


async def test_a_tab_is_ready_only_once_both_keys_went_through(rig):
    await _only_blank(rig)
    await rig.ask({"op": "take"})
    real, failed = rig.x.ask, []

    async def ask(req):
        if req.get("sym") == "BackSpace" and not failed:
            failed.append(1)
            raise asyncio.TimeoutError
        return await real(req)

    rig.x.ask = ask
    assert (await rig.put({"type": "text", "text": "w"}))["type"] == "error"
    rig.x.acts.clear()
    await rig.put({"type": "text", "text": "w"})
    assert rig.x.did()[:6] == READY
