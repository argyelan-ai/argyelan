#!/usr/bin/python3 -I
"""place-screen — the helper of interface B (ADR-122 §4, bauplan "Schnittstelle B").

MC runs one ``docker exec -i -u screen <place> place-screen`` per watched
place. It asks the screen keeper (``place-screen-keeper``) to start the screen
and to tell what changes, and writes to stdout:

    1 byte kind (``F`` a JPEG picture, ``J`` JSON) + 4 bytes length + content

- **A picture only when the screen changed,** at most :data:`FPS` a second
  (ffmpeg grabs the display; a picture equal to the last one is dropped).
- **State** (``J``): ``{"type":"state","screen":"off|starting|live|failed",
  "reason","width","height","page":{"url","title"},"control":"agent|person"}``;
  width and height only with a picture; ``control`` is what the keeper says
  (ADR-122 §5). **Pointer** (``J``): ``{"type":"pointer","x","y",
  "click"}`` from real input events, shares of the screen. **Refused**
  (``J``): ``{"type":"refused","op":"input","reason"}`` when the keeper did
  not take a person's input, at most one a second.
- **It ends when stdin closes** — killing the ``docker exec`` client does not
  end a process in the container, the closed stdin does. stdin lines
  ``{"op":"input","event":{…}}`` go to the keeper in their order; every other
  line is dropped. What a person types is never written anywhere else.
- **One question** (``place-screen --op take|done|hold|state``): asks the
  keeper once and writes its answer as one JSON line; ``take`` starts the
  keeper first if none runs. This is how MC takes over and gives back.
- stderr only for its own log, never page content or input.

No keeper (an image from before the screen): ``failed``/``no_keeper``, then it
ends. The keeper is started from here once if its socket is missing.

**Watching starts no browser** (ADR-122 §2). While none runs the helper says
``off`` / ``no_page``; when the agent opens a page it says ``starting`` and
``live`` by itself, and ``off`` again when the browser was ended on purpose.
Standard library only, plus ffmpeg from the image.
"""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import threading
import time

RUN_DIR = os.environ.get("PLACE_SCREEN_RUN", "/run/place-screen")
CONTROL = os.path.join(RUN_DIR, "control.sock")
XAUTH = os.path.join(RUN_DIR, "xauthority")
DISPLAY = ":1"
FPS = 5
QUALITY = 7  # ffmpeg's mjpeg scale, 2 best … 31 worst
MAX_FRAME = 4 * 1024 * 1024
MAX_JSON = 64 * 1024
KEEPER = "place-screen-keeper"
CONNECT_WAIT_S = 10.0
#: A question may wait for the browser to start (the keeper's START_WAIT_S)
#: and for the cut to be confirmed.
ASK_WAIT_S = 60.0
OPS = ("take", "done", "hold", "release", "state")
#: Reasons of the keeper passed on as they are; anything else is "failed".
REASONS = frozenset({"door_taken", "no_browser", "cut_unconfirmed", "not_in_control", "bad_input", "no_page",
                     "browser_not_answering", "no_keeper", "failed"})
_SOI, _EOI = b"\xff\xd8", b"\xff\xd9"


class Out:
    """stdout, one whole message at a time."""

    def __init__(self, stream) -> None:
        self.stream, self.lock = stream, threading.Lock()
        self.broken = threading.Event()

    def message(self, kind: bytes, body: bytes) -> None:
        limit = MAX_FRAME if kind == b"F" else MAX_JSON
        if len(body) > limit:
            return  # never torn: a too large one is not sent at all
        with self.lock:
            try:
                self.stream.write(kind + len(body).to_bytes(4, "big") + body)
                self.stream.flush()
            except (BrokenPipeError, OSError, ValueError):
                self.broken.set()

    def json(self, doc: dict) -> None:
        self.message(b"J", json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode())


def display_of(keeper: dict) -> str:
    """The display the keeper started (it moves on when :1 is blocked)."""
    n = keeper.get("display")
    if isinstance(n, int) and not isinstance(n, bool) and 0 < n < 1000:
        return f":{n}"
    return DISPLAY


def interface_state(keeper: dict, picture: bool) -> dict:
    """The keeper's state in the words of interface B."""
    screen = keeper.get("screen")
    reason = keeper.get("reason")
    if screen not in ("off", "starting", "live", "failed"):
        screen, reason = "failed", "keeper_unknown_state"
    if screen == "off" and not reason:
        reason = "no_page"
    live = screen == "live" and picture
    return {"type": "state", "screen": screen, "reason": reason if isinstance(reason, str) else None,
            "width": keeper.get("width") if live else None, "height": keeper.get("height") if live else None,
            "page": keeper.get("page") if screen == "live" else None,
            "control": "person" if keeper.get("control") == "person" else "agent"}


def split_jpegs(buffer: bytearray) -> list[bytes]:
    """Whole JPEGs from the front of ``buffer`` (ffmpeg's MJPEG stream)."""
    out = []
    while True:
        start = buffer.find(_SOI)
        if start < 0:
            buffer.clear()
            return out
        end = buffer.find(_EOI, start + 2)
        if end < 0:
            del buffer[:start]
            if len(buffer) > MAX_FRAME:
                buffer.clear()
            return out
        out.append(bytes(buffer[start:end + 2]))
        del buffer[:end + 2]


#: The display's framebuffer file (Xvfb ``-fbdir``), through the keeper's
#: link in screen's run folder (ADR-122 §2).
FRAMEBUFFER = os.path.join(RUN_DIR, "fb", "Xvfb_screen0")


def ffmpeg_command() -> list[str]:
    """:data:`FPS` pictures a second, read from the display's framebuffer
    file, which ffmpeg opens anew for each one (measured). Not x11grab: with
    MIT-SHM its segment was open to the agent, without it x11grab got no
    picture (both measured). What did not change is dropped here
    (:meth:`Helper.pump`), not by ffmpeg: its ``mpdecimate`` holds a picture
    until the next one differs, so a still page never showed (measured)."""
    binary = os.environ.get("PLACE_SCREEN_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
    return [binary, "-nostdin", "-loglevel", "error", "-f", "image2", "-loop", "1", "-framerate", str(FPS),
            "-c:v", "xwd", "-i", FRAMEBUFFER, "-c:v", "mjpeg", "-q:v", str(QUALITY),
            "-f", "image2pipe", "-"]


class Helper:
    def __init__(self, out: Out) -> None:
        self.out = out
        self.done = threading.Event()
        self.grab: subprocess.Popen | None = None
        self.grab_lock = threading.Lock()
        self.keeper_state: dict = {}
        self.pictures = 0
        self.ops: socket.socket | None = None
        self.ops_lock = threading.Lock()
        self._refused_at = 0.0

    # -- stdin: a person's input, and its end is the end -------------------

    def read_stdin(self, stream) -> None:
        try:
            while True:
                line = stream.readline(MAX_JSON + 1)
                if not line:
                    break
                if len(line) > MAX_JSON or not line.endswith(b"\n"):
                    while line and not line.endswith(b"\n"):  # the rest of a line too long
                        line = stream.readline(MAX_JSON + 1)
                    continue
                self.forward(line)
        except (OSError, ValueError):
            pass
        self.done.set()

    def forward(self, line: bytes) -> None:
        """One input event to the keeper, in order; nothing else passes."""
        try:
            req = json.loads(line)
        except ValueError:
            return
        if not isinstance(req, dict) or req.get("op") != "input" or not isinstance(req.get("event"), dict):
            return
        take = req.get("take")
        if isinstance(take, bool) or not isinstance(take, int):
            return  # every line belongs to one take (ADR-122 §5)
        data = json.dumps({"op": "input", "event": req["event"], "take": take}, ensure_ascii=False).encode() + b"\n"
        with self.ops_lock:
            for _ in range(2):  # a keeper that started again: once more on a new line
                if self.ops is None:
                    self.ops = self._connect_once()
                    if self.ops is None:
                        self.refused("no_keeper")
                        return
                    threading.Thread(target=self.answers, args=(self.ops,), daemon=True).start()
                try:
                    self.ops.sendall(data)
                    return
                except OSError:
                    self.ops.close()
                    self.ops = None

    def answers(self, sock: socket.socket) -> None:
        try:
            for line in sock.makefile("rb"):
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "error":
                    self.refused(msg.get("reason"))
        except OSError:
            pass

    def refused(self, reason) -> None:
        now = time.monotonic()
        if now - self._refused_at < 1.0:
            return
        self._refused_at = now
        self.out.json({"type": "refused", "op": "input", "reason": reason if reason in REASONS else "failed"})

    @staticmethod
    def _connect_once() -> socket.socket | None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(CONTROL)
            return s
        except OSError:
            s.close()
            return None

    # -- the keeper ---------------------------------------------------------

    def connect(self) -> socket.socket | None:
        started = False
        deadline = time.monotonic() + CONNECT_WAIT_S
        while not self.done.is_set():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(CONTROL)
                return s
            except OSError:
                s.close()
            if not started:
                started = True
                try:
                    subprocess.Popen([KEEPER], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                except OSError:
                    return None
            if time.monotonic() > deadline:
                return None
            time.sleep(0.2)
        return None

    def follow(self, sock: socket.socket) -> None:
        """The keeper's lines: state and pointer, until it or we end."""
        try:
            sock.sendall(b'{"op":"watch"}\n')
            for line in sock.makefile("rb"):
                if self.done.is_set():
                    break
                if len(line) > MAX_JSON:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "state":
                    self.keeper_state = msg
                    self.on_state(msg)
                elif msg.get("type") == "pointer":
                    self.out.json({"type": "pointer", "x": msg.get("x"), "y": msg.get("y"),
                                   "click": bool(msg.get("click"))})
        except OSError:
            pass
        self.out.json(interface_state({"screen": "failed", "reason": "keeper_gone"}, False))
        self.done.set()

    def on_state(self, state: dict) -> None:
        live = state.get("screen") == "live"
        if live:
            self.start_grab(int(state.get("width") or 0), int(state.get("height") or 0), display_of(state))
        else:
            self.stop_grab()
        self.out.json(interface_state(state, self.pictures > 0 and live))

    # -- the pictures ---------------------------------------------------------

    def start_grab(self, width: int, height: int, display: str = DISPLAY) -> None:
        with self.grab_lock:
            if self.grab is not None and self.grab.poll() is None:
                return
            # Its own environment, not the one `docker exec -u screen` hands
            # over: that has the image's HOME, the agent's, which it can fill.
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": pwd.getpwuid(os.getuid()).pw_dir,
                   "DISPLAY": display, "XAUTHORITY": XAUTH, "LANG": "C.UTF-8"}
            try:
                self.grab = subprocess.Popen(ffmpeg_command(), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            except OSError:
                self.out.json(interface_state({"screen": "failed", "reason": "grab_failed"}, False))
                return
            threading.Thread(target=self.pump, args=(self.grab,), daemon=True).start()

    def stop_grab(self) -> None:
        with self.grab_lock:
            grab, self.grab = self.grab, None
        if grab is not None and grab.poll() is None:
            grab.kill()
            grab.wait()

    def pump(self, grab: subprocess.Popen) -> None:
        buffer = bytearray()
        last = b""
        while not self.done.is_set():
            chunk = grab.stdout.read1(65536) if hasattr(grab.stdout, "read1") else grab.stdout.read(65536)
            if not chunk:
                break
            buffer += chunk
            for jpeg in split_jpegs(buffer):
                digest = hashlib.sha256(jpeg).digest()
                if digest == last:
                    continue  # the same screen encodes to the same bytes
                last = digest
                first = self.pictures == 0
                self.pictures += 1
                self.out.message(b"F", jpeg)
                if first:  # now there is a picture: width and height count
                    self.out.json(interface_state(self.keeper_state, True))

    # -- the whole run -------------------------------------------------------

    def run(self, stdin) -> int:
        threading.Thread(target=self.read_stdin, args=(stdin,), daemon=True).start()
        sock = self.connect()
        if sock is None:
            if not self.done.is_set():
                self.out.json(interface_state({"screen": "failed", "reason": "no_keeper"}, False))
            return 3
        threading.Thread(target=self.follow, args=(sock,), daemon=True).start()
        while not self.done.wait(0.2):
            if self.out.broken.is_set():
                break
        self.stop_grab()
        sock.close()
        return 0


def ask(op: str, stdout) -> int:
    """One question to the keeper, its answer as one JSON line."""
    helper = Helper(Out(stdout))
    sock = helper.connect() if op == "take" else Helper._connect_once()
    if sock is None:
        answer: dict = {"type": "error", "reason": "no_keeper"}
    else:
        try:
            sock.settimeout(ASK_WAIT_S)
            sock.sendall(json.dumps({"op": op}).encode() + b"\n")
            line = sock.makefile("rb").readline(MAX_JSON)
            got = json.loads(line) if line else {}
        except (OSError, ValueError):
            got = {}
        finally:
            sock.close()
        if not isinstance(got, dict) or got.get("type") not in ("state", "error"):
            answer = {"type": "error", "reason": "failed"}
        elif got["type"] == "error":
            answer = {"type": "error", "reason": got.get("reason") if got.get("reason") in REASONS else "failed"}
        else:
            answer = {"type": "state", "control": "person" if got.get("control") == "person" else "agent",
                      "door": got.get("door") if got.get("door") in ("open", "closed", "cut_failed", "taken") else None,
                      "screen": got.get("screen") if got.get("screen") in ("off", "starting", "live", "failed")
                      else "failed"}
            take = got.get("take")
            if op == "take" and isinstance(take, int) and not isinstance(take, bool):
                answer["take"] = take
    stdout.write(json.dumps(answer).encode() + b"\n")
    stdout.flush()
    return 0 if sock is not None else 3


def main() -> int:
    stdout = sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing else may ever write to the channel
    if len(sys.argv) == 3 and sys.argv[1] == "--op" and sys.argv[2] in OPS:
        try:
            code = ask(sys.argv[2], stdout)
        except Exception as exc:  # noqa: BLE001 — never 1
            print(f"place-screen: {type(exc).__name__}", file=sys.stderr)
            code = 4
        os._exit(code)
    try:
        code = Helper(Out(stdout)).run(sys.stdin.buffer)
    except Exception as exc:  # noqa: BLE001 — never 1: MC reads 1 as "not in this image"
        print(f"place-screen: {type(exc).__name__}", file=sys.stderr)
        code = 4
    os._exit(code)  # threads blocked in reads must not hold the end


if __name__ == "__main__":
    sys.exit(main())
