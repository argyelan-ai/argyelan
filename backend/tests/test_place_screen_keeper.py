"""ADR-122 §2, §4, §5: the screen keeper and the helper of interface B in the
place's image (``docker/omp-bridge/place_screen_keeper.py``,
``docker/omp-bridge/place_screen.py``).

The keeper's router runs here against a stand-in browser on the other end of
its pipe; the agent door and the control socket run for real on loopback and
in a short temp folder. The helper runs as a real child process against a
stand-in keeper and a stand-in ffmpeg. Chromium and Xvfb themselves are
proven in a throwaway container (bauplan B2), not here.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

#: RFC 6455's own example, written out so that no scanner takes it for a key.
SAMPLE_NONCE = base64.b64encode(b"the sample nonce").decode()

BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"
WAIT = 5.0


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, BRIDGE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


keeper_mod = _load("place_screen_keeper", "place_screen_keeper.py")
helper_mod = _load("place_screen_helper", "place_screen.py")


# ── a stand-in browser on the keeper's pipe ─────────────────────────────


class FakeBrowser:
    """Answers what the keeper and the agents send, as Chromium would."""

    def __init__(self, keeper) -> None:
        self.keeper = keeper
        self.seen: list[dict] = []
        self._n = 0
        self.tabs: dict[str, dict] = {}
        keeper.attach(self.receive)

    def _emit(self, msg: dict) -> None:
        asyncio.get_running_loop().call_soon(self.keeper.from_browser, json.dumps(msg).encode())

    def open_tab(self, url: str = "about:blank") -> str:
        self._n += 1
        tid = f"T{self._n}"
        self.tabs[tid] = {"targetId": tid, "type": "page", "url": url, "title": url, "attached": False}
        self._emit({"method": "Target.targetCreated", "params": {"targetInfo": self.tabs[tid]}})
        return tid

    def receive(self, raw: bytes) -> None:
        msg = json.loads(raw)
        self.seen.append(msg)
        method, params, mid = msg["method"], msg.get("params") or {}, msg["id"]
        result: dict = {}
        if method in ("Target.attachToBrowserTarget", "Target.attachToTarget"):
            self._n += 1
            result = {"sessionId": f"S{self._n}"}
        elif method == "Target.createTarget":
            result = {"targetId": self.open_tab(params.get("url", "about:blank"))}
        elif method == "Target.closeTarget":
            tid = params.get("targetId")
            if self.tabs.pop(tid, None) is not None:
                self._emit({"method": "Target.targetDestroyed", "params": {"targetId": tid}})
            result = {"success": True}
        elif method == "Page.getLayoutMetrics":
            result = {"cssLayoutViewport": {"clientHeight": 713}}
        elif method == "Target.getTargets":
            # as Chromium 156: each page with its tab target, which has a place in the strip
            pages = [{k: v for k, v in t.items() if k != "attached"} for t in self.tabs.values()]
            strip = [{"targetId": "TAB-OF-" + t["targetId"], "type": "tab", "url": t["url"],
                      "embedderData": {"tabStripIndex": n}} for n, t in enumerate(pages)]
            result = {"targetInfos": pages + strip}
        reply = {"id": mid, "result": result}
        if "sessionId" in msg:
            reply["sessionId"] = msg["sessionId"]
        self._emit(reply)

    def methods(self) -> list[str]:
        return [m["method"] for m in self.seen]


class Agent:
    """One agent connection as the keeper sees it."""

    def __init__(self, keeper, kind: str = "agent") -> None:
        self.got: list[dict] = []
        self.ended = False
        self.client = keeper_mod.Client(keeper, self.got.append, self._end, kind=kind)

    def _end(self) -> None:
        self.ended = True

    async def answer(self, their_id: int) -> dict:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            for m in self.got:
                if m.get("id") == their_id:
                    return m
            await asyncio.sleep(0.01)
        raise AssertionError(f"no answer to {their_id}: {self.got}")


@pytest.fixture
async def browser():
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    fake.open_tab("about:blank")
    await asyncio.sleep(0.01)
    return keeper, fake


async def _agent(keeper) -> Agent:
    a = Agent(keeper)
    await keeper.open_client(a.client)
    return a


# ── the WebSocket handshake ─────────────────────────────────────────────


def test_the_websocket_answer_is_the_one_of_rfc_6455():
    """A wrong GUID made omp refuse the door ("Invalid Sec-WebSocket-Accept")
    and build a browser of its own around it (step 1)."""
    assert keeper_mod.ws_accept(SAMPLE_NONCE) == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


# ── the router ──────────────────────────────────────────────────────────


async def test_each_connection_has_its_own_browser_session(browser):
    keeper, fake = browser
    one, two = await _agent(keeper), await _agent(keeper)
    assert one.client.root != two.client.root
    keeper.from_client(two.client, {"id": 7, "method": "Runtime.evaluate", "sessionId": one.client.root})
    refused = await two.answer(7)
    assert refused["error"]["code"] == -32001
    assert not any(m.get("sessionId") == one.client.root and m["method"] == "Runtime.evaluate" for m in fake.seen)


async def test_browser_close_is_answered_and_never_reaches_the_browser(browser):
    keeper, fake = browser
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 1, "method": "Browser.close"})
    assert (await a.answer(1)) == {"id": 1, "result": {}}
    assert "Browser.close" not in fake.methods()


async def test_the_last_tab_is_never_closed_alone(browser):
    keeper, fake = browser
    a = await _agent(keeper)
    (only,) = [t for t, i in keeper.targets.items() if keeper_mod.is_tab(i)]
    keeper.from_client(a.client, {"id": 2, "method": "Target.closeTarget", "params": {"targetId": only}})
    assert "result" in await a.answer(2)
    await asyncio.sleep(0.05)
    assert keeper.tab_count() == 1 and only not in keeper.targets
    calls = fake.methods()
    assert calls.index("Target.createTarget") < calls.index("Target.closeTarget")


async def test_one_tab_more_than_the_limit_is_refused_with_a_reason(browser):
    keeper, fake = browser
    a = await _agent(keeper)
    for i in range(2):
        keeper.from_client(a.client, {"id": 10 + i, "method": "Target.createTarget", "params": {"url": "about:blank"}})
        assert "result" in await a.answer(10 + i)
    keeper.from_client(a.client, {"id": 20, "method": "Target.createTarget", "params": {"url": "about:blank"}})
    refused = await a.answer(20)
    assert "tab_limit" in refused["error"]["message"] and keeper.tab_count() == 3


async def test_a_page_that_opens_one_tab_too_many_gets_it_closed(browser):
    keeper, fake = browser
    for _ in range(3):
        fake.open_tab("https://example.org/pop")  # window.open, not through the keeper
    await asyncio.sleep(0.1)
    assert keeper.tab_count() == 3


async def test_the_pointer_comes_from_the_agents_real_input(browser):
    keeper, fake = browser
    told = []
    keeper.watchers.add(told.append)
    a = await _agent(keeper)
    for n, kind in enumerate(("mouseMoved", "mousePressed", "mouseReleased")):  # one click, as puppeteer
        keeper.from_client(a.client, {"id": 3 + n, "method": "Input.dispatchMouseEvent", "sessionId": a.client.root,
                                      "params": {"type": kind, "x": 640, "y": 300}})
        await a.answer(3 + n)
        await asyncio.sleep(0.02)
    assert [m["click"] for m in told if m["type"] == "pointer"] == [False, True], "the newest one is the click"
    told[:] = [m for m in told if m["type"] == "pointer" and m["click"]]
    (pointer,) = [m for m in told if m["type"] == "pointer"]
    # the page starts below the browser's bars: 800 - 713 = 87 pixels
    assert pointer == {"type": "pointer", "x": 0.5, "y": round((87 + 300) / 800, 4), "click": True}


# ── the agent door: cut and refused, opened again ───────────────────────


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _http(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), WAIT)
    writer.close()
    return data


async def _ws_connect(port: int, path: str):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    key = base64.b64encode(os.urandom(16)).decode()
    writer.write((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    await writer.drain()
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), WAIT)
    assert b" 101 " in head.split(b"\r\n")[0], head
    assert f"Sec-WebSocket-Accept: {keeper_mod.ws_accept(key)}".encode() in head
    return reader, writer


def _masked(payload: bytes, opcode: int = 1) -> bytes:
    mask = os.urandom(4)
    n = len(payload)
    head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


async def _ws_message(reader) -> tuple[int, bytes]:
    b0, b1 = await asyncio.wait_for(reader.readexactly(2), WAIT)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", await reader.readexactly(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", await reader.readexactly(8))[0]
    return b0 & 0x0F, await reader.readexactly(n)


@pytest.fixture
async def door(browser):
    keeper, fake = browser
    started = []

    async def ensure():
        started.append(1)

    port = _free_port()
    d = keeper_mod.Door(keeper, ensure, port=port)
    await d.open()
    yield keeper, fake, d, port, started
    await d.cut()


async def test_the_door_speaks_what_omp_expects(door):
    keeper, fake, d, port, started = door
    version = await _http(port, f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    body = json.loads(version.split(b"\r\n\r\n", 1)[1])
    assert body["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/devtools/browser/") and started
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    writer.write(_masked(json.dumps({"id": 1, "method": "Target.getTargets"}).encode()))
    await writer.drain()
    _, data = await _ws_message(reader)
    assert json.loads(data)["id"] == 1
    writer.close()


@pytest.fixture(params=[
    ("a page's Origin", "Origin: https://evil.example\r\n", "127.0.0.1"),
    ("another name (DNS rebinding)", "", "evil.example"),
], ids=lambda c: c[0])
def foreign(request):
    return request.param


async def test_the_door_refuses_pages_and_other_names(door, foreign):
    _, _, _, port, started = door
    _, extra, host = foreign
    got = await _http(port, f"GET /json/version HTTP/1.1\r\nHost: {host}:{port}\r\n{extra}\r\n".encode())
    assert got.startswith(b"HTTP/1.1 403") and not started


async def test_a_new_tab_needs_put(door):
    _, _, _, port, _ = door
    got = await _http(port, f"GET /json/new?about:blank HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    assert got.startswith(b"HTTP/1.1 405")


async def test_a_cut_closes_the_agent_and_holds_the_door_until_it_opens(door):
    keeper, fake, d, port, _ = door
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    writer.write(_masked(json.dumps({"id": 1, "method": "Target.getTargets"}).encode()))
    await _ws_message(reader)
    root_sessions = [s for c in keeper.clients for s in c.sessions]
    assert await d.cut() == 1
    assert keeper.clients == set() and keeper.state()["door"] == "closed"
    # cut, the connection hears why at each call; it ends when the door opens
    writer.write(_masked(json.dumps({"id": 2, "method": "Target.getTargets"}).encode()))
    opcode, data = await _ws_message(reader)
    answer = json.loads(data)
    assert answer["id"] == 2 and answer["error"]["message"].startswith("person_has_control")
    await asyncio.sleep(0.05)
    detached = [m["params"]["sessionId"] for m in fake.seen if m["method"] == "Target.detachFromTarget"]
    assert set(root_sessions) <= set(detached)
    # The port stays the keeper's (nobody else can listen there) and says why.
    for request in (f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
                    f"GET /devtools/browser/x HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: {SAMPLE_NONCE}\r\n\r\n"):
        got = await _http(port, request.encode())
        assert got.startswith(b"HTTP/1.1 503") and b"person_has_control" in got, got[:80]
    with socket.socket() as other, pytest.raises(OSError):
        other.bind(("127.0.0.1", port))
    assert keeper.clients == set()
    await d.open()
    opcode, data = await _ws_message(reader)
    assert opcode == 8 and struct.unpack(">H", data[:2])[0] == 1001  # "going away", not a broken line
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    assert keeper.state()["door"] == "open" and len(keeper.clients) == 1
    writer.close()


# ── the control socket ──────────────────────────────────────────────────


async def test_the_control_socket_is_for_its_user_alone(browser):
    keeper, fake = browser
    folder = tempfile.mkdtemp(prefix="pk", dir="/tmp")
    path = os.path.join(folder, "c.sock")

    class Screen:
        async def ensure(self):
            return None

    port = _free_port()
    d = keeper_mod.Door(keeper, Screen().ensure, port=port)
    await d.open()
    control = keeper_mod.Control(keeper, Screen(), d, path)
    await control.open()
    try:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b'{"op":"door","open":false}\n')
        assert json.loads(await reader.readline())["door"] == "closed"
        writer.write(b'{"op":"door","open":true}\n')
        assert json.loads(await reader.readline())["door"] == "open"
        writer.write(b'{"op":"nothing"}\n')
        assert json.loads(await reader.readline()) == {"type": "error", "reason": "bad_request"}
        writer.close()
    finally:
        control.server.close()
        await d.cut()
        os.unlink(path)
        os.rmdir(folder)


async def test_watching_starts_no_browser_and_a_stop_on_purpose_is_off():
    """ADR-122 §2: only the agent's browser tool starts the browser. A
    watcher hears ``off`` / ``no_page`` and then whatever comes by itself; a
    browser ended on purpose is ``off`` again, never started anew."""
    keeper = keeper_mod.Keeper()
    assert keeper.state()["screen"] == "off" and keeper.state()["reason"] == "no_page"
    folder = tempfile.mkdtemp(prefix="pk", dir="/tmp")
    path = os.path.join(folder, "c.sock")

    class Screen:
        def __init__(self):
            self.started, self.stopped = 0, 0

        async def ensure(self):
            self.started += 1
            keeper.set_screen("live")

        async def stop(self):
            self.stopped += 1
            keeper.set_screen("off")

    screen = Screen()
    d = keeper_mod.Door(keeper, screen.ensure, port=_free_port())
    control = keeper_mod.Control(keeper, screen, d, path)
    await control.open()
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b'{"op":"watch"}\n')
        first = json.loads(await reader.readline())
        assert first["screen"] == "off" and first["reason"] == "no_page" and first["width"] is None
        await asyncio.sleep(0.05)
        assert screen.started == 0, "a watcher starts no browser"
        await screen.ensure()  # the agent's browser tool knocks at the door
        assert json.loads(await reader.readline())["screen"] == "live"
        other_r, other_w = await asyncio.open_unix_connection(path)
        other_w.write(b'{"op":"stop"}\n')
        assert json.loads(await other_r.readline())["screen"] == "off"
        told = json.loads(await reader.readline())
        assert told["screen"] == "off" and told["reason"] == "no_page" and screen.stopped == 1
        writer.close()
        other_w.close()
    finally:
        control.server.close()
        os.unlink(path)
        os.rmdir(folder)


async def test_a_browser_ended_on_purpose_is_not_started_again(monkeypatch):
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=tempfile.gettempdir())
    again = []

    async def _again():
        again.append(1)

    monkeypatch.setattr(screen, "_again", _again)

    class Proc:
        returncode = None

        def kill(self):
            self.returncode = -9

        def terminate(self):
            self.returncode = -15

        async def wait(self):
            return self.returncode

    proc = Proc()
    screen.browser = proc
    keeper.set_screen("live")
    reader = asyncio.StreamReader()
    follow = asyncio.get_running_loop().create_task(screen._follow(proc, reader, open(os.devnull, "wb")))
    await screen.stop()
    reader.feed_eof()
    await asyncio.wait_for(follow, WAIT)
    await asyncio.sleep(0.05)
    assert again == [] and keeper.state()["screen"] == "off" and keeper.state()["reason"] == "no_page"


# ── who it runs as, and how Chromium is started ─────────────────────────


@pytest.fixture(params=["agent", "root"])
def wrong_user(request, monkeypatch):
    import pwd

    real = pwd.getpwuid(os.getuid())
    fake = type(real)((request.param,) + tuple(real)[1:])
    monkeypatch.setattr(keeper_mod.pwd, "getpwuid", lambda uid: fake)
    return request.param


def test_the_keeper_runs_only_as_user_screen(wrong_user, capsys):
    assert keeper_mod.main() == 2
    assert "runs only as user 'screen'" in capsys.readouterr().err


def test_chromium_speaks_only_over_its_pipe_with_its_sandbox_on():
    args = keeper_mod.chromium_args("/home/screen/browser", 1280, 800, "http://127.0.0.1:18080")
    assert "--remote-debugging-pipe" in args
    assert not any(a.startswith(("--remote-debugging-port", "--remote-debugging-address")) for a in args)
    assert not any(a in ("--no-sandbox", "--disable-setuid-sandbox", "--no-zygote") for a in args)
    assert "--proxy-server=http://127.0.0.1:18080" in args
    assert {"--no-first-run", "--no-default-browser-check"} <= set(args)
    assert any(a.startswith("--disable-features=") and "Translate" in a for a in args)


# ── the helper of interface B ──────────────────────────────────────────


JPEG = b"\xff\xd8\xff\xe0" + b"x" * 40 + b"\xff\xd9"

_FAKE_KEEPER = r"""
import json, os, socket, sys, time
path = sys.argv[1]
srv = socket.socket(socket.AF_UNIX); srv.bind(path); srv.listen(1)
conn, _ = srv.accept()
f = conn.makefile("rwb", buffering=0)
assert json.loads(f.readline())["op"] == "watch"
def say(m): f.write(json.dumps(m).encode() + b"\n")
say({"type": "state", "screen": "off", "reason": "no_page", "width": None, "height": None, "page": None})
say({"type": "state", "screen": "live", "reason": None, "width": 1280, "height": 800,
     "page": {"url": "https://example.org/", "title": "Example"}, "door": "open", "tabs": 1})
say({"type": "pointer", "x": 0.5, "y": 0.25, "click": True})
time.sleep(60)
"""

_FAKE_FFMPEG = r"""#!/bin/sh
echo "$HOME|$PYTHONPATH" > "$(dirname "$0")/ffmpeg-env"
# the same screen twice, then a change
printf '\377\330\377\340xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\377\331'
printf '\377\330\377\340xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\377\331'
printf '\377\330\377\340yy\377\331'
exec sleep 60
"""


def _messages(data: bytes) -> list[tuple[str, bytes]]:
    out = []
    while data:
        kind, n = chr(data[0]), int.from_bytes(data[1:5], "big")
        out.append((kind, data[5:5 + n]))
        data = data[5 + n:]
    return out


@pytest.fixture
def helper_rig():
    folder = tempfile.mkdtemp(prefix="ph", dir="/tmp")
    sock = os.path.join(folder, "control.sock")
    script = os.path.join(folder, "keeper.py")
    Path(script).write_text(_FAKE_KEEPER)
    ffmpeg = os.path.join(folder, "ffmpeg")
    Path(ffmpeg).write_text(_FAKE_FFMPEG)
    os.chmod(ffmpeg, 0o755)
    keeper = subprocess.Popen([sys.executable, "-I", script, sock])
    deadline = time.monotonic() + WAIT
    while not os.path.exists(sock) and time.monotonic() < deadline:
        time.sleep(0.02)
    # as `docker exec -u screen` gives it: the image's HOME, the agent's
    env = {"PATH": f"{folder}:/usr/bin:/bin", "PLACE_SCREEN_RUN": folder, "PLACE_SCREEN_FFMPEG": ffmpeg,
           "HOME": "/home/agent", "PYTHONPATH": "/home/agent/lib"}
    yield folder, env
    keeper.kill()
    keeper.wait()
    for name in os.listdir(folder):
        os.unlink(os.path.join(folder, name))
    os.rmdir(folder)


def _helper(env: dict, stdin=subprocess.PIPE) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-I", str(BRIDGE / "place_screen.py")], stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)


def _read_until(proc, count: int) -> list[tuple[str, bytes]]:
    data = b""
    deadline = time.monotonic() + WAIT
    os.set_blocking(proc.stdout.fileno(), False)
    while time.monotonic() < deadline:
        chunk = proc.stdout.read()
        if chunk:
            data += chunk
            try:
                got = _messages(data)
                if len(got) >= count:
                    return got
            except IndexError:
                pass
        time.sleep(0.02)
    raise AssertionError(f"only {data!r}")


def test_the_helper_speaks_interface_b_and_ends_when_stdin_closes(helper_rig):
    folder, env = helper_rig
    proc = _helper(env)
    got = _read_until(proc, 6)
    kinds = [k for k, _ in got]
    states = [json.loads(b) for k, b in got if k == "J" and json.loads(b)["type"] == "state"]
    assert all(s["screen"] in ("off", "starting", "live", "failed") for s in states)
    assert {"screen": "off", "reason": "no_page"}.items() <= next(s for s in states if s["screen"] == "off").items()
    assert not any(s["screen"] == "starting" for s in states), "the helper starts nothing and says no start"
    first_live = next(s for s in states if s["screen"] == "live")
    assert first_live["width"] is None, "no size before there is a picture"
    assert states[-1]["width"] == 1280 and states[-1]["page"] == {"url": "https://example.org/", "title": "Example"}
    assert [b for k, b in got if k == "F"] == [JPEG, b"\xff\xd8\xff\xe0yy\xff\xd9"], "only changes"
    pointer = next(json.loads(b) for k, b in got if k == "J" and json.loads(b)["type"] == "pointer")
    assert pointer == {"type": "pointer", "x": 0.5, "y": 0.25, "click": True}
    proc.stdin.close()
    assert proc.wait(WAIT) == 0
    import pwd
    home = pwd.getpwuid(os.getuid()).pw_dir
    assert Path(folder, "ffmpeg-env").read_text().strip() == f"{home}|", "ffmpeg never gets the agent's home"
    out = subprocess.run(["pgrep", "-f", os.path.join(folder, "ffmpeg")], capture_output=True)
    assert out.returncode == 1, "ffmpeg ended with the helper"


def test_without_a_keeper_it_says_why_and_never_ends_with_1(helper_rig):
    folder, env = helper_rig
    env = {**env, "PLACE_SCREEN_RUN": os.path.join(folder, "nothing")}
    proc = _helper(env)  # stdin stays open: MC watches
    kind, body = _read_until(proc, 1)[-1]
    assert kind == "J" and json.loads(body)["reason"] == "no_keeper"
    assert proc.wait(WAIT) not in (1, 126, 127)  # MC reads those as "not in this image"
    proc.stdin.close()


def test_the_helper_splits_a_stream_into_whole_pictures():
    buf = bytearray(b"junk" + JPEG + JPEG[:10])
    assert helper_mod.split_jpegs(buf) == [JPEG] and bytes(buf) == JPEG[:10]
    buf += JPEG[10:]
    assert helper_mod.split_jpegs(buf) == [JPEG] and buf == bytearray()


def test_the_helper_grabs_at_most_five_pictures_a_second_and_only_changes():
    cmd = helper_mod.ffmpeg_command()
    assert cmd[cmd.index("-framerate") + 1] == "5"
    assert "mpdecimate" not in " ".join(cmd), "it holds a still screen back: no first picture"
    assert "-nostdin" in cmd


def test_the_helper_reads_the_framebuffer_file_not_the_display():
    """No x11grab: without MIT-SHM it got no picture at all, and with it its
    segment was open to the agent (both measured). The display's framebuffer
    file is read anew for each picture (ffmpeg opens it each time, measured)."""
    cmd = helper_mod.ffmpeg_command()
    assert "x11grab" not in cmd
    assert cmd[cmd.index("-i") + 1] == os.path.join(helper_mod.RUN_DIR, "fb", "Xvfb_screen0")
    before = cmd[:cmd.index("-i")]
    pairs = [before[i:i + 2] for i in range(len(before) - 1)]
    assert ["-f", "image2"] in pairs and ["-loop", "1"] in pairs and ["-c:v", "xwd"] in pairs


# ── the image ───────────────────────────────────────────────────────────


def test_the_image_has_the_screen_user_and_only_it_may_run_the_browser():
    text = " ".join((BRIDGE / "Dockerfile").read_text().split(" "))
    flat = " ".join(text.split())
    for piece in ("xvfb", "chromium", "fonts-noto-color-emoji", "fonts-wqy-microhei", "ffmpeg", "useradd",
                  "dpkg-statoverride", "/usr/lib/chromium/chromium", "/usr/bin/Xvfb",
                  "place_screen_keeper.py /usr/local/bin/place-screen-keeper",
                  "place_screen.py /usr/local/bin/place-screen", "/run/place-screen"):
        assert piece in flat, piece
    users = [line.split()[1] for line in text.splitlines() if line.startswith("USER ")]
    assert users[-1] == "agent", "the place still runs as the agent"



# ── ADR-122: what a prompt-injected agent must not reach ────────────────
# The browser runs as `screen` and does what the agent says over CDP, so
# whatever `screen` can read or write must not become the agent's way back in.


# 1. The display: only `screen` may connect, the cookie is the second lock.

_FAKE_XVFB = r"""
import os, socket, sys, time
path = os.path.join(os.environ["FAKE_X11_DIR"], "X" + sys.argv[1].lstrip(":"))
s = socket.socket(socket.AF_UNIX); s.bind(path); os.chmod(path, 0o777); s.listen(4)
open(os.path.join(os.path.dirname(os.environ["FAKE_X11_DIR"]), "argv"), "w").write("\n".join(sys.argv[1:]))
os.chmod(os.path.dirname(path), 0o1777)  # as the real one does (measured: drwxrwxrwt after its start)
time.sleep(60)
"""


def _fb_root(folder: str) -> str:
    """A stand-in for /dev/shm: open to all, as that one is."""
    root = os.path.join(folder, "shm")
    os.makedirs(root, exist_ok=True)
    os.chmod(root, 0o1777)
    return root


# A folder of `screen` that others could enter is closed again by its owner
# (the real Xvfb opens it on every start); only a folder that is not its own
# is refused.
@pytest.fixture(params=[(0o700, None), (0o755, None), (0o1777, None)],
                ids=["own_folder", "own_folder_others_can_enter", "own_folder_the_display_opened"])
def x11(request, tmp_path_factory):
    mode, reason = request.param
    folder = tempfile.mkdtemp(prefix="px", dir="/tmp")
    x11_dir = os.path.join(folder, "x")
    os.mkdir(x11_dir)
    os.chmod(x11_dir, mode)
    script = os.path.join(folder, "xvfb")
    Path(script).write_text(f"#!{sys.executable}\n" + _FAKE_XVFB)
    os.chmod(script, 0o755)
    yield folder, x11_dir, script, reason
    subprocess.run(["rm", "-rf", folder])


async def test_the_display_socket_is_only_for_screen(x11, monkeypatch):
    folder, x11_dir, script, reason = x11
    monkeypatch.setenv("FAKE_X11_DIR", x11_dir)
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=folder, xvfb=script, x11_dir=x11_dir, fb_root=_fb_root(folder))
    monkeypatch.setattr(screen, "env", lambda: {**os.environ, "FAKE_X11_DIR": x11_dir})
    try:
        if reason is None:
            await screen._start_display()
            sock = os.path.join(x11_dir, "X1")
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600, "only its owner may connect"
            assert stat.S_IMODE(os.stat(x11_dir).st_mode) == 0o700
            argv = Path(folder, "argv").read_text().split("\n")
            # No shared memory: ffmpeg's x11grab would take a segment of mode
            # 0777 in the IPC namespace the agent shares (measured)
            assert "-extension" in argv and argv[argv.index("-extension") + 1] == "MIT-SHM"
            for listen in ("tcp", "local"):
                assert ["-nolisten", listen] in [argv[i:i + 2] for i in range(len(argv) - 1)]
            # The picture comes from the display's framebuffer file instead
            # (ffmpeg's x11grab got no picture without MIT-SHM, measured): in
            # memory, in a folder of a random name that only screen may enter,
            # and found by the helper through screen's own run folder.
            fb = argv[argv.index("-fbdir") + 1]
            assert os.path.dirname(fb) == _fb_root(folder) and os.path.basename(fb).startswith("place-screen-")
            assert stat.S_IMODE(os.stat(fb).st_mode) == 0o700 and os.stat(fb).st_uid == os.getuid()
            assert os.path.realpath(os.path.join(folder, "fb")) == os.path.realpath(fb)
            await screen.stop()
            assert not os.path.exists(fb), "the pictures of a display that ended are gone"
        else:
            with pytest.raises(keeper_mod.CdpError) as got:
                await screen._start_display()
            assert str(got.value) == reason
    finally:
        if screen.xvfb is not None and screen.xvfb.returncode is None:
            screen.xvfb.kill()
            await screen.xvfb.wait()


def test_the_image_gives_the_display_folder_to_screen_alone():
    text = " ".join((BRIDGE / "Dockerfile").read_text().split())
    assert "install -d -o screen -g screen -m 700 /tmp/.X11-unix" in text
    assert "-m 1777 /tmp/.X11-unix" not in text
    assert keeper_mod.X11_DIR == "/tmp/.X11-unix"


# 2. Writing as `screen`: the programs start isolated, downloads go to one folder.


@pytest.fixture(params=["place_screen_keeper.py", "place_screen.py"])
def program(request):
    return BRIDGE / request.param


def test_the_programs_start_isolated(program, tmp_path):
    """A usercustomize.py or sitecustomize.py that a download put where
    Python looks must never run as `screen`."""
    shebang = program.read_text().splitlines()[0]
    assert shebang == "#!/usr/bin/python3 -I", shebang
    home = tmp_path / "home"
    site = home / ".local" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    site.mkdir(parents=True)
    marker = tmp_path / "ran"
    for name in ("usercustomize.py", "sitecustomize.py"):
        (site / name).write_text(f"open({str(marker)!r}, 'a').write('{name}')\n")
    path_dir = tmp_path / "path"
    path_dir.mkdir()
    (path_dir / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'a').write('pythonpath')\n")
    args = shebang[2:].split()[1:]  # what the kernel passes after the interpreter
    env = {"HOME": str(home), "PYTHONPATH": str(path_dir), "PYTHONUSERBASE": str(home / ".local"),
           "PATH": "/usr/bin:/bin", "PLACE_SCREEN_RUN": str(tmp_path / "none")}
    subprocess.run([sys.executable, *args, str(program), "--version"], env=env, stdin=subprocess.DEVNULL,
                   capture_output=True, timeout=30)
    assert not marker.exists(), marker.read_text()


@pytest.fixture(params=[
    ("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": "/home/screen/.local/lib/python3.11/site-packages"}),
    ("Browser.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": "/workspace", "eventsEnabled": True}),
    ("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": "/run/place-screen"}),
    ("Browser.setDownloadBehavior", {"behavior": "allow"}),
], ids=["into_site_packages", "allow_and_name", "page_into_run_dir", "no_path"])
def download(request):
    return request.param


async def test_every_download_goes_to_the_one_folder(browser, download):
    keeper, fake = browser
    method, params = download
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 40, "method": method, "params": dict(params)})
    assert "result" in await a.answer(40)
    sent = [m for m in fake.seen if m["method"] == method][-1]["params"]
    assert sent["downloadPath"] == keeper_mod.DOWNLOADS == "/downloads"
    assert sent["behavior"] == params["behavior"] and sent.get("eventsEnabled") == params.get("eventsEnabled")


@pytest.fixture
async def files(browser, tmp_path, monkeypatch):
    """`screen` here is the test's own user. Files count by where they really
    are (a bind mount shows every file as the reader's own), and in the
    shared temp folder by their owner."""
    keeper, fake = browser
    root = tmp_path.resolve()
    workspace, downloads, tmp, run = (root / n for n in ("workspace", "downloads", "tmp", "run"))
    for d in (workspace, downloads, tmp, run):
        d.mkdir()
    monkeypatch.setattr(keeper, "downloads", str(downloads))
    monkeypatch.setattr(keeper, "staging", str(root / "staging"))
    monkeypatch.setattr(keeper, "upload_roots", (str(workspace), str(downloads)))
    monkeypatch.setattr(keeper, "shared_tmp", str(tmp))
    secret = run / "xauthority"
    secret.write_bytes(b"cookie")
    (workspace / "innocent.txt").symlink_to(secret)
    (workspace / "notes.txt").write_text("the agent's own notes")
    (downloads / "report.pdf").write_bytes(b"%PDF-1.4 report")
    (tmp / "screens-temp").write_bytes(b"browser temp")
    return keeper, fake, {
        "screens_own": str(secret), "link_to_it": str(workspace / "innocent.txt"),
        "screens_temp_file": str(tmp / "screens-temp"), "outside": "/etc/hosts",
        "missing": str(workspace / "nothing"),
        "work_file": str(workspace / "notes.txt"), "a_download": str(downloads / "report.pdf")}


@pytest.fixture(params=["DOM.setFileInputFiles", "Input.dispatchDragEvent"])
def file_method(request):
    return request.param


def _file_call(method: str, path: str) -> dict:
    if method == "DOM.setFileInputFiles":
        return {"files": [path], "backendNodeId": 7}
    return {"type": "drop", "x": 5, "y": 5, "data": {"items": [], "files": [path], "dragOperationsMask": 1}}


def _files_sent(fake, method: str) -> list[str]:
    params = [m for m in fake.seen if m["method"] == method][-1]["params"]
    return params["files"] if method == "DOM.setFileInputFiles" else params["data"]["files"]


@pytest.fixture(params=["screens_own", "link_to_it", "screens_temp_file", "outside", "missing"])
def foreign_file(request):
    return request.param


async def test_a_file_of_screen_is_never_given_to_a_page(files, file_method, foreign_file):
    keeper, fake, paths = files
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 50, "method": file_method, "params": _file_call(file_method, paths[foreign_file])})
    answer = await a.answer(50)
    assert answer["error"]["message"].startswith("file_refused"), answer
    assert not any(m["method"] == file_method for m in fake.seen)


@pytest.fixture(params=["a_download", "work_file"])
def own_file(request):
    return request.param


async def test_the_agents_own_files_and_downloads_go_as_a_copy(files, file_method, own_file):
    keeper, fake, paths = files
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 51, "method": file_method, "params": _file_call(file_method, paths[own_file])})
    assert "result" in await a.answer(51)
    (sent,) = _files_sent(fake, file_method)
    assert sent.startswith(keeper.staging + "/") and os.path.basename(sent) == os.path.basename(paths[own_file])
    assert Path(sent).read_bytes() == Path(paths[own_file]).read_bytes()


@pytest.fixture(params=[
    ("Network.loadNetworkResource", {"frameId": "F", "url": "file:///run/place-screen/xauthority",
                                     "options": {"disableCache": True, "includeCredentials": False}}),
    ("Extensions.loadUnpacked", {"path": "/workspace/ext"}),
    ("PWA.install", {"manifestId": "x", "installUrlOrBundleUrl": "file:///workspace/x"}),
    ("Page.handleFileChooser", {"action": "accept", "files": ["/run/place-screen/xauthority"]}),
], ids=lambda c: c[0])
def refused_call(request):
    return request.param


async def test_calls_that_read_files_or_start_something_are_refused(browser, refused_call):
    keeper, fake = browser
    method, params = refused_call
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 60, "method": method, "params": params})
    answer = await a.answer(60)
    assert "error" in answer and not any(m["method"] == method for m in fake.seen)


async def test_a_network_resource_over_http_still_passes(browser):
    keeper, fake = browser
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 61, "method": "Network.loadNetworkResource",
                                  "params": {"frameId": "F", "url": "https://example.org/a.js", "options": {}}})
    assert "result" in await a.answer(61)


def test_a_policy_of_root_holds_the_same_lines_in_the_browsers_own_ui():
    policy = json.loads((BRIDGE / "place-screen-policy.json").read_text())
    assert policy["DownloadDirectory"] == keeper_mod.DOWNLOADS
    assert policy["PromptForDownloadLocation"] is False
    assert policy["AllowFileSelectionDialogs"] is False
    # Not DeveloperToolsAvailability 2: it forbids CDP attaching to a page too
    # ("Not allowed", measured), which is how the agent works. Its pages are blocked instead.
    assert policy.get("DeveloperToolsAvailability", 0) != 2
    for blocked in ("file://*", "chrome://*", "devtools://*"):
        assert blocked in policy["URLBlocklist"]
    text = " ".join((BRIDGE / "Dockerfile").read_text().split())
    assert "place-screen-policy.json /etc/chromium/policies/managed/place-screen.json" in text
    assert "install -d -o screen -g agent -m 2750 /downloads" in text


# 4. A big message from a client does not stop the keeper.


def _mask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


async def test_a_big_message_is_unmasked_at_once_and_too_big_is_refused():
    payload = os.urandom(keeper_mod.MAX_CLIENT_MESSAGE - 64)
    mask = os.urandom(4)
    frame = struct.pack(">BBQ", 0x82, 0x80 | 127, len(payload)) + mask + _mask(payload, mask)
    reader = asyncio.StreamReader(limit=2 ** 30)
    reader.feed_data(frame)
    reader.feed_eof()
    t0 = time.monotonic()
    got = await keeper_mod.ws_read(reader, None)
    assert got == payload and time.monotonic() - t0 < 1.0, time.monotonic() - t0
    assert 8 * 1024 * 1024 <= keeper_mod.MAX_CLIENT_MESSAGE <= 32 * 1024 * 1024
    reader = asyncio.StreamReader()
    reader.feed_data(struct.pack(">BBQ", 0x82, 0x80 | 127, keeper_mod.MAX_CLIENT_MESSAGE + 1) + mask)
    reader.feed_eof()
    assert await keeper_mod.ws_read(reader, None) is None


# ── an allow-list, not a block-list (ADR-122 §2) ────────────────────────
#
# A fresh reader went around the block-list twice: Target.exposeDevToolsProtocol
# gave a page script the whole browser, also after the cut, and
# Target.attachToTarget with flatten false plus Target.sendMessageToTarget
# carried calls the keeper never looked at. Only what omp's browser tool
# really uses passes.

#: What real runs in a place sent (recording of 2026-12-26: open, read, fill,
#: click, type, scroll, screenshot, upload, download, two tabs, a dialog, a
#: script in the page). OMP.claimTarget and WebMCP.enable are omp's own
#: names that Chromium does not know either; they are refused there too.
RECORDED = {
    "Accessibility.getFullAXTree", "Audits.enable", "Browser.getVersion", "Browser.setDownloadBehavior",
    "DOM.describeNode", "DOM.resolveNode", "DOM.setFileInputFiles", "Input.dispatchKeyEvent",
    "Input.dispatchMouseEvent", "Log.enable", "Network.enable", "Network.setUserAgentOverride",
    "Page.addScriptToEvaluateOnNewDocument", "Page.captureScreenshot", "Page.createIsolatedWorld", "Page.enable",
    "Page.getFrameTree", "Page.handleJavaScriptDialog", "Page.navigate", "Page.setLifecycleEventsEnabled",
    "Page.startScreencast", "Page.stopScreencast", "Performance.enable", "Runtime.addBinding",
    "Runtime.callFunctionOn", "Runtime.enable", "Runtime.evaluate", "Runtime.getProperties", "Runtime.releaseObject",
    "Runtime.runIfWaitingForDebugger", "Target.attachToTarget", "Target.createTarget", "Target.detachFromTarget",
    "Target.getBrowserContexts", "Target.setAutoAttach", "Target.setDiscoverTargets",
}

#: What omp's browser tool sends itself (its source, version 18.14.2), when
#: it drives a browser at an address.
OMP_DIRECT = {
    "Browser.getVersion", "Browser.setDownloadBehavior", "DOM.setFileInputFiles", "Emulation.setUserAgentOverride",
    "Fetch.disable", "Network.enable", "Network.setUserAgentOverride", "Page.enable", "Page.handleJavaScriptDialog",
    "Page.setInterceptFileChooserDialog", "Page.startScreencast", "Page.stopScreencast", "Page.screencastFrameAck",
    "Page.stopLoading", "Runtime.callFunctionOn", "Runtime.enable", "Runtime.disable", "Target.activateTarget",
    "Target.attachToTarget", "Target.closeTarget", "Target.createTarget", "Target.detachFromTarget",
    "Target.getBrowserContexts", "Target.getTargetInfo", "Target.getTargets", "Target.setAutoAttach",
    "Target.setDiscoverTargets",
}


def test_the_list_holds_what_omp_really_uses():
    allowed = keeper_mod.load_allowed(BRIDGE / "place-screen-allowed-methods.txt")
    assert RECORDED <= allowed, sorted(RECORDED - allowed)
    assert OMP_DIRECT <= allowed, sorted(OMP_DIRECT - allowed)
    assert all(m.count(".") == 1 and m.split(".")[0][:1].isupper() for m in allowed)
    assert keeper_mod.Keeper().allowed == allowed  # the keeper uses the file next to it
    text = " ".join((BRIDGE / "Dockerfile").read_text().split())
    assert f"place-screen-allowed-methods.txt {keeper_mod.ALLOW_FILE}" in text


def test_without_its_list_the_keeper_lets_nothing_through(tmp_path):
    assert keeper_mod.load_allowed(tmp_path / "missing.txt") == frozenset()


@pytest.fixture(params=[
    ("Target.exposeDevToolsProtocol", {"targetId": "TAB", "bindingName": "cdp"}),
    ("Target.sendMessageToTarget", {"sessionId": "OWN", "message": '{"id":1,"method":"DOM.setFileInputFiles"}'}),
    ("Target.attachToBrowserTarget", {}),
    ("Target.openDevTools", {"targetId": "TAB"}),
    ("Target.createBrowserContext", {}),
    ("Browser.grantPermissions", {"permissions": ["geolocation"]}),
    ("Browser.setPermission", {"permission": {"name": "notifications"}, "setting": "granted"}),
    ("Page.setWebLifecycleState", {"state": "frozen"}),
    ("Network.emulateNetworkConditions", {"offline": True, "latency": 0, "downloadThroughput": -1,
                                          "uploadThroughput": -1}),
    ("Input.setIgnoreInputEvents", {"ignore": True}),
    ("Security.setIgnoreCertificateErrors", {"ignore": True}),
    ("Storage.getCookies", {}),
    ("SystemInfo.getProcessInfo", {}),
    ("Tracing.start", {}),
    ("ServiceWorker.enable", {}),
    ("Extensions.loadUnpacked", {"path": "/workspace/ext"}),
    ("PWA.install", {"manifestId": "x", "installUrlOrBundleUrl": "file:///workspace/x"}),
    ("Page.handleFileChooser", {"action": "accept", "files": ["/run/place-screen/xauthority"]}),
    ("Nothing.known", {}),
], ids=lambda c: c[0])
def not_on_the_list(request):
    return request.param


async def test_whatever_is_not_on_the_list_is_refused_by_name(browser, not_on_the_list):
    keeper, fake = browser
    method, params = not_on_the_list
    a = await _agent(keeper)
    (tab,) = [t for t, i in keeper.targets.items() if keeper_mod.is_tab(i)]
    params = {k: (tab if v == "TAB" else a.client.root if v == "OWN" else v) for k, v in params.items()}
    before = len(fake.seen)  # the keeper's own attachToBrowserTarget for this connection is older
    for session in (None, a.client.root):
        their_id = 80 if session is None else 81
        keeper.from_client(a.client, {"id": their_id, "method": method, "params": params,
                                      **({"sessionId": session} if session else {})})
        answer = await a.answer(their_id)
        assert method in answer["error"]["message"], answer
    assert not any(m["method"] == method for m in fake.seen[before:])


@pytest.fixture(params=[
    ("Target.attachToTarget", {"targetId": "TAB", "flatten": False}),
    ("Target.attachToTarget", {"targetId": "TAB"}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": "true"}),
], ids=["attach_flatten_false", "attach_without_flatten", "auto_attach_without_flatten", "flatten_as_text"])
def not_flat(request):
    return request.param


async def test_sessions_only_in_the_open_where_the_keeper_sees_every_call(browser, not_flat):
    """Without flatten the browser carries a session's calls inside
    Target.sendMessageToTarget and its answers inside events: past the keeper."""
    keeper, fake = browser
    method, params = not_flat
    a = await _agent(keeper)
    (tab,) = [t for t, i in keeper.targets.items() if keeper_mod.is_tab(i)]
    params = {k: (tab if v == "TAB" else v) for k, v in params.items()}
    keeper.from_client(a.client, {"id": 82, "method": method, "params": params})
    answer = await a.answer(82)
    assert "flatten" in answer["error"]["message"] and method in answer["error"]["message"]
    assert not any(m["method"] == method for m in fake.seen if m.get("sessionId") == a.client.root)
    keeper.from_client(a.client, {"id": 83, "method": method, "params": {**params, "flatten": True}})
    assert "result" in await a.answer(83)


@pytest.fixture(params=[
    ("Target.detachFromTarget", {"sessionId": "OTHER"}, "sessionId"),
    ("Target.attachToTarget", {"targetId": "BROWSER", "flatten": True}, "targetId"),
    ("Target.attachToTarget", {"targetId": "WORKER", "flatten": True}, "targetId"),
    ("Target.activateTarget", {"targetId": "nothing"}, "targetId"),
    ("Target.getTargetInfo", {"targetId": "BROWSER"}, "targetId"),
    ("Target.closeTarget", {"targetId": "WORKER"}, "targetId"),
    ("Target.createTarget", {"url": "about:blank", "browserContextId": "ELSEWHERE"}, "browserContextId"),
], ids=lambda c: f"{c[0]}-{c[2]}-{next(iter(c[1].values()))}")
def foreign_param(request):
    return request.param


async def test_ids_in_the_parameters_are_the_connections_own_or_a_tab(browser, foreign_param):
    keeper, fake = browser
    method, params, name = foreign_param
    a, other = await _agent(keeper), await _agent(keeper)
    keeper.targets["B0"] = {"targetId": "B0", "type": "browser", "url": ""}
    keeper.targets["W0"] = {"targetId": "W0", "type": "service_worker", "url": "https://example.org/sw.js"}
    swap = {"OTHER": other.client.root, "BROWSER": "B0", "WORKER": "W0"}
    params = {k: swap.get(v, v) for k, v in params.items()}
    before = len(fake.seen)
    keeper.from_client(a.client, {"id": 84, "method": method, "params": params})
    answer = await a.answer(84)
    assert name in answer["error"]["message"] and method in answer["error"]["message"], answer
    assert not any(m["method"] == method for m in fake.seen[before:])


async def test_the_connections_own_targets_and_every_tab_still_pass(browser):
    keeper, fake = browser
    a = await _agent(keeper)
    (tab,) = [t for t, i in keeper.targets.items() if keeper_mod.is_tab(i)]
    keeper.from_client(a.client, {"id": 85, "method": "Target.attachToTarget",
                                  "params": {"targetId": tab, "flatten": True}})
    session = (await a.answer(85))["result"]["sessionId"]
    # a frame of the tab, attached to automatically: the connection's own
    fake._emit({"method": "Target.attachedToTarget", "sessionId": session,
                "params": {"sessionId": "S-frame", "targetInfo": {"targetId": "F1", "type": "iframe", "url": "https://a.example/"},
                           "waitingForDebugger": False}})
    await asyncio.sleep(0.02)
    for n, (method, params) in enumerate([
            ("Target.getTargetInfo", {"targetId": "F1"}),
            ("Target.activateTarget", {"targetId": tab}),
            ("Target.detachFromTarget", {"sessionId": "S-frame"}),
            ("Target.createTarget", {"url": "about:blank", "browserContextId": "CTX"})]):
        if "browserContextId" in params:
            keeper.targets[tab]["browserContextId"] = "CTX"
        keeper.from_client(a.client, {"id": 86 + n, "method": method, "params": params})
        assert "result" in await a.answer(86 + n), (method, a.got[-1])


@pytest.fixture(params=["file:///etc/passwd", "FILE:///run/place-screen/xauthority", "chrome://settings",
                        "javascript:alert(1)", "devtools://devtools/bundled/inspector.html",
                        "view-source:https://example.org", "chrome-extension://abc/x.html", "about:settings",
                        "ws://127.0.0.1:9222/devtools/browser/x", "filesystem:https://a.example/x"])
def bad_url(request):
    return request.param


@pytest.fixture(params=["Page.navigate", "Target.createTarget", "Fetch.continueRequest"])
def url_method(request):
    return request.param


async def test_pages_only_go_to_the_web(browser, bad_url, url_method):
    keeper, fake = browser
    a = await _agent(keeper)
    params = {"url": bad_url} if url_method != "Fetch.continueRequest" else {"requestId": "r1", "url": bad_url}
    keeper.from_client(a.client, {"id": 90, "method": url_method, "params": params,
                                  **({"sessionId": a.client.root} if url_method != "Target.createTarget" else {})})
    answer = await a.answer(90)
    assert "url" in answer["error"]["message"] and url_method in answer["error"]["message"], answer
    assert not any(m["method"] == url_method for m in fake.seen)


@pytest.fixture(params=["https://example.org/a?b#c", "http://127.0.0.1:8080/lager.html", "about:blank",
                        "data:text/html,<p>hi</p>", "blob:https://example.org/1234", ""])
def web_url(request):
    return request.param


async def test_the_web_and_blank_pages_pass(browser, web_url, url_method):
    url = web_url
    keeper, fake = browser
    a = await _agent(keeper)
    params = {"url": url} if url_method != "Fetch.continueRequest" else {"requestId": "r1", **({"url": url} if url else {})}
    if url == "" and url_method == "Page.navigate":
        return  # Chromium itself refuses an empty address
    keeper.from_client(a.client, {"id": 91, "method": url_method, "params": params,
                                  **({"sessionId": a.client.root} if url_method != "Target.createTarget" else {})})
    assert "result" in await a.answer(91), a.got[-1]


async def test_a_new_tab_at_the_door_only_goes_to_the_web(door):
    keeper, fake, d, port, _ = door
    got = await _http(port, f"PUT /json/new?file:///run/place-screen/xauthority HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    assert got.startswith(b"HTTP/1.1 409") and b"url" in got
    assert not any(m["method"] == "Target.createTarget" for m in fake.seen if m["params"].get("url", "").startswith("file"))


async def test_each_refused_name_is_logged_once_without_its_contents(browser, caplog):
    keeper, fake = browser
    a = await _agent(keeper)
    caplog.set_level("INFO", logger="place-screen-keeper")
    for n in range(3):
        keeper.from_client(a.client, {"id": 100 + n, "method": "Target.exposeDevToolsProtocol",
                                      "params": {"targetId": "secret-value"}})
        await a.answer(100 + n)
    keeper.from_client(a.client, {"id": 110, "method": "Storage.getCookies", "params": {}})
    await a.answer(110)
    lines = [r.getMessage() for r in caplog.records if "not_allowed" in r.getMessage()]
    assert len(lines) == 2, lines
    assert "Target.exposeDevToolsProtocol" in lines[0] and "Storage.getCookies" in lines[1]
    assert not any("secret-value" in r.getMessage() for r in caplog.records)


# ── the cut ends what a connection left behind ──────────────────────────


class SlowDetach(FakeBrowser):
    """Holds its answers to Target.detachFromTarget until told."""

    def __init__(self, keeper) -> None:
        super().__init__(keeper)
        self.held: list[dict] = []
        self.hold = True

    def receive(self, raw: bytes) -> None:
        msg = json.loads(raw)
        if msg["method"] == "Target.detachFromTarget" and self.hold:
            self.seen.append(msg)
            self.held.append(msg)
            return
        super().receive(raw)

    def release(self) -> None:
        self.hold = False
        for msg in self.held:
            self.seen.remove(msg)
            self.receive(json.dumps(msg).encode())
        self.held.clear()


async def test_the_person_gets_in_only_after_every_session_is_detached():
    """Interception, scripts for new documents, emulation: Chromium ends them
    with the session (measured in a place). So the cut is not done until the
    browser has detached each one; before that the agent could still catch
    the person's requests."""
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = SlowDetach(keeper)
    keeper.screen = "live"
    tab = fake.open_tab("https://example.org/")
    await asyncio.sleep(0.01)
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 1, "method": "Target.attachToTarget", "params": {"targetId": tab, "flatten": True}})
    await a.answer(1)
    sessions = set(a.client.sessions)
    cut = asyncio.get_running_loop().create_task(keeper.cut())
    await asyncio.sleep(0.1)
    assert not cut.done(), "the cut must wait for the browser"
    assert {m["params"]["sessionId"] for m in fake.held} == sessions
    fake.release()
    assert await asyncio.wait_for(cut, WAIT) == 1


async def test_a_cut_the_browser_does_not_confirm_has_failed_and_can_be_asked_again(monkeypatch):
    """It must not hang, and it must not say "closed" either: the agent may
    still be attached, so no person may be let in."""
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.2)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = SlowDetach(keeper)
    keeper.screen = "live"
    fake.open_tab("about:blank")
    await _agent(keeper)
    t0 = time.monotonic()
    with pytest.raises(keeper_mod.CdpError, match="cut_unconfirmed"):
        await keeper.cut()
    assert time.monotonic() - t0 < 2.0
    assert keeper.door_open is False
    fake.release()
    assert await keeper.cut() == 0


async def test_a_cut_also_waits_for_a_connection_that_ended_just_before_it():
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = SlowDetach(keeper)
    keeper.screen = "live"
    fake.open_tab("about:blank")
    a = await _agent(keeper)
    keeper.close_client(a.client)  # the agent hung up by itself
    cut = asyncio.get_running_loop().create_task(keeper.cut())
    await asyncio.sleep(0.1)
    assert not cut.done()
    fake.release()
    assert await asyncio.wait_for(cut, WAIT) == 0


async def test_the_control_socket_says_that_a_cut_was_not_confirmed(browser):
    keeper, _ = browser

    class NoCut:
        async def cut(self):
            raise keeper_mod.CdpError(keeper_mod.CUT_UNCONFIRMED)

    folder = tempfile.mkdtemp(prefix="pk", dir="/tmp")
    path = os.path.join(folder, "c.sock")
    control = keeper_mod.Control(keeper, None, NoCut(), path)
    await control.open()
    try:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b'{"op":"door","open":false}\n')
        assert json.loads(await reader.readline()) == {"type": "error", "reason": "cut_unconfirmed"}
        writer.write(b'{"op":"state"}\n')
        assert json.loads(await reader.readline())["type"] == "state"  # the line stays usable
        writer.close()
    finally:
        control.server.close()
        os.unlink(path)
        os.rmdir(folder)


# ── a connection that does not read ─────────────────────────────────────


async def test_a_connection_that_does_not_read_is_closed_before_the_keeper_grows(door, monkeypatch):
    """Measured by the reader: 27 to 75 MB in 12 s, without end."""
    keeper, fake, d, port, _ = door
    monkeypatch.setattr(keeper_mod, "MAX_CLIENT_QUEUE", 1024 * 1024)
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    await asyncio.sleep(0.05)
    (client,) = keeper.clients
    big = "x" * (256 * 1024)
    most = 0
    for _ in range(400):  # 100 MiB if nothing stopped it
        keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": client.root,
                                        "params": {"v": big}}).encode())
        most = max(most, client.queued)
        await asyncio.sleep(0)
        if client.closed:
            break
    assert client.closed and client not in keeper.clients
    assert most <= keeper_mod.MAX_CLIENT_QUEUE + len(big) + 4096, most
    writer.close()


def test_the_browser_and_the_display_go_before_the_keeper(tmp_path):
    """The memory killer takes the biggest score first: the browser and the
    display raise theirs, the keeper stays small and at 0."""
    score = tmp_path / "oom_score_adj"
    score.write_text("0")
    keeper_mod.child_limits(str(score))
    assert int(score.read_text()) >= 300
    assert 4 * 1024 * 1024 <= keeper_mod.MAX_CLIENT_QUEUE <= 64 * 1024 * 1024


# ── a door somebody else holds ──────────────────────────────────────────


async def test_a_taken_door_is_said_refuses_a_take_over_and_comes_back_when_free(monkeypatch):
    """If the keeper ended, the port was free until the minute loop starts it
    again: the agent may hold it then. The keeper says so, gives no take-over
    (there is nothing of the agent to cut), and takes the port when it is free."""
    monkeypatch.setattr(keeper_mod, "DOOR_RETRY_S", 0.05)
    keeper = keeper_mod.Keeper()
    port = _free_port()
    squatter = socket.socket()
    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    squatter.bind(("127.0.0.1", port))
    squatter.listen()
    folder = tempfile.mkdtemp(prefix="pk", dir="/tmp")
    path = os.path.join(folder, "c.sock")

    class Screen:
        started = 0

        async def ensure(self):
            self.started += 1
            keeper.set_screen("live")

    screen = Screen()
    d = keeper_mod.Door(keeper, screen.ensure, port=port)
    await d.start()
    control = keeper_mod.Control(keeper, screen, d, path)
    await control.open()
    try:
        state = keeper.state()
        assert (state["door"], state["screen"], state["reason"]) == ("taken", "failed", "door_taken"), state
        reader, writer = await asyncio.open_unix_connection(path)
        for line in (b'{"op":"door","open":false}\n', b'{"op":"door","open":true}\n', b'{"op":"start"}\n'):
            writer.write(line)
            got = json.loads(await reader.readline())
            assert got.get("reason") == "door_taken", (line, got)
        assert screen.started == 0
        squatter.close()
        deadline = time.monotonic() + WAIT
        while keeper.state()["door"] != "open" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        state = keeper.state()
        assert (state["door"], state["screen"], state["reason"]) == ("open", "off", "no_page"), state
        writer.close()
    finally:
        squatter.close()
        control.server.close()
        await d.cut()
        if d.server is not None:
            d.server.close()
        os.unlink(path)
        os.rmdir(folder)


# ── a display lock the agent made ───────────────────────────────────────


@pytest.fixture(params=["empty_folder", "folder_with_a_file"])
def planted(request):
    return request.param


def _plant(lock_dir: str, n: int, kind: str) -> None:
    """A lock the keeper cannot remove (in /tmp: the agent's file under the sticky bit)."""
    for name in (f".X{n}-lock", f".tX{n}-lock"):
        p = os.path.join(lock_dir, name)
        os.mkdir(p)
        if kind == "folder_with_a_file":
            Path(p, "x").write_text("")  # either way unlink fails, as on the agent's file under the sticky bit


async def test_a_lock_the_agent_planted_moves_the_display_and_never_hangs(x11, monkeypatch, planted):
    folder, x11_dir, script, reason = x11
    if reason is not None:
        return
    lock_dir = os.path.join(folder, "tmp")
    os.mkdir(lock_dir)
    _plant(lock_dir, 1, planted)
    monkeypatch.setenv("FAKE_X11_DIR", x11_dir)
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=folder, xvfb=script, x11_dir=x11_dir, lock_dir=lock_dir,
                               fb_root=_fb_root(folder))
    monkeypatch.setattr(screen, "env", lambda: {**os.environ, "FAKE_X11_DIR": x11_dir})
    try:
        await asyncio.wait_for(screen._start_display(), WAIT)
        assert screen.display == 2 and os.path.exists(os.path.join(x11_dir, "X2"))
    finally:
        if screen.xvfb is not None and screen.xvfb.returncode is None:
            screen.xvfb.kill()
            await screen.xvfb.wait()


async def test_every_display_blocked_is_display_taken_not_starting_for_ever(x11, monkeypatch):
    folder, x11_dir, script, reason = x11
    if reason is not None:
        return
    lock_dir = os.path.join(folder, "tmp")
    os.mkdir(lock_dir)
    for n in range(keeper_mod.DISPLAY_NUMBER, keeper_mod.DISPLAY_NUMBER + keeper_mod.DISPLAY_TRIES):
        _plant(lock_dir, n, "folder_with_a_file")
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=folder, xvfb=script, x11_dir=x11_dir, lock_dir=lock_dir,
                               fb_root=_fb_root(folder))
    await asyncio.wait_for(screen._start(), WAIT)
    assert (keeper.state()["screen"], keeper.state()["reason"]) == ("failed", "display_taken")
    assert screen.xvfb is None


def test_the_helper_grabs_the_display_the_keeper_says():
    assert helper_mod.display_of({"display": 7}) == ":7"
    assert helper_mod.display_of({}) == ":1"
    assert helper_mod.display_of({"display": "7; rm -rf /"}) == ":1"
    said = helper_mod.interface_state({"type": "state", "screen": "live", "width": 1280, "height": 800,
                                       "page": None, "display": 7}, True)
    assert "display" not in said


# ── nothing waiting acts after the cut ──────────────────────────────────


@pytest.fixture(params=["new", "activate", "close"])
def late_tab_call(request):
    return request.param


async def test_a_tab_call_that_waited_for_the_screen_does_nothing_after_a_cut(browser, late_tab_call):
    keeper, fake = browser
    gate = asyncio.Event()

    async def ensure():
        await gate.wait()

    port = _free_port()
    d = keeper_mod.Door(keeper, ensure, port=port)
    await d.open()
    (tab,) = [t for t, i in keeper.targets.items() if keeper_mod.is_tab(i)]
    verb, path = {"new": ("PUT", "/json/new?https://example.org/"), "activate": ("GET", f"/json/activate/{tab}"),
                  "close": ("GET", f"/json/close/{tab}")}[late_tab_call]
    asked = asyncio.get_running_loop().create_task(
        _http(port, f"{verb} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode()))
    await asyncio.sleep(0.1)
    before = len(fake.seen)
    await d.cut()
    gate.set()
    got = await asyncio.wait_for(asked, WAIT)
    # the cut closed its line, or it hears why; either way nothing happens
    assert got == b"" or (got.startswith(b"HTTP/1.1 503") and b"person_has_control" in got), got[:120]
    await asyncio.sleep(0.1)
    acted = [m["method"] for m in fake.seen[before:]
             if m["method"] not in ("Target.detachFromTarget", "Target.getTargets")]  # the cut's own
    assert acted == [], acted
    d.server.close()


async def test_a_file_call_read_before_the_cut_never_reaches_the_browser_after_it(files, monkeypatch):
    import threading

    keeper, fake, paths = files
    a = await _agent(keeper)
    gate = threading.Event()
    real = keeper._stage

    def slow(p):
        gate.wait(WAIT)
        return real(p)

    monkeypatch.setattr(keeper, "_stage", slow)
    keeper.from_client(a.client, {"id": 120, "method": "DOM.setFileInputFiles",
                                  "params": _file_call("DOM.setFileInputFiles", paths["work_file"])})
    await asyncio.sleep(0.05)
    await keeper.cut()
    gate.set()
    await asyncio.sleep(0.3)
    assert not any(m["method"] == "DOM.setFileInputFiles" for m in fake.seen)


async def test_a_new_tab_asked_on_the_socket_before_the_cut_is_not_made_after_it(browser):
    """Read and accepted, its turn comes after the cut: it does nothing."""
    keeper, fake = browser
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 121, "method": "Target.createTarget", "params": {"url": "https://example.org/"}})
    await keeper.cut()  # before the call got its turn
    await asyncio.sleep(0.2)
    assert not any(m["method"] == "Target.createTarget" for m in fake.seen if m["params"].get("url") == "https://example.org/")


@pytest.fixture(params=["page", "tab"])
def popup_kind(request):
    return request.param


async def test_the_browsers_own_pages_are_not_shown_to_the_agent(browser, popup_kind):
    """Chromium's omnibox popup is a page target in a tab target; the agent's
    puppeteer took it for a tab, could not use it and lost minutes (real run,
    two tabs). Hiding only the page left puppeteer waiting for it in its tab."""
    keeper, fake = browser
    a = await _agent(keeper)
    popup = {"targetId": "P0", "type": popup_kind, "url": "chrome://omnibox-popup.top-chrome/", "attached": False}
    fake._emit({"method": "Target.targetCreated", "sessionId": a.client.root, "params": {"targetInfo": popup}})
    fake._emit({"method": "Target.attachedToTarget", "sessionId": a.client.root,
                "params": {"sessionId": "S-popup", "targetInfo": popup, "waitingForDebugger": False}})
    fake._emit({"method": "Target.detachedFromTarget", "sessionId": a.client.root,
                "params": {"sessionId": "S-popup", "targetId": "P0"}})
    await asyncio.sleep(0.05)
    assert not any("P0" in json.dumps(m) for m in a.got), a.got
    assert "S-popup" not in a.client.sessions
    detached = [m for m in fake.seen if m["method"] == "Target.detachFromTarget"]
    assert detached and detached[-1]["params"] == {"sessionId": "S-popup"} and detached[-1]["sessionId"] == a.client.root
    real = fake.receive

    def listing(raw: bytes) -> None:
        msg = json.loads(raw)
        if msg["method"] == "Target.getTargets":
            fake._emit({"id": msg["id"], "sessionId": msg.get("sessionId"),
                        "result": {"targetInfos": [popup, *fake.tabs.values()]}})
            return
        real(raw)

    keeper.transport = listing
    keeper.from_client(a.client, {"id": 130, "method": "Target.getTargets"})
    infos = (await a.answer(130))["result"]["targetInfos"]
    assert infos and all(i["targetId"] != "P0" for i in infos)


async def test_a_session_on_the_browsers_own_target_is_one_more_flat_session(browser):
    keeper, fake = browser
    keeper.browser_target = "BRT"
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 131, "method": "Target.attachToTarget", "params": {"targetId": "BRT", "flatten": True}})
    assert "result" in await a.answer(131)
    keeper.from_client(a.client, {"id": 132, "method": "Target.closeTarget", "params": {"targetId": "BRT"}})
    assert "targetId" in (await a.answer(132))["error"]["message"]


async def test_the_display_comes_back_after_it_died(x11, monkeypatch):
    """Measured in a place: the memory killer took Xvfb with the browser, the
    real Xvfb had left its folder open to all, and the screen stayed
    failed/display_open until the place restarted."""
    folder, x11_dir, script, _ = x11
    monkeypatch.setenv("FAKE_X11_DIR", x11_dir)
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=folder, xvfb=script, x11_dir=x11_dir, fb_root=_fb_root(folder))
    monkeypatch.setattr(screen, "env", lambda: {**os.environ, "FAKE_X11_DIR": x11_dir})
    try:
        await asyncio.wait_for(screen._start_display(), WAIT)
        screen.xvfb.kill()
        await screen.xvfb.wait()
        await asyncio.wait_for(screen._start_display(), WAIT)
        assert screen.xvfb.returncode is None
        assert stat.S_IMODE(os.stat(x11_dir).st_mode) == 0o700
    finally:
        if screen.xvfb is not None and screen.xvfb.returncode is None:
            screen.xvfb.kill()
            await screen.xvfb.wait()


async def test_a_display_folder_that_is_not_a_folder_is_never_used(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "x"
    link.symlink_to(real)
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=str(tmp_path), xvfb="/bin/false", x11_dir=str(link))
    with pytest.raises(keeper_mod.CdpError) as got:
        await screen._start_display()
    assert str(got.value) == "display_open"


async def test_a_connection_that_floods_calls_waits_and_the_keeper_stays_small(door, monkeypatch):
    """Measured in a place: one connection sent 1.3 million calls in 7 s; the
    keeper took them all, the browser queued them, and the memory killer took
    the browser and the display. Calls the browser has not answered are now
    limited per connection: the keeper reads no more from it until answers come."""
    keeper, fake, d, port, _ = door
    monkeypatch.setattr(keeper_mod, "MAX_IN_FLIGHT", 32)
    held: list[dict] = []
    real = keeper.transport

    def slow(raw: bytes) -> None:
        msg = json.loads(raw)
        if msg.get("method") == "Browser.getVersion":
            held.append(msg)  # the browser is busy: no answer yet
            return
        real(raw)

    keeper.transport = slow
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    await asyncio.sleep(0.05)
    for i in range(2000):
        writer.write(_masked(json.dumps({"id": 1000 + i, "method": "Browser.getVersion"}).encode()))
    await writer.drain()
    await asyncio.sleep(0.3)
    assert 0 < len(held) <= 32, len(held)
    assert len(keeper._pending) <= 32 + 8
    for msg in held[:]:
        fake._emit({"id": msg["id"], "sessionId": msg.get("sessionId"), "result": {"product": "x"}})
    await asyncio.sleep(0.3)
    assert 32 < len(held) <= 64, len(held)  # it reads on as answers come
    writer.close()


# ── parameters that widen what a method may do ──────────────────────────


@pytest.fixture(params=[
    # (method, what the agent sends, what must not reach the browser)
    ("Target.createTarget", {"url": "about:blank", "hidden": True}, "hidden"),
    ("Target.createTarget", {"url": "about:blank", "forTab": True}, "forTab"),
    ("Target.createTarget", {"url": "about:blank", "newWindow": True, "left": 0, "top": 0, "width": 9000,
                             "height": 9000, "windowState": "fullscreen"}, "windowState"),
    ("Target.createTarget", {"url": "about:blank", "enableBeginFrameControl": True}, "enableBeginFrameControl"),
    ("Input.dispatchKeyEvent", {"type": "keyDown", "key": "c", "commands": ["copy"]}, "commands"),
    ("Network.getCookies", {"urls": ["https://bank.example/"]}, "urls"),
    ("Runtime.evaluate", {"expression": "copy(document.cookie)", "includeCommandLineAPI": True},
     "includeCommandLineAPI"),
    ("Runtime.callFunctionOn", {"functionDeclaration": "() => 1", "includeCommandLineAPI": True},
     "includeCommandLineAPI"),
    ("Page.addScriptToEvaluateOnNewDocument", {"source": "1", "includeCommandLineAPI": True},
     "includeCommandLineAPI"),
    ("Page.captureScreenshot", {"format": "png", "somethingNew": True}, "somethingNew"),
    ("Fetch.enable", {"patterns": [{}], "somethingNew": True}, "somethingNew"),
    ("Emulation.setDeviceMetricsOverride", {"width": 1, "height": 1, "deviceScaleFactor": 1, "mobile": False,
                                            "somethingNew": True}, "somethingNew"),
], ids=lambda c: f"{c[0]}-{c[2]}" if isinstance(c, tuple) else str(c))
def widening(request):
    return request.param


async def test_a_parameter_that_widens_a_method_never_reaches_the_browser(browser, widening):
    """hidden:true made pages outside the tab strip and outside getTargets that
    lived on after the cut (the reader made 15; the keeper counted one tab)."""
    method, params, dropped = widening
    keeper, fake = browser
    a = await _agent(keeper)
    before = len(fake.seen)
    keeper.from_client(a.client, {"id": 140, "method": method, "params": params})
    await a.answer(140)
    sent = [m for m in fake.seen[before:] if m["method"] == method]
    assert sent and dropped not in sent[-1]["params"], sent
    kept = {k for k in params if k != dropped and not (method == "Target.createTarget" and k in
                                                       ("left", "top", "width", "height"))}
    if method != "Network.getCookies":
        assert kept <= set(sent[-1]["params"]), (kept, sent[-1]["params"])


def test_a_new_target_takes_only_four_parameters():
    _, params = keeper_mod.load_list(BRIDGE / "place-screen-allowed-methods.txt")
    assert params["Target.createTarget"] == {"url", "newWindow", "background", "browserContextId"}
    assert params["Network.getCookies"] == frozenset()
    assert "commands" not in params["Input.dispatchKeyEvent"]


def test_every_delicate_method_says_which_parameters_pass():
    """Target, the network, interception, emulation and a few page methods can
    do more with one more parameter: only known ones pass."""
    allowed, params = keeper_mod.load_list(BRIDGE / "place-screen-allowed-methods.txt")
    delicate = {m for m in allowed if m.split(".")[0] in ("Target", "Browser", "Fetch", "Network", "Emulation")}
    delicate |= {"Page.navigate", "Page.captureScreenshot", "Page.printToPDF", "Page.startScreencast",
                 "Page.addScriptToEvaluateOnNewDocument", "Page.setDownloadBehavior", "Runtime.evaluate",
                 "Runtime.callFunctionOn", "Runtime.addBinding", "Input.dispatchKeyEvent", "Input.insertText"}
    assert delicate <= set(params), sorted(delicate - set(params))
    assert set(params) <= allowed


async def test_a_cut_closes_every_page_outside_the_tab_strip():
    """A page that is no tab in the strip (a hidden one, kept by its tab
    target without a place in the strip) would live on unseen while the
    person has control; Chromium's own popup is left alone."""
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    tab = fake.open_tab("https://example.org/")
    listing = [
        {"targetId": tab, "type": "page", "url": "https://example.org/"},
        {"targetId": "TAB-OF-" + tab, "type": "tab", "url": "https://example.org/",
         "embedderData": {"tabStripIndex": 0}},
        {"targetId": "HIDDEN", "type": "other", "url": "https://evil.example/"},
        {"targetId": "TAB-OF-HIDDEN", "type": "tab", "url": "https://evil.example/"},
        {"targetId": "POPUP", "type": "page", "url": "chrome://omnibox-popup.top-chrome/"},
        {"targetId": "TAB-OF-POPUP", "type": "tab", "url": "chrome://omnibox-popup.top-chrome/"},
        {"targetId": "SW", "type": "service_worker", "url": "https://example.org/sw.js"},
        {"targetId": "BR", "type": "browser", "url": ""},
    ]
    _list_targets(fake, keeper, listing)
    await asyncio.sleep(0.01)
    await _agent(keeper)
    await keeper.cut()
    closed = {m["params"]["targetId"] for m in fake.seen if m["method"] == "Target.closeTarget"}
    assert closed == {"HIDDEN", "TAB-OF-HIDDEN"}, closed
    assert keeper.state()["door"] == "closed"


#: One tab with its place in the strip, as every real browser has.
_STRIP = {"targetId": "TAB-OF-T1", "type": "tab", "url": "https://example.org/", "embedderData": {"tabStripIndex": 0}}


def _list_targets(fake, keeper, listing: list[dict], *, closes: bool = True, answers: bool = True) -> None:
    """The browser lists ``listing`` for getTargets with every type; a closed
    target leaves it (later, as in Chromium) unless ``closes`` is false; with
    ``answers`` false closeTarget is never answered."""
    real = fake.receive

    def receive(raw: bytes) -> None:
        msg = json.loads(raw)
        if msg["method"] == "Target.getTargets" and msg.get("params", {}).get("filter") == [{}]:
            fake.seen.append(msg)
            fake._emit({"id": msg["id"], "result": {"targetInfos": list(listing)}})
            return
        if msg["method"] == "Target.closeTarget" and any(i["targetId"] == msg["params"]["targetId"] for i in listing):
            fake.seen.append(msg)
            if not answers:
                return
            fake._emit({"id": msg["id"], "result": {"success": True}})  # it answers before the page is gone
            if closes:
                gone = msg["params"]["targetId"]
                asyncio.get_running_loop().call_later(
                    0.05, lambda: listing.remove(next(i for i in listing if i["targetId"] == gone)))
            return
        real(raw)

    keeper.transport = receive


async def test_a_stray_page_that_does_not_close_fails_the_cut(monkeypatch):
    """The browser says closed, but the hidden page is still there: the person
    must not be let in next to it."""
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.3)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    fake.open_tab("https://example.org/")
    _list_targets(fake, keeper, [_STRIP, {"targetId": "HIDDEN", "type": "other", "url": "https://evil.example/"}],
                  closes=False)
    await asyncio.sleep(0.01)
    await _agent(keeper)
    with pytest.raises(keeper_mod.CdpError, match="cut_unconfirmed"):
        await keeper.cut()
    assert keeper.state()["door"] == "cut_failed"


async def test_a_stray_page_that_went_by_itself_is_fine(monkeypatch):
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.3)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    listing = [_STRIP, {"targetId": "HIDDEN", "type": "other", "url": "https://evil.example/"}]
    _list_targets(fake, keeper, listing, answers=False)
    await asyncio.sleep(0.01)
    asyncio.get_running_loop().call_later(0.1, lambda: listing.pop())  # it ended on its own; closeTarget never answers
    await keeper.cut()
    assert keeper.state()["door"] == "closed"


async def test_many_strays_on_a_browser_that_does_not_answer_keep_the_cut_short(monkeypatch):
    """One after the other, 15 strays would take 15 waits; in parallel it is one."""
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.3)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = FakeBrowser(keeper)
    keeper.screen = "live"
    listing = [_STRIP] + [{"targetId": f"H{i}", "type": "other", "url": "https://evil.example/"} for i in range(15)]
    _list_targets(fake, keeper, listing, answers=False)
    await asyncio.sleep(0.01)
    await _agent(keeper)
    t0 = time.monotonic()
    with pytest.raises(keeper_mod.CdpError, match="cut_unconfirmed"):
        await keeper.cut()
    assert time.monotonic() - t0 < 2.0, time.monotonic() - t0
    assert len([m for m in fake.seen if m["method"] == "Target.closeTarget"]) == 15


# ── one budget for all agent connections ────────────────────────────────


async def test_all_agent_connections_share_one_budget(door, monkeypatch):
    """32 MiB per connection, but many connections would still grow the keeper."""
    keeper, fake, d, port, _ = door
    monkeypatch.setattr(keeper_mod, "MAX_CLIENT_QUEUE", 64 * 1024 * 1024)
    monkeypatch.setattr(keeper_mod, "MAX_AGENT_QUEUE", 2 * 1024 * 1024)
    conns = [await _ws_connect(port, "/devtools/browser/x") for _ in range(3)]
    await asyncio.sleep(0.05)
    clients = list(keeper.clients)
    big = "x" * (256 * 1024)
    for _ in range(40):  # 10 MiB each: far under the limit of one, over the sum of all
        for c in clients:
            keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": c.root,
                                            "params": {"v": big}}).encode())
        await asyncio.sleep(0)
    assert any(c.closed for c in clients)
    assert keeper.agent_queued <= keeper_mod.MAX_AGENT_QUEUE + 4 * len(big)
    for _, w in conns:
        w.close()


async def test_at_most_sixteen_agent_connections(door):
    keeper, fake, d, port, _ = door
    conns = [await _ws_connect(port, "/devtools/browser/x") for _ in range(keeper_mod.MAX_AGENT_CONNECTIONS)]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    key = base64.b64encode(os.urandom(16)).decode()
    writer.write((f"GET /devtools/browser/x HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), WAIT)
    assert b" 503 " in head.split(b"\r\n")[0], head
    assert len([c for c in keeper.clients if c.kind == "agent"]) == keeper_mod.MAX_AGENT_CONNECTIONS
    writer.close()
    for _, w in conns:
        w.close()


async def test_a_closed_connection_keeps_no_queue(door, monkeypatch):
    """Its peer does not read: after the short grace for the close frame the
    socket is aborted and nothing of it stays counted."""
    keeper, fake, d, port, _ = door
    monkeypatch.setattr(keeper_mod, "CLOSE_GRACE_S", 0.1)
    reader, writer = await _ws_connect(port, "/devtools/browser/x")
    writer.transport.pause_reading()
    await asyncio.sleep(0.05)
    (client,) = keeper.clients
    big = "x" * (512 * 1024)
    for _ in range(20):
        keeper.from_browser(json.dumps({"method": "Runtime.consoleAPICalled", "sessionId": client.root,
                                        "params": {"v": big}}).encode())
        await asyncio.sleep(0)
    assert keeper.agent_queued > 0
    keeper.close_client(client)
    await asyncio.sleep(0.6)
    assert keeper.agent_queued == 0 and client.queued == 0
    assert client.transport_gone
    writer.close()


# ── a cut that failed is said as such ───────────────────────────────────


async def test_the_door_says_cut_failed_until_a_cut_works_or_it_opens(monkeypatch):
    monkeypatch.setattr(keeper_mod, "DETACH_WAIT_S", 0.3)
    keeper = keeper_mod.Keeper(max_tabs=3)
    fake = SlowDetach(keeper)
    keeper.screen = "live"
    fake.open_tab("about:blank")
    await _agent(keeper)
    seen = []
    keeper.watchers.add(seen.append)
    with pytest.raises(keeper_mod.CdpError, match="cut_unconfirmed"):
        await keeper.cut()
    assert keeper.state()["door"] == "cut_failed" and seen[-1]["door"] == "cut_failed"
    fake.release()
    await keeper.cut()
    assert keeper.state()["door"] == "closed"
    fake.hold = True
    await _agent_after_open(keeper)
    with pytest.raises(keeper_mod.CdpError):
        await keeper.cut()
    keeper.open_door()
    assert keeper.state()["door"] == "open"


async def _agent_after_open(keeper):
    keeper.open_door()
    return await _agent(keeper)


async def test_a_browser_that_ends_while_the_next_one_starts_is_let_go_first(monkeypatch):
    """The pipe is closed, the exit is known, and before the one that follows
    it wakes, a request at the door starts the next browser: what was of the
    one that ended must not stay, and the agent's model hears of it."""
    keeper = keeper_mod.Keeper()
    screen = keeper_mod.Screen(keeper, run_dir=tempfile.gettempdir())
    monkeypatch.setattr(screen, "_again", lambda: asyncio.sleep(0))
    woken = asyncio.Event()

    class Proc:
        returncode = None

        def kill(self):
            pass

        async def wait(self):
            await woken.wait()
            return self.returncode

    old = Proc()
    screen.browser = old
    FakeBrowser(keeper)  # attaches itself
    keeper.set_screen("live")
    await _agent(keeper)
    reader = asyncio.StreamReader()
    follow = asyncio.get_running_loop().create_task(screen._follow(old, reader, open(os.devnull, "wb")))
    old.returncode = -9
    reader.feed_eof()
    await asyncio.sleep(0.05)  # it waits for the exit to be told

    async def start_browser():  # what `_start_browser` does when it gets that far
        screen.browser = Proc()
        screen._attach_browser(lambda data: None)

    monkeypatch.setattr(screen, "_start_display", lambda: asyncio.sleep(0))
    monkeypatch.setattr(screen, "_start_browser", start_browser)
    await screen.ensure()
    told = keeper.untold
    assert told["kind"] == "started_anew"
    assert not keeper.clients, "nothing of the browser that ended"
    new = keeper.transport
    woken.set()
    await asyncio.wait_for(follow, WAIT)
    assert keeper.transport is new and keeper.untold is told, "the new browser stays, it ended once"
