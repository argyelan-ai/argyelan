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


class Rig:
    def __init__(self, keeper, fake, door, port, control, path) -> None:
        self.keeper, self.fake, self.door, self.port, self.control, self.path = keeper, fake, door, port, control, path
        self.reader = self.writer = None

    async def ask(self, req: dict) -> dict:
        if self.writer is None:
            self.reader, self.writer = await asyncio.open_unix_connection(self.path)
        self.writer.write(json.dumps(req).encode() + b"\n")
        return json.loads(await asyncio.wait_for(self.reader.readline(), WAIT))

    async def put(self, event: dict) -> dict:
        return await self.ask({"op": "input", "event": event})

    def sent(self, method: str) -> list[dict]:
        return [m for m in self.fake.seen if m["method"] == method]

    def inputs(self) -> list[dict]:
        return [m for m in self.fake.seen if m["method"].startswith("Input.") or m["method"] == "Page.handleJavaScriptDialog"]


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
    assert a.client.closed and not [c for c in rig.keeper.clients if c.kind == "agent"]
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
    rig.keeper.transport = real
    await rig.ask({"op": "take"})
    answer = await a.answer(9)
    assert "person_has_control" in answer["error"]["message"]


# ── input ───────────────────────────────────────────────────────────────


async def test_shares_of_the_picture_become_page_pixels_below_the_bars(rig):
    """1280 x 800, the page starts 87 pixels down (800 - 713)."""
    await rig.ask({"op": "take"})
    assert await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.5, "button": "left", "clicks": 2}) \
        == {"type": "input", "ok": True}
    (press,) = rig.sent("Input.dispatchMouseEvent")
    p = press["params"]
    assert (p["type"], p["x"], p["y"], p["button"], p["clickCount"], p["buttons"]) == \
        ("mousePressed", 640.0, 313.0, "left", 2, 1)
    assert press["sessionId"] == rig.control.hand.client.root
    await rig.put({"type": "mouse", "kind": "move", "x": 1.0, "y": 1.0})
    move = rig.sent("Input.dispatchMouseEvent")[-1]["params"]
    assert (move["x"], move["y"], move["buttons"], move["button"]) == (1279.0, 712.0, 1, "left"), "a drag"
    await rig.put({"type": "mouse", "kind": "wheel", "x": 0.5, "y": 0.5, "dx": 0, "dy": 240})
    wheel = rig.sent("Input.dispatchMouseEvent")[-1]["params"]
    assert (wheel["type"], wheel["deltaY"]) == ("mouseWheel", 240.0)
    n = len(rig.sent("Input.dispatchMouseEvent"))
    assert await rig.put({"type": "mouse", "kind": "down", "x": 0.5, "y": 0.05, "button": "left", "clicks": 1}) \
        == {"type": "input", "ok": True}
    assert len(rig.sent("Input.dispatchMouseEvent")) == n, "the browser's own bars are not reached in this step"


async def test_text_goes_in_whole_with_umlauts_and_emoji(rig):
    await rig.ask({"op": "take"})
    text = "Grüße aus Zürich 🦊 " + MARKER  # lang-de-ok
    assert await rig.put({"type": "text", "text": text}) == {"type": "input", "ok": True}
    assert [m["params"] for m in rig.sent("Input.insertText")] == [{"text": text}]
    assert (await rig.put({"type": "text", "text": "x" * 4001}))["reason"] == "bad_input"
    assert (await rig.put({"type": "text", "text": ""}))["reason"] == "bad_input"


@pytest.fixture(params=[
    ("Enter", [], "keyDown", 0, 13, "\r", None),
    ("Tab", ["shift"], "rawKeyDown", 8, 9, None, None),
    ("ArrowLeft", [], "rawKeyDown", 0, 37, None, None),
    ("a", ["ctrl"], "rawKeyDown", 2, 65, None, ["selectAll"]),
    ("v", ["ctrl"], "rawKeyDown", 2, 86, None, ["paste"]),
], ids=lambda c: "+".join([*c[1], c[0]]))
def key_case(request):
    return request.param


async def test_each_key_of_the_list_is_pressed_and_let_go(rig, key_case):
    key, mods, down_type, modifiers, vk, text, commands = key_case
    await rig.ask({"op": "take"})
    assert await rig.put({"type": "key", "key": key, "mods": mods}) == {"type": "input", "ok": True}
    down, up = [m["params"] for m in rig.sent("Input.dispatchKeyEvent")]
    assert (down["type"], down["modifiers"], down["windowsVirtualKeyCode"]) == (down_type, modifiers, vk)
    assert down.get("text") == text and down.get("commands") == commands
    assert (up["type"], up["modifiers"]) == ("keyUp", modifiers)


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
    w.write(b"".join(json.dumps({"op": "input", "event": e}).encode() + b"\n" for e in events))  # all at once
    for _ in events:
        assert json.loads(await asyncio.wait_for(r.readline(), WAIT)) == {"type": "input", "ok": True}
    w.close()
    seen = [(m["method"], m["params"].get("type") or m["params"].get("text")) for m in rig.inputs()]
    assert seen == [("Input.dispatchMouseEvent", "mouseMoved"), ("Input.dispatchMouseEvent", "mousePressed"),
                    ("Input.dispatchMouseEvent", "mouseReleased"), ("Input.insertText", "eins"),
                    ("Input.dispatchKeyEvent", "rawKeyDown"), ("Input.dispatchKeyEvent", "keyUp"),
                    ("Input.insertText", "zwei"), ("Input.dispatchKeyEvent", "keyDown"),
                    ("Input.dispatchKeyEvent", "keyUp")]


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


async def test_a_dialog_the_agent_left_open_is_answered_after_the_cut(rig):
    a = await _agent(rig.keeper)
    watch = rig.keeper.watch[rig.keeper.front]
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": watch,
                    "params": {"type": "prompt", "message": "Name?"}})
    await asyncio.sleep(0.02)
    await rig.ask({"op": "take"})
    assert a.client.closed
    await rig.put({"type": "text", "text": "Jürg"})  # lang-de-ok
    await rig.put({"type": "key", "key": "Backspace", "mods": []})
    await rig.put({"type": "text", "text": "g 🦊"})
    await rig.put({"type": "key", "key": "Enter", "mods": []})
    (answer,) = rig.sent("Page.handleJavaScriptDialog")
    assert answer["params"] == {"accept": True, "promptText": "Jürg 🦊"} and answer["sessionId"] == watch  # lang-de-ok
    assert not rig.sent("Input.insertText"), "nothing went into the page behind the dialog"
    hand = rig.control.hand.client.root
    assert not [m for m in rig.sent("Page.enable") if m.get("sessionId") == hand], \
        "the hand's own Page.enable would wait behind the dialog"
    rig.fake._emit({"method": "Page.javascriptDialogClosed", "sessionId": watch, "params": {"result": True}})
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": watch, "params": {"type": "confirm"}})
    await asyncio.sleep(0.02)
    await rig.put({"type": "key", "key": "Escape", "mods": []})
    assert rig.sent("Page.handleJavaScriptDialog")[-1]["params"] == {"accept": False}
    rig.fake._emit({"method": "Page.javascriptDialogClosed", "sessionId": watch, "params": {"result": False}})
    await asyncio.sleep(0.02)
    await rig.put({"type": "text", "text": "danach"})
    assert rig.sent("Input.insertText")[-1]["params"] == {"text": "danach"}, "closed: input goes to the page again"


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
    assert rig.control.hand.client is None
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
    rig.fake._emit({"method": "Page.javascriptDialogOpening", "sessionId": rig.control.hand.client.root,
                    "params": {"type": "prompt"}})
    await asyncio.sleep(0.02)
    await rig.put({"type": "text", "text": MARKER})
    await rig.put({"type": "key", "key": "Enter", "mods": []})
    await rig.ask({"op": "done"})
    assert rig.sent("Input.insertText"), "the marker did reach the page"
    assert caplog.records and MARKER not in caplog.text
    assert "Zebrafink" not in caplog.text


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
    await asyncio.sleep(0.05)
    (slow,) = keeper.clients
    quick_r, quick_w = await _ws_connect(port, "/devtools/browser/x")
    await asyncio.sleep(0.05)
    (quick,) = [c for c in keeper.clients if c is not slow]
    big = "x" * (512 * 1024)
    for _ in range(12):  # 6 MiB for the slow one: it never reads
        keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": slow.root,
                                        "params": {"v": big}}).encode())
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    assert slow.queued > 1024 * 1024 and not slow.closed
    # the budget is full now; the next bytes come for the quick one
    monkeypatch.setattr(keeper_mod, "MAX_AGENT_QUEUE", keeper.agent_queued + 500)
    for _ in range(4):
        keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": quick.root,
                                        "params": {"v": "y" * 1000}}).encode())
        await asyncio.sleep(0.01)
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
    assert (code, answer) == (0, {"type": "state", "control": "person", "door": "closed", "screen": "live"})
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(BRIDGE / "place_screen.py"), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        states = await _frames(proc, lambda m: any(s.get("type") == "state" for s in m))
        assert next(s for s in states if s["type"] == "state")["control"] == "person"
        text = "Grüße 🦊 " + MARKER  # lang-de-ok
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "text", "text": text}},
                                    ensure_ascii=False).encode() + b"\n")
        # a watcher's stdin can neither give back nor take: only input passes
        proc.stdin.write(b'{"op":"done"}\n{"op":"door","open":true}\n' + b"x" * 70000 + b"\n")
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "key", "key": "Enter", "mods": []}}).encode()
                         + b"\n")
        await proc.stdin.drain()
        for _ in range(100):
            if len(rig.sent("Input.dispatchKeyEvent")) == 2:
                break
            await asyncio.sleep(0.02)
        assert [m["params"]["text"] for m in rig.sent("Input.insertText")] == [text]
        assert rig.keeper.person is True and rig.keeper.door_state() == "closed"
        assert (await _ask(env, "hold"))[1]["control"] == "person"
        code, answer = await _ask(env, "done")
        assert answer == {"type": "state", "control": "agent", "door": "open", "screen": "live"}
        proc.stdin.write(json.dumps({"op": "input", "event": {"type": "text", "text": MARKER}}).encode() + b"\n")
        await proc.stdin.drain()
        got = await _frames(proc, lambda m: any(x.get("type") == "refused" for x in m))
        assert {"type": "refused", "op": "input", "reason": "not_in_control"} in got
        assert len(rig.sent("Input.insertText")) == 1
        assert (await _ask(env, "hold"))[1] == {"type": "error", "reason": "not_in_control"}
    finally:
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), WAIT)


async def test_a_question_without_a_keeper_says_so(helper_on_keeper):
    _, env, folder = helper_on_keeper
    env = {**env, "PLACE_SCREEN_RUN": os.path.join(folder, "nothing")}
    assert await _ask(env, "done") == (3, {"type": "error", "reason": "no_keeper"})
