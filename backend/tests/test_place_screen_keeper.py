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
    assert keeper_mod.ws_accept("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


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
    opcode, data = await _ws_message(reader)
    assert opcode == 8 and struct.unpack(">H", data[:2])[0] == 1001  # "going away", not a broken line
    assert keeper.clients == set() and keeper.state()["door"] == "closed"
    await asyncio.sleep(0.05)
    detached = [m["params"]["sessionId"] for m in fake.seen if m["method"] == "Target.detachFromTarget"]
    assert set(root_sessions) <= set(detached)
    # The port stays the keeper's (nobody else can listen there) and says why.
    for request in (f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n",
                    f"GET /devtools/browser/x HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"):
        got = await _http(port, request.encode())
        assert got.startswith(b"HTTP/1.1 503") and b"person_has_control" in got, got[:80]
    with socket.socket() as other, pytest.raises(OSError):
        other.bind(("127.0.0.1", port))
    assert keeper.clients == set()
    await d.open()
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
    cmd = helper_mod.ffmpeg_command(1280, 800)
    assert cmd[cmd.index("-framerate") + 1] == "5"
    assert "mpdecimate" not in " ".join(cmd), "it holds a still screen back: no first picture"
    assert cmd[cmd.index("-i") + 1] == ":1" and "-nostdin" in cmd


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
time.sleep(60)
"""


@pytest.fixture(params=[(0o700, None), (0o755, "display_open"), (0o1777, "display_open")],
                ids=["own_folder", "folder_others_can_enter", "shared_tmp_folder"])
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
    screen = keeper_mod.Screen(keeper, run_dir=folder, xvfb=script, x11_dir=x11_dir)
    monkeypatch.setattr(screen, "env", lambda: {**os.environ, "FAKE_X11_DIR": x11_dir})
    try:
        if reason is None:
            await screen._start_display()
            sock = os.path.join(x11_dir, "X1")
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600, "only its owner may connect"
            assert stat.S_IMODE(os.stat(x11_dir).st_mode) == 0o700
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


@pytest.mark.parametrize("which", ["screens_own", "link_to_it", "screens_temp_file", "outside", "missing"])
async def test_a_file_of_screen_is_never_given_to_a_page(files, file_method, which):
    keeper, fake, paths = files
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 50, "method": file_method, "params": _file_call(file_method, paths[which])})
    answer = await a.answer(50)
    assert answer["error"]["message"].startswith("file_refused"), answer
    assert not any(m["method"] == file_method for m in fake.seen)


@pytest.mark.parametrize("which", ["a_download", "work_file"])
async def test_the_agents_own_files_and_downloads_go_as_a_copy(files, file_method, which):
    keeper, fake, paths = files
    a = await _agent(keeper)
    keeper.from_client(a.client, {"id": 51, "method": file_method, "params": _file_call(file_method, paths[which])})
    assert "result" in await a.answer(51)
    (sent,) = _files_sent(fake, file_method)
    assert sent.startswith(keeper.staging + "/") and os.path.basename(sent) == os.path.basename(paths[which])
    assert Path(sent).read_bytes() == Path(paths[which]).read_bytes()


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
