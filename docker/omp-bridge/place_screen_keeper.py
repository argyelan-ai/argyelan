#!/usr/bin/python3 -I
"""place-screen-keeper — the owner of a place's screen (ADR-122 §2).

MC starts it as user ``screen`` (``docker exec -d -u screen <place>
place-screen-keeper``) whenever a place comes up. Idle it is this one process.
The X display (Xvfb) and Chromium start with the first request at the agent
door: the agent's browser tool (later also a person who takes over, ``start``
on the control socket). **Watching starts nothing**: a watcher hears ``off`` /
``no_page`` until the agent opens a page, and ``off`` again when the browser
was ended on purpose (``stop``).

- **Chromium speaks to the keeper over a pipe** (``--remote-debugging-pipe``),
  never a port. Nobody else in the place has a way to the browser: the pipe is
  this process's, and this process belongs to another user than the agent.
- **The agent door** is an address on 127.0.0.1 that speaks what omp expects
  of a browser (``/json/version``, ``/json/list``, ``/json/new``, the
  WebSocket ``/devtools/browser/…``). Each connection gets a browser session
  of its own (``Target.attachToBrowserTarget``); a connection can only use the
  sessions it made. The door can be **cut and refused**: every agent
  connection is closed, its sessions detached, and the listener is closed
  until the door opens again.
- **The browser stays.** When Chromium ends, the keeper starts it again. A
  close of the last tab opens a blank one first; ``Browser.close`` is answered
  and not passed on. At most :data:`MAX_TABS` tabs: the next one is refused
  with a reason, a page that opens one more gets it closed again.
- **The control socket** (``/run/place-screen/control.sock``, its folder only
  for user ``screen``) answers JSON lines: ``start``, ``stop`` (browser and
  display ended on purpose), ``state``, ``watch`` (state and the agent's
  pointer as they change; it starts nothing), ``door`` (open or cut), and the
  person's hand (ADR-122 §5): ``take``, ``input``, ``hold``, ``release``,
  ``done``.
- **A person's input** reaches the browser only through that socket, only
  after ``take`` and only while the door is cut and the cut confirmed
  (:class:`Hand`). It goes to the display, not over CDP: the picture is the
  whole display, so a click on a tab, the address bar or a dialog's button
  works. A child of this program (``--xinput``) does it with X's test input
  (:class:`XInput`). Nothing a person types is ever written to the log.
- **The display** needs a cookie (``-auth``), listens neither on TCP nor in the
  abstract namespace, and its socket must belong to this user; Xvfb and
  Chromium are only executable for group ``screen`` (the image does that).

Everything a page or the agent sends is foreign input: sizes are limited, a
broken frame closes that connection only. No page content goes into a log.
Standard library only.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import pwd
import secrets
import shutil
import signal
import stat
import struct
import sys
import tempfile
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

logger = logging.getLogger("place-screen-keeper")

USER = "screen"
WIDTH, HEIGHT = 1280, 800
DISPLAY_NUMBER = 1
DOOR_HOST = "127.0.0.1"
DOOR_PORT = 9222
MAX_TABS = 12
RUN_DIR = "/run/place-screen"
CONTROL = "control.sock"
XAUTH = "xauthority"
XVFB = "/usr/bin/Xvfb"
CHROMIUM = "/usr/lib/chromium/chromium"
#: The place's way out (place-entrypoint.sh): the browser's traffic goes the
#: same way as everything else, through the guard.
PROXY = "http://127.0.0.1:18080"
START_WAIT_S = 30.0
#: Pauses before Chromium is started again; the last one repeats.
RESTART_S = (0.5, 1.0, 2.0, 5.0, 10.0)
#: Chromium that ended this often in :data:`RESTART_WINDOW_S` is given up
#: until the next request.
RESTART_MAX = 6
RESTART_WINDOW_S = 120.0
#: One CDP message from the browser (a screenshot of a long page is big).
MAX_BROWSER_MESSAGE = 64 * 1024 * 1024
#: One message from an agent connection: commands, scripts and the like. A
#: file goes by path, never in a message, so this is far above real use.
MAX_CLIENT_MESSAGE = 16 * 1024 * 1024
MAX_HTTP_HEAD = 16 * 1024
MAX_CONTROL_LINE = 64 * 1024
#: A watcher that reads slower than this falls behind: its messages are
#: dropped (the next state says where things are), never queued without end.
MAX_WATCH_BUFFER = 256 * 1024
CLOSE_GRACE_S = 0.2
#: No browser runs: it starts only for the agent (ADR-122 §2).
NO_PAGE = "no_page"
#: The X display's folder. The image gives it to `screen` alone (0700): no
#: other user can even reach the socket, the cookie is the second lock.
X11_DIR = "/tmp/.X11-unix"
#: Every download goes here, whatever path the agent names. The image makes
#: it `screen`'s, group `agent`, 2750: the agent reads what came, writes
#: nothing; `screen` writes nowhere else on the agent's word.
DOWNLOADS = "/downloads"
#: A file the agent gives a page goes there as a copy (``DOM.setFileInputFiles``,
#: ``Input.dispatchDragEvent``), never by its own path.
STAGING = os.path.join(RUN_DIR, "uploads")
#: Where a file the agent gives a page may come from, judged by the real path
#: of the opened file: its work folder and the downloads. Owners do not count
#: there (a bind mount may show every file as the reader's own).
UPLOAD_ROOTS = ("/workspace", DOWNLOADS)
#: Also from here, if not `screen`'s (omp copies uploads to a temp folder).
SHARED_TMP = "/tmp"
MAX_UPLOAD = 256 * 1024 * 1024
STAGING_KEEP_S = 3600.0
#: The agent says ``Person has control`` to nobody: while a person holds the
#: screen the door stays bound and answers this.
PERSON_HAS_CONTROL = "person_has_control"
DOOR_TAKEN = "door_taken"
NO_BROWSER = "no_browser"
NOT_IN_CONTROL = "not_in_control"
#: The browser did not confirm that the agent is out: nobody may take over.
CUT_UNCONFIRMED = "cut_unconfirmed"
#: What the agent's model hears of its browser (``Keeper.untold``).
HANDED_BACK = "handed_back"
STARTED_ANEW = "started_anew"
#: The pages a tab starts with: none of them is a page of anybody.
NEW_TAB = ("chrome://newtab", "chrome://new-tab-page")
BLANK = ("about:blank", *NEW_TAB)


def untold(kind: str) -> dict:
    return {"id": secrets.token_hex(8), "kind": kind}

#: The methods an agent may send (one per line, ``#`` comments). Root's file
#: in the image; the copy next to this program in the repository.
ALLOW_FILE = "/usr/local/share/place-screen/allowed-methods.txt"
_ALLOW_BESIDE = "place-screen-allowed-methods.txt"
#: Bytes waiting for one agent connection; past it that connection is closed
#: (one that does not read must not grow the keeper until the memory killer
#: comes).
MAX_CLIENT_QUEUE = 32 * 1024 * 1024
#: The same for all agent connections together, and how many there may be:
#: many connections that do not read would otherwise grow the keeper all the same.
MAX_AGENT_QUEUE = 64 * 1024 * 1024
MAX_AGENT_CONNECTIONS = 16
#: Calls of one connection the browser has not answered yet. At the limit the
#: keeper reads no more from that connection until answers come: a flood waits
#: in the agent's own socket, not in the keeper or the browser (one connection
#: sent 1.3 million calls in 7 s; the memory killer took the browser).
MAX_IN_FLIGHT = 512
#: How long a cut waits for the browser to detach each session.
DETACH_WAIT_S = 5.0
#: A person's control ends by itself when MC has not said ``hold`` for so
#: long (MC says it every half minute): never a door that stays cut because
#: MC, its database or its Redis are gone.
HOLD_S = 900.0
#: One input event may take so long in the browser; a page that hangs (an
#: open dialog) does not hold the events after it for ever.
INPUT_WAIT_S = 5.0
#: Ctrl+L reaches the address bar only after the page in front has passed the
#: key on: what is pressed sooner goes to the page (measured on Chromium's new
#: tab page: the Backspace and the first letter were lost).
READY_SETTLE_S = 0.15
#: Text of one ``text`` event, as in interface A.
MAX_TEXT = 4000
MAX_WHEEL = 2000.0
#: How long an agent connection cut for a person stays open, answering each
#: call with ``person_has_control`` (omp then says why instead of "Session
#: closed", measured); after that it is closed and the door answers 503.
REFUSE_S = 30.0
#: Picture pixels per wheel notch on the display, and the most notches of one event.
WHEEL_STEP = 50.0
MAX_NOTCHES = 40
TEXT_PIECE = 64  # characters per act of the X child: a give-back stops the rest
SPARE_CODES = 16  # free key codes the X child maps at once for characters the keyboard lacks
#: Open menus closed with Escape at the give-back, at most this many.
MAX_ESCAPES = 3
#: How long a cut waits for closed stray pages to be gone from the browser's list.
STRAY_WAIT_S = 1.0
#: How often a door that somebody else holds is tried again.
DOOR_RETRY_S = 2.0
#: Display numbers tried, from DISPLAY_NUMBER on: Xvfb's lock lies in /tmp,
#: where the agent can put a file the keeper may not remove.
DISPLAY_TRIES = 32
LOCK_DIR = "/tmp"
#: Where the display's framebuffer file lies (memory, not the disk: it
#: changes with every picture), in a folder of a random name only ``screen``
#: may enter; ``<run_dir>/fb`` points to it, for the helper. Not MIT-SHM: its
#: segments are open to every user of the IPC namespace, the agent too.
FB_ROOT = "/dev/shm"
FB_LINK = "fb"
#: The browser and the display go before the keeper when memory runs out.
OOM_SCORE = 500
_FLAT = frozenset({"Target.attachToTarget", "Target.setAutoAttach"})
_TO_THE_WEB = frozenset({"Page.navigate", "Target.createTarget", "Fetch.continueRequest"})
_WEB = ("http://", "https://", "data:", "blob:")
_DOWNLOAD_METHODS = frozenset({"Browser.setDownloadBehavior", "Page.setDownloadBehavior"})
_FILE_METHODS = frozenset({"DOM.setFileInputFiles", "Input.dispatchDragEvent"})
_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
#: Not counted as tabs: Chromium's own pages behind its UI.
_NOT_TABS = ("chrome://omnibox-popup", "chrome-untrusted://", "devtools://")
#: Chromium's own pages its menus open (settings, downloads, extensions, the
#: profile manager in a window of its own with nothing to close it): the
#: policy blocks their content, the keeper closes them at once. The new tab
#: page stays.
_KEPT_OWN_PAGES = ("chrome://newtab", "chrome://new-tab-page", "chrome://omnibox-popup")


def closed_at_once(info: dict) -> bool:
    url = str(info.get("url", ""))
    return info.get("type") == "page" and url.startswith("chrome://") and not url.startswith(_KEPT_OWN_PAGES)


def is_tab(info: dict) -> bool:
    return info.get("type") == "page" and not str(info.get("url", "")).startswith(_NOT_TABS)


def browsers_own(info: Any) -> bool:
    """A page of Chromium's own UI (the omnibox popup), or the tab around it:
    not the agent's. Its puppeteer took one for a tab, could not use it and
    lost minutes; hiding the page but not its tab left puppeteer waiting for
    ever for the page inside."""
    return (isinstance(info, dict) and info.get("type") in ("page", "tab")
            and str(info.get("url", "")).startswith(_NOT_TABS))


def load_list(path) -> tuple[frozenset, dict[str, frozenset]]:
    """The allow-list and, for the methods that say so (``Method: a b``),
    the only parameters that pass. Without the file nothing passes."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        logger.error("allow_list_missing path=%s", path)
        return frozenset(), {}
    methods, params = set(), {}
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, colon, rest = line.partition(":")
        name = name.strip()
        methods.add(name)
        if colon:
            params[name] = frozenset(rest.split())
    return frozenset(methods), params


def load_allowed(path) -> frozenset:
    """The allow-list; without it nothing passes."""
    return load_list(path)[0]


def _allow_file() -> str:
    if os.path.exists(ALLOW_FILE):
        return ALLOW_FILE
    return os.path.join(os.path.dirname(os.path.realpath(__file__)), _ALLOW_BESIDE)


def to_the_web(url: Any) -> bool:
    """http, https, data:, blob: or a blank page; nothing of the machine or the browser."""
    if not isinstance(url, str):
        return False
    low = url.lstrip("".join(map(chr, range(33)))).lower()
    return low.startswith(_WEB) or low in ("", "about:blank") or low.startswith(("about:blank#", "about:blank?"))


def child_limits(score_path: str = "/proc/self/oom_score_adj") -> None:
    """In the display's and the browser's child, before exec: the memory
    killer takes them first, and they end with the keeper."""
    with contextlib.suppress(OSError):
        with open(score_path, "w") as fh:
            fh.write(str(OOM_SCORE))
    with contextlib.suppress(Exception):
        import ctypes

        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG


class CdpError(Exception):
    def __init__(self, message: str, code: int = -32000) -> None:
        super().__init__(message)
        self.code = code


# ── WebSocket (RFC 6455, server side) ───────────────────────────────────


def ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode() + _WS_GUID).digest()).decode()


def ws_frame(payload: bytes, opcode: int = 1) -> bytes:
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


def _fd_path(fd: int) -> str | None:
    """The real path of an open file: what was opened, not what a path
    names now."""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
    try:  # macOS, for the tests
        import fcntl
        return fcntl.fcntl(fd, 50, b"\0" * 1024).split(b"\0", 1)[0].decode()
    except (OSError, ImportError, AttributeError):
        return None


def _xor(data: bytes, mask: bytes) -> bytes:
    """Unmask in one go: byte by byte a big message held the keeper (and
    every watcher) for seconds."""
    n = len(data)
    if not n:
        return b""
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


async def ws_read(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes | None:
    """One whole message from a client; None at a close or a broken frame."""
    parts: list[bytes] = []
    size = 0
    while True:
        try:
            b0, b1 = await reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        fin, opcode, masked, n = b0 & 0x80, b0 & 0x0F, b1 & 0x80, b1 & 0x7F
        try:
            if n == 126:
                n = struct.unpack(">H", await reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await reader.readexactly(8))[0]
            if not masked or size + n > MAX_CLIENT_MESSAGE:
                return None  # a client must mask; too big is broken
            mask = await reader.readexactly(4)
            data = _xor(await reader.readexactly(n), mask)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        if opcode == 8:
            return None
        if opcode == 9:
            writer.write(ws_frame(bytes(data), 10))
            continue
        if opcode == 10:
            continue
        if opcode not in (0, 1, 2) or (opcode == 0 and not parts and size == 0 and not fin):
            return None
        parts.append(bytes(data))
        size += n
        if fin:
            return b"".join(parts)


# ── the browser's sessions, the agent's connections ─────────────────────


def _person_has_control() -> dict:
    return {"code": -32000, "message": PERSON_HAS_CONTROL
            + ": a person has taken over this browser; wait until they give it back"}


class Client:
    """One connection through the agent door (``kind`` ``agent``) or the
    keeper's own work. ``root`` is the session its plain messages go to."""

    def __init__(self, keeper: "Keeper", send: Callable[[dict], None], close: Callable[[], None],
                 kind: str = "agent") -> None:
        self.keeper, self._send, self._close, self.kind = keeper, send, close, kind
        self.root: str | None = None
        self.sessions: set[str] = set()
        self.closed = False
        self.queued = 0  # bytes not yet written to it
        self.transport_gone = False  # its socket was aborted after the close
        self.in_flight = 0  # calls passed to the browser, not answered yet
        self.refusing = False  # cut for a person: every call hears person_has_control
        self.room = asyncio.Event()
        self.room.set()

    def answered(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)
        if self.in_flight < MAX_IN_FLIGHT:
            self.room.set()

    def send(self, msg: dict) -> None:
        if not self.closed:
            self._send(msg)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            with contextlib.suppress(Exception):
                self._close()
        self.room.set()


class Keeper:
    """The router between the browser's one pipe and everybody who uses it.
    ``transport`` sends one CDP message (bytes, no terminator) to Chromium;
    :meth:`from_browser` is fed every message Chromium sends."""

    def __init__(self, *, max_tabs: int = MAX_TABS, width: int = WIDTH, height: int = HEIGHT,
                 allowed: frozenset | None = None, params: dict[str, frozenset] | None = None) -> None:
        self.max_tabs, self.width, self.height = max_tabs, width, height
        if allowed is None:
            allowed, listed = load_list(_allow_file())
            params = listed if params is None else params
        self.allowed = allowed
        self.params: dict[str, frozenset] = params or {}
        self._said: set[str] = set()  # refusals already in the log
        self._session_target: dict[str, str] = {}
        self._leaving: set[str] = set()  # told to detach, not confirmed yet
        self.browser_target: str | None = None  # the browser's own target id
        self.transport: Callable[[bytes], None] | None = None
        self._next = 0
        self._pending: dict[int, tuple[Client | None, Any]] = {}
        self.clients: set[Client] = set()
        self._owner: dict[str, Client] = {}  # session id -> who made it
        self.targets: dict[str, dict] = {}
        self.front: str | None = None  # the tab last opened, shown or changed
        self.door_open = True
        self.person = False  # a person has control (:class:`Hand`)
        #: What the agent's model has not heard of its browser yet, the latest
        #: only (``/mc/hand-back`` at the door): ``{"id", "kind"}``, HANDED_BACK
        #: (a person gave it back, the page as they left it) or STARTED_ANEW
        #: (it ended, the page is gone).
        self.untold: dict | None = None
        #: The model holds a page of this browser: an agent connection was in
        #: it, or a person handed it back. Only then is its end told.
        self.page_known = False
        self.door_taken = False
        self.cut_failed = False  # the last cut was not confirmed: nobody may be let in
        self.agent_queued = 0  # bytes waiting for all agent connections together
        self.display: int | None = None
        self.screen = "off"
        self.reason: str | None = NO_PAGE
        self.product = ""
        self.watchers: set[Callable[[dict], None]] = set()
        self._layout: dict[str, tuple[float, float]] = {}
        # The keeper's own session on each tab, with Page enabled from the
        # start: Chromium gives a dialog only to sessions that had Page
        # enabled when it opened. Without one of the keeper's, a dialog the
        # agent left open goes to Chromium's own window at the cut, where CDP
        # input cannot reach it, and a new Page.enable waits behind it.
        self.watch: dict[str, str] = {}  # tab -> session
        self.refusing: set[Client] = set()  # agent connections cut for a person, still open
        self._watched: dict[str, str] = {}  # session -> tab
        self.dialogs: dict[str, dict] = {}  # tab -> {"type", "answer"} of its open dialog
        self.downloads = DOWNLOADS
        self.staging = STAGING
        self.upload_roots: tuple[str, ...] = UPLOAD_ROOTS
        self.shared_tmp = SHARED_TMP

    # -- to and from the browser ----------------------------------------

    def attach(self, transport: Callable[[bytes], None]) -> None:
        self.transport = transport

    def detach(self) -> None:
        """The browser ended: every waiting call fails, every agent
        connection is closed (its sessions are gone with the browser)."""
        self.transport = None
        if self.page_known:  # else what is untold stays: a browser nobody used ended
            self.untold = untold(STARTED_ANEW)
        self.page_known = False
        for client, waiter in list(self._pending.values()):
            if client is None and not waiter.done():
                waiter.set_exception(CdpError("browser_ended"))
        self._pending.clear()
        for client in list(self.clients):
            client.close()
        self.clients.clear()
        self._owner.clear()
        self._session_target.clear()
        self._leaving.clear()
        self.targets.clear()
        self.front = None
        self._layout.clear()
        self.watch.clear()
        self._watched.clear()
        self.dialogs.clear()

    def _out(self, msg: dict) -> None:
        if self.transport is None:
            raise CdpError("browser_not_running")
        self.transport(json.dumps(msg, separators=(",", ":")).encode())

    async def call(self, method: str, params: dict | None = None, session: str | None = None,
                   timeout: float = 15.0) -> dict:
        """The keeper's own command; its answer never reaches anybody else."""
        self._next += 1
        mid = self._next
        waiter = asyncio.get_running_loop().create_future()
        self._pending[mid] = (None, waiter)
        msg: dict = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            self._out(msg)
            return await asyncio.wait_for(waiter, timeout)
        finally:
            self._pending.pop(mid, None)

    def from_browser(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            logger.warning("browser_sent_bad_json")
            return
        if not isinstance(msg, dict):
            return
        if "id" in msg:
            self._answer(msg)
        else:
            self._event(msg)

    def _answer(self, msg: dict) -> None:
        entry = self._pending.pop(msg.get("id"), None)
        if entry is None:
            return
        client, ref = entry
        if client is not None:
            client.answered()
        if client is None:
            if not ref.done():
                if "error" in msg:
                    ref.set_exception(CdpError(str(msg["error"].get("message", "error"))))
                else:
                    ref.set_result(msg.get("result") or {})
            return
        their_id, their_session, method, target = ref
        result = msg.get("result")
        if isinstance(result, dict) and isinstance(result.get("sessionId"), str) and not client.closed:
            self._own(client, result["sessionId"], target)  # attachToTarget
        if method == "Target.getTargets" and isinstance(result, dict) and isinstance(result.get("targetInfos"), list):
            result = {**result, "targetInfos": [i for i in result["targetInfos"] if not browsers_own(i)]}
        out = {"id": their_id}
        if "error" in msg:
            out["error"] = msg["error"]
        else:
            out["result"] = result if result is not None else {}
        if their_session:
            out["sessionId"] = their_session
        client.send(out)

    def _own(self, client: Client, session: str, target: Any = None) -> None:
        if client.closed:
            return
        client.sessions.add(session)
        self._owner[session] = client
        if isinstance(target, str):
            self._session_target[session] = target

    def _own_targets(self, client: Client) -> set[str]:
        """Targets this connection has a session on; never the browser's own."""
        own = {self._session_target[s] for s in client.sessions if s in self._session_target}
        return own - {self.browser_target}

    def _drop(self, session: str) -> None:
        self._session_target.pop(session, None)
        client = self._owner.pop(session, None)
        if client is not None:
            client.sessions.discard(session)
        self._layout.pop(session, None)

    def _event(self, msg: dict) -> None:
        method, params = msg.get("method"), msg.get("params") or {}
        session = msg.get("sessionId")
        if session is None:
            self._root_event(method, params)
            return
        if session in self._watched:
            tab = self._watched[session]
            if method == "Page.javascriptDialogOpening":
                kind = params.get("type")
                self.dialogs[tab] = {"type": kind if kind in ("alert", "confirm", "prompt", "beforeunload")
                                     else "alert", "answer": ""}
            elif method == "Page.javascriptDialogClosed":
                self.dialogs.pop(tab, None)
            return
        client = self._owner.get(session)
        if client is None:
            return
        if browsers_own(params.get("targetInfo")):
            if method == "Target.attachedToTarget" and isinstance(params.get("sessionId"), str):
                asyncio.get_running_loop().create_task(self._detach(params["sessionId"], session))
            return
        if method == "Target.attachedToTarget" and isinstance(params.get("sessionId"), str):
            info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
            self._own(client, params["sessionId"], info.get("targetId"))
        elif method == "Target.detachedFromTarget" and isinstance(params.get("sessionId"), str):
            if params["sessionId"] not in client.sessions:
                return  # one it never had (the browser's own, detached at once)
            self._drop(params["sessionId"])
        if session == client.root:
            msg = {k: v for k, v in msg.items() if k != "sessionId"}
        client.send(msg)

    def _root_event(self, method: str | None, params: dict) -> None:
        info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else None
        if info and method in ("Target.targetCreated", "Target.targetInfoChanged") and closed_at_once(info):
            self.targets.pop(info["targetId"], None)
            if self.front == info["targetId"]:
                tabs = [t for t, i in self.targets.items() if is_tab(i)]
                self.front = tabs[-1] if tabs else None
            logger.info("browser_page_closed")
            asyncio.get_running_loop().create_task(self._close_page(info["targetId"]))
            self._changed()
            return
        if method == "Target.targetCreated" and info:
            self.targets[info["targetId"]] = info
            if is_tab(info):
                self.front = info["targetId"]
                self.watch_tab(info["targetId"])
                if self.tab_count() > self.max_tabs:
                    asyncio.get_running_loop().create_task(self._close_extra(info["targetId"]))
            self._changed()
        elif method == "Target.targetInfoChanged" and info:
            self.targets[info["targetId"]] = info
            if is_tab(info):
                self.front = info["targetId"]
            self._changed()
        elif method == "Target.targetDestroyed":
            tid = params.get("targetId")
            self.targets.pop(tid, None)
            self._watched.pop(self.watch.pop(tid, None), None)
            self.dialogs.pop(tid, None)
            if self.front == tid:
                tabs = [t for t, i in self.targets.items() if is_tab(i)]
                self.front = tabs[-1] if tabs else None
            if self.tab_count() == 0 and self.transport is not None:
                asyncio.get_running_loop().create_task(self._blank())
            self._changed()
        elif method == "Target.detachedFromTarget" and isinstance(params.get("sessionId"), str):
            self._drop(params["sessionId"])
            tab = self._watched.pop(params["sessionId"], None)
            if tab is not None and self.watch.get(tab) == params["sessionId"]:
                del self.watch[tab]
                self.dialogs.pop(tab, None)

    def watch_tab(self, tab: str) -> None:
        if tab not in self.watch and self.transport is not None:
            self.watch[tab] = ""  # on its way: asked once
            asyncio.get_running_loop().create_task(self._watch(tab))

    async def _watch(self, tab: str) -> None:
        try:
            got = await self.call("Target.attachToTarget", {"targetId": tab, "flatten": True}, timeout=INPUT_WAIT_S)
        except (CdpError, asyncio.TimeoutError):
            if self.watch.get(tab) == "":
                del self.watch[tab]
            return
        session = got.get("sessionId")
        if tab not in self.targets or self.watch.get(tab) != "" or not isinstance(session, str):
            if isinstance(session, str):
                with contextlib.suppress(CdpError, asyncio.TimeoutError):
                    await self.call("Target.detachFromTarget", {"sessionId": session}, timeout=DETACH_WAIT_S)
            return
        self.watch[tab], self._watched[session] = session, tab
        with contextlib.suppress(CdpError, asyncio.TimeoutError):
            await self.call("Page.enable", session=session, timeout=INPUT_WAIT_S)

    async def _close_page(self, target: str) -> None:
        with contextlib.suppress(Exception):
            await self.call("Target.closeTarget", {"targetId": target})

    async def _close_extra(self, target: str) -> None:
        logger.info("tab_refused reason=tab_limit")
        with contextlib.suppress(Exception):
            await self.call("Target.closeTarget", {"targetId": target})

    async def _blank(self) -> None:
        with contextlib.suppress(Exception):
            if self.tab_count() == 0:
                await self.call("Target.createTarget", {"url": "about:blank"})

    def shows_a_page(self) -> bool:
        """A tab past a blank start page (a browser that ended has none)."""
        return any(self.shows_a_page_in(i) for i in self.targets.values())

    @staticmethod
    def shows_a_page_in(info: dict) -> bool:
        return is_tab(info) and not str(info.get("url", "") or BLANK[0]).startswith(BLANK)

    def tab_count(self) -> int:
        return sum(1 for i in self.targets.values() if is_tab(i))

    # -- from a client ----------------------------------------------------

    def from_client(self, client: Client, msg: Any) -> None:
        """One message from an agent connection: checked, maybe answered
        here, else passed on with an id of the keeper's own."""
        if client.closed:
            return
        if not isinstance(msg, dict) or not isinstance(msg.get("id"), int) or not isinstance(msg.get("method"), str):
            return
        their_id, method = msg["id"], msg["method"]
        if client.refusing:
            session = msg.get("sessionId")
            client.send({"id": their_id, "error": _person_has_control(),
                         **({"sessionId": session} if isinstance(session, str) else {})})
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        session = msg.get("sessionId")
        if session is not None and (not isinstance(session, str) or session not in client.sessions):
            client.send({"id": their_id, "error": {"code": -32001, "message": "Session with given id not found."},
                         **({"sessionId": session} if isinstance(session, str) else {})})
            return
        try:
            params = self._checked(client, method, params)
        except CdpError as exc:
            out = {"id": their_id, "error": {"code": exc.code, "message": str(exc)}}
            client.send({**out, **({"sessionId": session} if session else {})})
            return
        reply = self._intercept(client, method, params, session)
        if reply is not None:
            asyncio.get_running_loop().create_task(self._answer_here(client, their_id, session, reply))
            return
        self._pass(client, their_id, session, method, params)

    def _pass(self, client: Client, their_id: int, session: str | None, method: str, params: dict) -> None:
        self._next += 1
        mid = self._next
        self._pending[mid] = (client, (their_id, session, method, params.get("targetId")))
        client.in_flight += 1
        if client.in_flight >= MAX_IN_FLIGHT:
            client.room.clear()
        out: dict = {"id": mid, "method": method, "params": params}
        target_session = session or client.root
        if target_session:
            out["sessionId"] = target_session
        try:
            self._out(out)
        except CdpError as exc:
            self._pending.pop(mid, None)
            client.answered()
            client.send({"id": their_id, "error": {"code": exc.code, "message": str(exc)}})
            return
        if method == "Input.dispatchMouseEvent" and session:
            asyncio.get_running_loop().create_task(self._pointer(session, params))

    def _refuse(self, method: str, why: str, code: int = -32000) -> CdpError:
        """The error names the method; each name and reason is logged once, never a parameter."""
        key = f"{method} {why}"
        if key not in self._said and len(self._said) < 4096:
            self._said.add(key)
            logger.warning("call_refused method=%s reason=%s", method, why)
        if why == "not_allowed":
            return CdpError(f"'{method}' wasn't found: not allowed in a place's browser", -32601)
        return CdpError(f"refused: {method}: {why}", code)

    def _checked(self, client: Client, method: str, params: dict) -> dict:
        """Only what is on the allow-list, and only with ids of the
        connection's own or a tab: the browser does what it is told as
        `screen`, so no call may reach past the page, outlive the
        connection, or open a way around the keeper (ADR-122 §2)."""
        if method not in self.allowed:
            raise self._refuse(method, "not_allowed")
        known = self.params.get(method)
        if known is not None and not set(params) <= known:
            for name in sorted(set(params) - known)[:16]:
                key = f"{method} {name}"
                if key not in self._said and len(self._said) < 4096:
                    self._said.add(key)
                    logger.warning("param_dropped method=%s param=%s", method, name[:64])
            params = {k: v for k, v in params.items() if k in known}
        if method in _FLAT and params.get("flatten") is not True:
            raise self._refuse(method, "only with flatten true")
        if "sessionId" in params and params["sessionId"] not in client.sessions:
            raise self._refuse(method, "sessionId is not this connection's own")
        if "targetId" in params:
            info = self.targets.get(params["targetId"]) if isinstance(params["targetId"], str) else None
            # the browser's own target: a session on it (puppeteer's browser.target().createCDPSession())
            # is one more flat session through the keeper, nothing else may use its id
            browser = (params["targetId"] == self.browser_target is not None
                       and method in ("Target.attachToTarget", "Target.getTargetInfo"))
            if not (browser or (info is not None and is_tab(info)) or params["targetId"] in self._own_targets(client)):
                raise self._refuse(method, "targetId is neither a tab nor this connection's own")
        if "browserContextId" in params:
            contexts = {i.get("browserContextId") for i in self.targets.values() if is_tab(i)}
            if params["browserContextId"] not in contexts - {None}:
                raise self._refuse(method, "browserContextId holds no tab")
        if method in _TO_THE_WEB and "url" in params and not to_the_web(params["url"]):
            raise self._refuse(method, "url: only http, https, data:, blob: and about:blank")
        if method == "Network.loadNetworkResource":
            url = str(params.get("url", ""))
            if not url.lower().startswith(("http://", "https://")):
                raise self._refuse(method, "url: only http and https")
        if method in _DOWNLOAD_METHODS:
            params = dict(params)
            if params.get("behavior") in ("allow", "allowAndName", "default"):
                params["downloadPath"] = self.downloads
            else:
                params.pop("downloadPath", None)
        return params

    def _stage(self, paths: Any) -> list[str]:
        """Copies of the files the agent names, in a folder of `screen`'s own.
        A file of `screen` passes only from the downloads folder: the check
        is made on the open file, so a link switched in between gains nothing."""
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths) or len(paths) > 32:
            raise CdpError("file_refused: a list of paths")
        os.makedirs(self.staging, mode=0o700, exist_ok=True)
        now = time.time()
        for old in os.listdir(self.staging):
            with contextlib.suppress(OSError):
                full = os.path.join(self.staging, old)
                if now - os.lstat(full).st_mtime > STAGING_KEEP_S:
                    for f in os.listdir(full):
                        os.unlink(os.path.join(full, f))
                    os.rmdir(full)
        folder = os.path.join(self.staging, secrets.token_hex(8))
        os.mkdir(folder, 0o700)
        out = []
        for path in paths:
            name = os.path.basename(path) or "file"
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                raise CdpError("file_refused: not readable") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_UPLOAD:
                    raise CdpError("file_refused: not a file, or too large")
                if not self._may_give(_fd_path(fd), st):
                    raise CdpError("file_refused: only files of the work folder, the downloads or the agent's temp")
                target = os.path.join(folder, name)
                with os.fdopen(os.dup(fd), "rb") as src, open(target, "xb") as dst:
                    copied = 0
                    while chunk := src.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > MAX_UPLOAD:
                            raise CdpError("file_refused: too large")
                        dst.write(chunk)
                out.append(target)
            finally:
                os.close(fd)
        return out

    def _may_give(self, real: str | None, st: os.stat_result) -> bool:
        """``real``: the path of the file as opened (links resolved, no race)."""
        if real is None:
            return False

        def inside(root: str) -> bool:
            root = os.path.realpath(root)
            return os.path.commonpath([real, root]) == root

        if any(inside(r) for r in self.upload_roots):
            return True
        return inside(self.shared_tmp) and st.st_uid != os.getuid()

    def _intercept(self, client: Client, method: str, params: dict, session: str | None = None):
        """None: pass on. Else a coroutine function whose result is the answer."""
        if method in _FILE_METHODS:
            async def give() -> dict:
                p = dict(params)
                if method == "DOM.setFileInputFiles":
                    p["files"] = await asyncio.to_thread(self._stage, p.get("files"))
                else:
                    data = dict(p.get("data") or {})
                    if data.get("files"):
                        data["files"] = await asyncio.to_thread(self._stage, data["files"])
                    p["data"] = data
                self._still_in(client)  # the copy took a while: a cut may have come
                return await self.call(method, p, session=session or client.root)
            return give
        if method == "Browser.close":
            async def keep() -> dict:
                return {}
            return keep
        if method == "Target.createTarget":
            async def create() -> dict:
                self._still_in(client)
                if self.tab_count() >= self.max_tabs:
                    raise CdpError(f"tab_limit: at most {self.max_tabs} tabs, close one first")
                return await self.call("Target.createTarget", params)
            return create
        if method == "Target.closeTarget":
            async def close() -> dict:
                self._still_in(client)
                return await self.close_tab(str(params.get("targetId", "")))
            return close
        return None

    def _still_in(self, client: Client) -> None:
        """Right before the browser acts on a call that waited: never after a cut."""
        if client.closed or (client.kind == "agent" and not self.door_open):
            raise CdpError(PERSON_HAS_CONTROL)

    async def _answer_here(self, client: Client, their_id: int, session: str | None, make) -> None:
        try:
            out: dict = {"id": their_id, "result": await make()}
        except CdpError as exc:
            out = {"id": their_id, "error": {"code": exc.code, "message": str(exc)}}
        except asyncio.TimeoutError:
            out = {"id": their_id, "error": {"code": -32000, "message": "browser_not_answering"}}
        if session:
            out["sessionId"] = session
        client.send(out)

    async def close_tab(self, target: str) -> dict:
        """The last tab is never closed alone: a blank one comes first."""
        info = self.targets.get(target)
        if info is not None and is_tab(info) and self.tab_count() <= 1:
            await self.call("Target.createTarget", {"url": "about:blank"})
        return await self.call("Target.closeTarget", {"targetId": target})

    async def new_tab(self, url: str) -> dict:
        if not to_the_web(url):
            raise CdpError("refused: url: only http, https, data:, blob: and about:blank")
        if self.tab_count() >= self.max_tabs:
            raise CdpError(f"tab_limit: at most {self.max_tabs} tabs, close one first")
        made = await self.call("Target.createTarget", {"url": url or "about:blank"})
        return self.targets.get(made.get("targetId"), {"targetId": made.get("targetId"), "type": "page",
                                                        "url": url, "title": ""})

    async def open_client(self, client: Client, page: str | None = None) -> None:
        """A browser session of its own, or one on a page (``/devtools/page/…``)."""
        if page is None:
            got = await self.call("Target.attachToBrowserTarget")
        else:
            if page not in self.targets:
                raise CdpError("no_such_target")
            got = await self.call("Target.attachToTarget", {"targetId": page, "flatten": True})
        session = got["sessionId"]
        client.root = session
        self.clients.add(client)
        self.page_known = self.page_known or client.kind == "agent"
        self._own(client, session, page)

    def close_client(self, client: Client) -> list:
        """A connection ended: its sessions are detached, nothing of it stays.
        Chromium ends with a session what it set up there (interception,
        scripts for new documents, emulation, screencast; measured in a place)."""
        client.close()
        self.refusing.discard(client)
        return self._let_sessions_go(client)

    def refuse_client(self, client: Client) -> list:
        """Cut for a person: its sessions are detached as at a close, but the
        connection stays open for :data:`REFUSE_S` and answers every call
        with ``person_has_control``. Closed at once, omp's next call failed
        with "Session closed" and it tried again and again (measured)."""
        client.refusing = True
        self.refusing.add(client)
        asyncio.get_running_loop().call_later(REFUSE_S, self.end_refusing, client)
        return self._let_sessions_go(client)

    def end_refusing(self, client: Client | None = None) -> None:
        for c in [client] if client is not None else list(self.refusing):
            if c in self.refusing:
                self.refusing.discard(c)
                c.close()

    def _let_sessions_go(self, client: Client) -> list:
        self.clients.discard(client)
        sessions = list(client.sessions)
        for s in sessions:
            self._owner.pop(s, None)
            self._session_target.pop(s, None)
        client.sessions.clear()
        if self.transport is None:
            return []
        loop = asyncio.get_running_loop()
        self._leaving.update(sessions)
        return [loop.create_task(self._detach(s)) for s in reversed(sessions)]  # children first, the root last

    async def _detach(self, session: str, parent: str | None = None) -> None:
        with contextlib.suppress(asyncio.TimeoutError, OSError):
            with contextlib.suppress(CdpError):  # it answered: no such session, so gone too
                await self.call("Target.detachFromTarget", {"sessionId": session}, session=parent,
                                timeout=DETACH_WAIT_S)
            self._leaving.discard(session)

    # -- the agent door -----------------------------------------------------

    async def cut(self) -> int:
        """Every agent connection closed, and done only when the browser has
        detached each of its sessions: before that the agent could still
        catch what the person sends. Also those of a connection that ended
        by itself just before. A browser that does not say so in time is a
        cut that failed (``cut_unconfirmed``): the door stays closed and no
        person may be let in; a second cut asks again."""
        self.door_open = False
        agents = [c for c in self.clients if c.kind == "agent"]
        self._tell_waiting(agents)
        again = list(self._leaving)
        waits = [t for client in agents for t in self.refuse_client(client)]
        waits += [asyncio.get_running_loop().create_task(self._detach(s)) for s in again]
        if waits:
            await asyncio.wait(waits, timeout=DETACH_WAIT_S + 1.0)
        strays = await self._close_strays()
        self.cut_failed = bool(self._leaving) or strays is False
        self._changed()
        if self.cut_failed:
            logger.error("cut_unconfirmed sessions=%d strays=%s", len(self._leaving), strays)
            raise CdpError(CUT_UNCONFIRMED)
        return len(agents)

    def _tell_waiting(self, agents: list[Client]) -> None:
        """A call of the agent's that waits for the browser hears why it ends:
        the agent's tool can say it."""
        for mid, (client, ref) in list(self._pending.items()):
            if client is not None and client in agents:
                their_id, their_session = ref[0], ref[1]
                out: dict = {"id": their_id, "error": _person_has_control()}
                if their_session:
                    out["sessionId"] = their_session
                client.send(out)
                client.answered()  # it counted against the connection's limit
                self._pending.pop(mid, None)

    async def _close_strays(self) -> int | bool:
        """Every page that is no tab in the strip (a hidden one, kept alive by
        a tab target without a place in the strip) is closed: it would live on
        unseen while the person has control. Chromium's own popup stays.
        Closed in parallel, then asked again (closeTarget answers before the
        page is gone): False if one is still there or the browser does not
        say what it has; a page that went by itself in between is fine."""
        if self.transport is None:
            return 0
        strays = await self._strays()
        if not strays:
            return 0 if strays is not None else False

        async def close(target: str) -> None:
            with contextlib.suppress(CdpError, asyncio.TimeoutError, OSError):
                await self.call("Target.closeTarget", {"targetId": target}, timeout=DETACH_WAIT_S)

        await asyncio.wait([asyncio.get_running_loop().create_task(close(t)) for t in strays],
                           timeout=DETACH_WAIT_S + 0.5)
        deadline = time.monotonic() + STRAY_WAIT_S
        while True:
            left = await self._strays()
            if left is not None and not left:  # none left (gone by itself is fine too)
                logger.warning("strays_closed n=%d", len(strays))
                return len(strays)
            if time.monotonic() >= deadline:
                logger.error("strays_left n=%d", len(left) if left is not None else -1)
                return False
            await asyncio.sleep(0.1)

    async def _strays(self) -> list[str] | None:
        """The pages outside the tab strip now; None: the browser did not say,
        or it said no tab with a place in the strip (a browser that does not
        show the strip: everything would look like a stray, and closing all of
        it is no cut either)."""
        try:
            got = await self.call("Target.getTargets", {"filter": [{}]}, timeout=min(DETACH_WAIT_S, STRAY_WAIT_S))
        except (CdpError, asyncio.TimeoutError, OSError):
            return None
        infos = [i for i in got.get("targetInfos") or [] if isinstance(i, dict) and isinstance(i.get("targetId"), str)]

        def in_strip(i: dict) -> bool:
            return isinstance(i.get("embedderData"), dict) and "tabStripIndex" in i["embedderData"]

        if not any(i.get("type") == "tab" and in_strip(i) for i in infos):
            return None
        return [i["targetId"] for i in infos
                if not browsers_own(i)
                and (i.get("type") == "other" or (i.get("type") == "tab" and not in_strip(i)))]

    # -- the pointer --------------------------------------------------------

    async def _pointer(self, session: str, params: dict) -> None:
        kind = params.get("type")
        x, y = params.get("x"), params.get("y")
        # Not the release: it comes right after the press at the same place, and
        # a watcher that gets only the newest pointer would lose the click.
        if kind not in ("mousePressed", "mouseMoved") or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y)):
            return
        try:
            top = await self._top(session)
        except Exception:  # noqa: BLE001 — no position, no pointer
            return
        share_x = min(max(float(x) / self.width, 0.0), 1.0)
        share_y = min(max((top + float(y)) / self.height, 0.0), 1.0)
        self.tell({"type": "pointer", "x": round(share_x, 4), "y": round(share_y, 4),
                   "click": kind == "mousePressed"})

    async def _top(self, session: str) -> float:
        """Where the page starts on the screen: the window fills it, the
        browser's own bars sit on top."""
        known = self._layout.get(session)
        now = time.monotonic()
        if known and now - known[1] < 2.0:
            return known[0]
        got = await self.call("Page.getLayoutMetrics", session=session, timeout=3.0)
        view = got.get("cssLayoutViewport") or {}
        top = max(float(self.height) - float(view.get("clientHeight") or self.height), 0.0)
        self._layout[session] = (top, now)
        return top

    # -- state for watchers --------------------------------------------------

    def state(self) -> dict:
        page = None
        if self.screen == "live" and self.front in self.targets:
            info = self.targets[self.front]
            page = {"url": str(info.get("url", "")), "title": str(info.get("title", ""))}
        live = self.screen == "live"
        return {"type": "state", "screen": self.screen, "reason": self.reason,
                "width": self.width if live else None, "height": self.height if live else None,
                "page": page, "door": self.door_state(), "control": "person" if self.person else "agent",
                "tabs": self.tab_count(), "display": self.display if live else None}

    def door_state(self) -> str:
        if self.door_taken:
            return "taken"
        if self.door_open:
            return "open"
        return "cut_failed" if self.cut_failed else "closed"

    def open_door(self) -> None:
        """The agent's again: whatever a person held ends first. A connection
        still refusing is closed: the agent connects anew."""
        self.person = False
        self.door_open, self.cut_failed = True, False
        self.end_refusing()

    def tell(self, msg: dict) -> None:
        for watcher in list(self.watchers):
            with contextlib.suppress(Exception):
                watcher(msg)

    def _changed(self) -> None:
        self.tell(self.state())

    def set_screen(self, screen: str, reason: str | None = None) -> None:
        self.screen, self.reason = screen, (reason or NO_PAGE) if screen == "off" else reason
        self._changed()


# ── the display and the browser (Linux, user ``screen``) ────────────────


def write_xauthority(path: str, cookie: bytes, display: int) -> None:
    """One FamilyWild entry (any host) for ``display``."""
    def field(b: bytes) -> bytes:
        return struct.pack(">H", len(b)) + b
    entry = struct.pack(">H", 0xFFFF) + field(b"") + field(str(display).encode()) + \
        field(b"MIT-MAGIC-COOKIE-1") + field(cookie)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(entry)


def chromium_args(profile: str, width: int, height: int, proxy: str) -> list[str]:
    return [
        "--remote-debugging-pipe",
        f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check", "--noerrdialogs",
        "--disable-features=Translate,MediaRouter,OptimizationHints",
        "--disable-session-crashed-bubble", "--hide-crash-restore-bubble",
        "--disable-dev-shm-usage", "--password-store=basic", "--disable-sync",
        "--disable-background-networking", "--disable-breakpad",
        "--window-position=0,0", f"--window-size={width},{height}",
        f"--proxy-server={proxy}",  # loopback stays direct (Chromium's default)
        "about:blank",
    ]


class Screen:
    """Xvfb and Chromium, started on the first request, Chromium started
    again whenever it ends."""

    def __init__(self, keeper: Keeper, *, run_dir: str = RUN_DIR, display: int = DISPLAY_NUMBER,
                 xvfb: str = XVFB, chromium: str = CHROMIUM, proxy: str = PROXY,
                 x11_dir: str = X11_DIR, lock_dir: str = LOCK_DIR, fb_root: str = FB_ROOT) -> None:
        self.keeper, self.run_dir, self.display = keeper, run_dir, display
        self.first_display = display
        self.xvfb_bin, self.chromium_bin, self.proxy = xvfb, chromium, proxy
        self.x11_dir, self.lock_dir, self.fb_root = x11_dir, lock_dir, fb_root
        self.fb_dir: str | None = None
        self.xvfb: asyncio.subprocess.Process | None = None
        self.browser: asyncio.subprocess.Process | None = None
        self._starting: asyncio.Task | None = None
        self._ends: list[float] = []
        self._watch: asyncio.Task | None = None
        self._restart: asyncio.Task | None = None
        self._stopping = False

    @property
    def xauth(self) -> str:
        return os.path.join(self.run_dir, XAUTH)

    def env(self) -> dict[str, str]:
        home = pwd.getpwuid(os.getuid()).pw_dir
        return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": home, "USER": USER,
                "DISPLAY": f":{self.display}", "XAUTHORITY": self.xauth, "LANG": os.environ.get("LANG", "C.UTF-8"),
                "XDG_RUNTIME_DIR": self.run_dir}

    async def ensure(self) -> None:
        """Live, or raise with a reason. Many callers wait for one start."""
        if self.keeper.screen == "live" and self.browser is not None and self.browser.returncode is None:
            return
        if self._starting is None or self._starting.done():
            self._starting = asyncio.get_running_loop().create_task(self._start())
        await asyncio.shield(self._starting)
        if self.keeper.screen != "live":
            raise CdpError(self.keeper.reason or "screen_failed")

    def _new_fb(self) -> None:
        """A new folder for the framebuffer file (0700, random name: nobody
        can put one there first), and the link to it in the run folder."""
        self._drop_fb()
        self.fb_dir = tempfile.mkdtemp(prefix="place-screen-", dir=self.fb_root)
        link = os.path.join(self.run_dir, FB_LINK)
        tmp = link + ".new"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        os.symlink(self.fb_dir, tmp)
        os.replace(tmp, link)

    def _drop_fb(self) -> None:
        if self.fb_dir is not None:
            shutil.rmtree(self.fb_dir, ignore_errors=True)
            self.fb_dir = None

    async def stop(self) -> None:
        """Browser and display ended on purpose: ``off``, and nothing starts
        them again until the next request at the door."""
        self._stopping = True
        if self._restart is not None:
            self._restart.cancel()
        for proc in (self.browser, self.xvfb):
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
        if self.xvfb is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.xvfb.wait(), 5)
        self._drop_fb()
        self.keeper.set_screen("off")

    async def _start(self) -> None:
        self._stopping = False
        self.keeper.set_screen("starting")
        try:
            await self._start_display()
            await self._start_browser()
        except CdpError as exc:
            logger.warning("screen_failed reason=%s", exc)
            self.keeper.set_screen("failed", str(exc))
            return
        self._ends = [t for t in self._ends if time.monotonic() - t < RESTART_WINDOW_S]
        self.keeper.set_screen("live")

    def _close_folder(self) -> None:
        """The display folder is ours and only ours. The real Xvfb opens it to
        all (1777) on every start; its owner closes it again, before a start
        and once the socket is there. A folder that is not ours, or not a
        folder, is never used: others could reach the socket."""
        try:
            folder = os.lstat(self.x11_dir)
            if stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.getuid() and folder.st_mode & 0o7077:
                os.chmod(self.x11_dir, 0o700, follow_symlinks=False)
                folder = os.lstat(self.x11_dir)
        except OSError:
            raise CdpError("display_open") from None
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid() or folder.st_mode & 0o7077:
            raise CdpError("display_open")

    async def _start_display(self) -> None:
        if self.xvfb is not None and self.xvfb.returncode is None:
            return
        self._close_folder()
        for n in range(self.first_display, self.first_display + DISPLAY_TRIES):
            if self._free(n):
                self.display = n
                break
        else:
            raise CdpError("display_taken")
        sock = os.path.join(self.x11_dir, f"X{self.display}")
        write_xauthority(self.xauth, secrets.token_bytes(16), self.display)
        self._new_fb()
        self.xvfb = await asyncio.create_subprocess_exec(
            self.xvfb_bin, f":{self.display}", "-screen", "0", f"{self.keeper.width}x{self.keeper.height}x24",
            "-nolisten", "tcp", "-nolisten", "local", "-auth", self.xauth, "-nocursor",
            # No shared memory: ffmpeg's x11grab took a segment of mode 0777,
            # and the agent shares the IPC namespace (it could read and write
            # every picture). The helper reads the framebuffer file instead.
            "-extension", "MIT-SHM", "-fbdir", self.fb_dir,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=self.env(), start_new_session=True, preexec_fn=child_limits)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.xvfb.returncode is not None:
                raise CdpError("display_failed")
            try:
                if os.lstat(sock).st_uid == os.getuid():
                    os.chmod(sock, 0o600)  # only its owner connects, cookie or not
                    st = os.lstat(sock)
                    if stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600:
                        self._close_folder()
                        self.keeper.display = self.display
                        return
                    raise CdpError("display_open")
            except FileNotFoundError:
                pass
            await asyncio.sleep(0.05)
        raise CdpError("display_failed")

    def _free(self, n: int) -> bool:
        """Display ``n`` is ours to start: no socket of another, and its lock
        files absent or ours (Xvfb waits 12 s and ends on a lock it cannot
        remove; the agent can put one in /tmp that `screen` may not remove)."""
        try:
            sock = os.path.join(self.x11_dir, f"X{n}")
            with contextlib.suppress(FileNotFoundError):
                if os.lstat(sock).st_uid != os.getuid():
                    return False  # somebody else's server: never connect to it
                os.unlink(sock)  # ours, from a run that ended
            for name in (f".X{n}-lock", f".tX{n}-lock"):
                path = os.path.join(self.lock_dir, name)
                with contextlib.suppress(FileNotFoundError):
                    if os.lstat(path).st_uid != os.getuid():
                        return False
                    os.unlink(path)  # ours, from a display that ended
        except OSError:
            return False
        return True

    def _attach_browser(self, send: Callable[[bytes], None]) -> None:
        """The last browser may have ended without being let go yet (its exit
        was known, the one that follows it had not woken): that first."""
        if self.keeper.transport is not None:
            self.keeper.detach()
        self.keeper.attach(send)

    async def _start_browser(self) -> None:
        loop = asyncio.get_running_loop()
        to_browser_r, to_browser_w = os.pipe()
        from_browser_r, from_browser_w = os.pipe()

        def fds() -> None:  # in the child: its pipe on 3 (commands) and 4 (answers)
            a, b = os.dup(to_browser_r), os.dup(from_browser_w)
            os.dup2(a, 3)
            os.dup2(b, 4)
            child_limits()

        profile = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, "browser")
        log = open(os.path.join(self.run_dir, "browser.log"), "ab")
        try:
            self.browser = await asyncio.create_subprocess_exec(
                self.chromium_bin, *chromium_args(profile, self.keeper.width, self.keeper.height, self.proxy),
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log, env=self.env(),
                pass_fds=(3, 4), preexec_fn=fds, start_new_session=True)
        except OSError as exc:
            for fd in (to_browser_r, to_browser_w, from_browser_r, from_browser_w):
                os.close(fd)
            raise CdpError("browser_cannot_start") from exc
        finally:
            log.close()
        os.close(to_browser_r)
        os.close(from_browser_w)
        writer = os.fdopen(to_browser_w, "wb", buffering=0)

        def send(data: bytes) -> None:
            writer.write(data + b"\0")

        reader = asyncio.StreamReader(limit=MAX_BROWSER_MESSAGE)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(from_browser_r, "rb", 0))
        self._attach_browser(send)
        self._watch = loop.create_task(self._follow(self.browser, reader, writer))
        try:
            version = await self.keeper.call("Browser.getVersion", timeout=START_WAIT_S)
            self.keeper.product = str(version.get("product", ""))
            me = await self.keeper.call("Target.getTargetInfo")
            self.keeper.browser_target = (me.get("targetInfo") or {}).get("targetId")
            await self.keeper.call("Target.setDiscoverTargets", {"discover": True})
            got = await self.keeper.call("Target.getTargets")
            for info in got.get("targetInfos") or []:
                self.keeper.targets[info["targetId"]] = info
                if is_tab(info):
                    self.keeper.front = info["targetId"]
                    self.keeper.watch_tab(info["targetId"])
            if self.keeper.tab_count() == 0:
                await self.keeper.call("Target.createTarget", {"url": "about:blank"})
        except (CdpError, asyncio.TimeoutError) as exc:
            with contextlib.suppress(ProcessLookupError):
                self.browser.kill()
            raise CdpError("browser_not_answering") from exc

    async def _follow(self, proc, reader: asyncio.StreamReader, writer) -> None:
        """Read the pipe until the browser ends, then start it again."""
        try:
            while True:
                try:
                    msg = await reader.readuntil(b"\0")
                except asyncio.IncompleteReadError:
                    break
                except asyncio.LimitOverrunError:
                    logger.warning("browser_message_too_large")
                    break
                self.keeper.from_browser(msg[:-1])
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            if self.browser is proc:
                self.keeper.detach()
                if self._stopping:
                    logger.info("browser_stopped")
                    self.keeper.set_screen("off")
                    return
                self._ends.append(time.monotonic())
                logger.warning("browser_ended code=%s", proc.returncode)
                self._restart = asyncio.get_running_loop().create_task(self._again())

    async def _again(self) -> None:
        recent = [t for t in self._ends if time.monotonic() - t < RESTART_WINDOW_S]
        if len(recent) >= RESTART_MAX:
            self.keeper.set_screen("failed", "browser_keeps_ending")
            self._ends = []
            return
        self.keeper.set_screen("starting", "browser_restarting")
        await asyncio.sleep(RESTART_S[min(len(recent) - 1, len(RESTART_S) - 1)])
        with contextlib.suppress(CdpError):
            await self.ensure()


# ── the agent door: HTTP and WebSocket on 127.0.0.1 ─────────────────────


class Door:
    def __init__(self, keeper: Keeper, ensure: Callable, *, host: str = DOOR_HOST, port: int = DOOR_PORT) -> None:
        self.keeper, self.ensure, self.host, self.port = keeper, ensure, host, port
        self.server: asyncio.AbstractServer | None = None
        self.writers: set[asyncio.StreamWriter] = set()
        self.agent_of: dict[asyncio.StreamWriter, Client] = {}  # WebSocket connections
        self.browser_id = secrets.token_hex(16)
        self._retry: asyncio.Task | None = None

    async def start(self) -> None:
        """At the keeper's start. If somebody else holds the port (the agent,
        while no keeper ran), say so and take it the moment it is free: until
        then there is no door, no agent connection and no take-over."""
        try:
            await self.open()
        except OSError:
            logger.error("door_taken port=%s", self.port)
            self.keeper.door_taken = True
            self.keeper.set_screen("failed", DOOR_TAKEN)
            self._retry = asyncio.get_running_loop().create_task(self._take_back())

    async def _take_back(self) -> None:
        while True:
            await asyncio.sleep(DOOR_RETRY_S)
            try:
                await self.bind()
            except OSError:
                continue
            logger.info("door_back port=%s", self.port)
            self.keeper.door_taken = False
            if self.keeper.screen == "failed" and self.keeper.reason == DOOR_TAKEN:
                self.keeper.set_screen("off")
            else:
                self.keeper.set_screen(self.keeper.screen, self.keeper.reason)
            return

    async def bind(self) -> None:
        """Bound once, at the keeper's start, and never let go: while a
        person has control the agent cannot take the port for itself."""
        if self.server is None:
            self.server = await asyncio.start_server(self._serve, self.host, self.port, reuse_address=True)

    async def open(self) -> None:
        await self.bind()
        self.keeper.open_door()
        self.keeper.set_screen(self.keeper.screen, self.keeper.reason)

    async def cut(self) -> int:
        """Nobody new gets in (the listener stays bound and answers 503
        ``person_has_control``), then every agent connection's sessions are
        detached; the connection itself refuses each call for a while
        (:meth:`Keeper.refuse_client`). Everything else open at the door ends."""
        try:
            return await self.keeper.cut()
        finally:
            others = [w for w in self.writers if not getattr(self.agent_of.get(w), "refusing", False)]
            if others:
                await asyncio.sleep(CLOSE_GRACE_S)  # each one's close frame first (1001, "going away")
            for w in others:
                with contextlib.suppress(Exception):
                    w.close()
                self.writers.discard(w)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.keeper.door_open:
            with contextlib.suppress(Exception):
                # read the request first: closing over unread bytes resets the line
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            with contextlib.suppress(Exception):
                await self._http(writer, 503, "application/json",
                                 json.dumps({"error": PERSON_HAS_CONTROL}).encode())
                writer.close()
            return
        self.writers.add(writer)
        try:
            await self._one(reader, writer)
        except Exception:  # noqa: BLE001 — one connection, never the keeper
            logger.exception("door_connection_failed")
        finally:
            self.writers.discard(writer)
            self.agent_of.pop(writer, None)
            with contextlib.suppress(Exception):
                writer.close()

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            return
        if len(head) > MAX_HTTP_HEAD:
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            verb, target, _ = lines[0].split(" ", 2)
        except ValueError:
            return
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        # As Chromium's own endpoint: no page may use it (Origin), no other
        # name may point at it (Host, against DNS rebinding).
        host = headers.get("host", "")
        if headers.get("origin") or host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost", "[::1]"):
            await self._http(writer, 403, "text/plain", b"refused")
            return
        path = urlsplit(target)
        if path.path == "/mc/hand-back":  # asked before every model request: starts no browser
            await self._hand_back(writer, path.query)
            return
        if path.path.startswith("/devtools/"):
            await self._websocket(reader, writer, headers, path.path)
            return
        try:
            await self.ensure()
        except CdpError as exc:
            await self._http(writer, 503, "application/json", json.dumps({"error": str(exc)}).encode())
            return
        if not self.keeper.door_open:  # cut while it waited for the screen: it does nothing
            await self._http(writer, 503, "application/json", json.dumps({"error": PERSON_HAS_CONTROL}).encode())
            return
        await self._json(writer, verb, path.path, path.query)

    async def _hand_back(self, writer: asyncio.StreamWriter, query: str) -> None:
        """``{"id"}`` of the last hand-back the model has not heard of, else
        null. ``?told=<id>``: it has it now, so that it hears of it once, in
        this conversation or another."""
        k = self.keeper
        if k.untold is not None and parse_qs(query).get("told") == [k.untold["id"]]:
            k.untold = None
        await self._http(writer, 200, "application/json", json.dumps(k.untold or {"id": None}).encode())

    async def _json(self, writer, verb: str, path: str, query: str) -> None:
        k = self.keeper
        base = f"{self.host}:{self.port}"
        if path in ("/json/version", "/json/version/"):
            body = {"Browser": k.product, "Protocol-Version": "1.3",
                    "webSocketDebuggerUrl": f"ws://{base}/devtools/browser/{self.browser_id}"}
        elif path in ("/json", "/json/", "/json/list", "/json/list/"):
            body = [self._listing(i, base) for i in k.targets.values() if is_tab(i)]
        elif path.startswith("/json/new"):
            if verb != "PUT":
                await self._http(writer, 405, "text/plain", b"Using unsafe HTTP verb GET to invoke /json/new.")
                return
            try:
                body = self._listing(await k.new_tab(unquote(query)), base)
            except CdpError as exc:
                await self._http(writer, 409, "text/plain", str(exc).encode())
                return
        elif path.startswith("/json/activate/"):
            tid = path.rsplit("/", 1)[1]
            if tid not in k.targets:
                await self._http(writer, 404, "text/plain", b"No such target id")
                return
            await k.call("Target.activateTarget", {"targetId": tid})
            k.front = tid
            await self._http(writer, 200, "text/plain", b"Target activated")
            return
        elif path.startswith("/json/close/"):
            tid = path.rsplit("/", 1)[1]
            if tid not in k.targets:
                await self._http(writer, 404, "text/plain", b"No such target id")
                return
            await k.close_tab(tid)
            await self._http(writer, 200, "text/plain", b"Target is closing")
            return
        else:
            await self._http(writer, 404, "text/plain", b"not found")
            return
        await self._http(writer, 200, "application/json", json.dumps(body).encode())

    def _listing(self, info: dict, base: str) -> dict:
        tid = info.get("targetId", "")
        return {"description": "", "devtoolsFrontendUrl": "", "id": tid, "title": info.get("title", ""),
                "type": info.get("type", "page"), "url": info.get("url", ""),
                "webSocketDebuggerUrl": f"ws://{base}/devtools/page/{tid}"}

    @staticmethod
    async def _http(writer, code: int, kind: str, body: bytes) -> None:
        reason = {200: "OK", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
                  409: "Conflict", 503: "Service Unavailable"}.get(code, "Error")
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: {kind}; charset=UTF-8\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        with contextlib.suppress(Exception):
            await writer.drain()

    async def _websocket(self, reader, writer, headers: dict, path: str) -> None:
        key = headers.get("sec-websocket-key")
        if headers.get("upgrade", "").lower() != "websocket" or not key:
            await self._http(writer, 400, "text/plain", b"not a websocket")
            return
        page = None
        if path.startswith("/devtools/page/"):
            page = path.rsplit("/", 1)[1]
        elif not path.startswith("/devtools/browser/"):
            await self._http(writer, 404, "text/plain", b"not found")
            return
        try:
            await self.ensure()
        except CdpError as exc:
            await self._http(writer, 503, "application/json", json.dumps({"error": str(exc)}).encode())
            return
        if not self.keeper.door_open:
            await self._http(writer, 503, "application/json", json.dumps({"error": PERSON_HAS_CONTROL}).encode())
            return
        if sum(1 for c in self.keeper.clients if c.kind == "agent") >= MAX_AGENT_CONNECTIONS:
            await self._http(writer, 503, "application/json", json.dumps({"error": "too_many_connections"}).encode())
            return
        out: asyncio.Queue = asyncio.Queue()
        keeper = self.keeper

        def count(n: int) -> None:
            client.queued += n
            keeper.agent_queued += n

        def send(msg: dict) -> None:
            data = ws_frame(json.dumps(msg, separators=(",", ":")).encode())
            count(len(data))
            if client.queued > MAX_CLIENT_QUEUE:
                # it does not read: closed, before the keeper grows
                logger.warning("client_not_reading queued=%d all=%d", client.queued, keeper.agent_queued)
                count(-len(data))
                keeper.close_client(client)
                return
            while keeper.agent_queued > MAX_AGENT_QUEUE:
                # all together are too much: the one that holds the most goes,
                # not the one that happens to receive now
                agents = [c for c in keeper.clients if c.kind == "agent" and not c.closed]
                biggest = max(agents, key=lambda c: c.queued, default=client)
                logger.warning("client_not_reading queued=%d all=%d", biggest.queued, keeper.agent_queued)
                if biggest is client:
                    count(-len(data))
                    keeper.close_client(client)
                    return
                keeper.close_client(biggest)
            out.put_nowait(data)

        def close() -> None:
            # nothing of a closed connection stays queued; its close frame gets a
            # short grace, then a peer that does not read loses its socket
            while not out.empty():
                left = out.get_nowait()
                if left is not None:
                    count(-len(left))
            out.put_nowait(None)
            asyncio.get_running_loop().call_later(CLOSE_GRACE_S * 2, abort)

        def abort() -> None:
            if not client.transport_gone:
                client.transport_gone = True
                writer.transport.abort()

        client = Client(self.keeper, send, close)
        self.agent_of[writer] = client
        try:
            await self.keeper.open_client(client, page)
        except (CdpError, asyncio.TimeoutError) as exc:
            await self._http(writer, 503, "text/plain", str(exc).encode())
            return
        if not self.keeper.door_open:  # cut while this one was opening
            self.keeper.close_client(client)
            return
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {ws_accept(key)}\r\n\r\n").encode())

        async def pump() -> None:
            while True:
                msg = await out.get()
                if msg is None:
                    with contextlib.suppress(Exception):
                        writer.write(ws_frame(struct.pack(">H", 1001), 8))
                        await writer.drain()
                    return
                try:
                    writer.write(msg)
                    await writer.drain()
                finally:  # written, or the socket is gone: no longer waiting either way
                    count(-len(msg))

        sender = asyncio.get_running_loop().create_task(pump())
        try:
            while not client.closed:
                data = await ws_read(reader, writer)
                if data is None:
                    break
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                self.keeper.from_client(client, msg)
                if not client.room.is_set():
                    await client.room.wait()  # it waits for the browser; the flood stays in its socket
        finally:
            self.keeper.close_client(client)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(sender, 2.0)
            sender.cancel()


# ── the person's hand (ADR-122 §5) ──────────────────────────────────────

#: The keys a person may press, and their X names.
KEYS: dict[str, str] = {
    "Enter": "Return", "Tab": "Tab", "Backspace": "BackSpace", "Delete": "Delete", "Escape": "Escape",
    "ArrowLeft": "Left", "ArrowUp": "Up", "ArrowRight": "Right", "ArrowDown": "Down", "Home": "Home",
    "End": "End", "PageUp": "Prior", "PageDown": "Next", "a": "a", "c": "c", "v": "v", "x": "x", "z": "z",
}
#: Every key with its modifiers
#: (sorted), exactly these and nothing else: no shortcut of the browser that
#: opens the inspector (ctrl+shift+c), the task manager (shift+Escape),
#: clearing data (ctrl+shift+Delete), tabs or windows. MC holds the
#: same table (a test compares them).
KEY_COMBOS: frozenset[tuple[str, tuple[str, ...]]] = frozenset(
    {(k, ()) for k in ("Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp",
                       "ArrowDown", "Home", "End", "PageUp", "PageDown")}
    | {(k, ("ctrl",)) for k in ("a", "c", "v", "x", "z")} | {("z", ("ctrl", "shift"))}
    | {(k, ("shift",)) for k in ("Tab", "Enter", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End",
                                 "PageUp", "PageDown")}
    | {(k, ("ctrl",)) for k in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "Backspace",
                                "Delete", "Enter", "Tab")}
    | {(k, ("ctrl", "shift")) for k in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "Tab")})
_MODS = {"ctrl": "Control_L", "shift": "Shift_L"}
_BUTTONS = {"left": 1, "middle": 2, "right": 3}


def _finite(value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CdpError("bad_input")
    try:
        number = float(value)
    except OverflowError:  # an integer too big for a float
        raise CdpError("bad_input") from None
    if not low <= number <= high:  # NaN is never inside
        raise CdpError("bad_input")
    return number


def checked_input(event: Any) -> dict:
    """One input event of interface A, rebuilt from its known fields;
    ``bad_input`` for anything else. Never says what was in it."""
    if not isinstance(event, dict):
        raise CdpError("bad_input")
    kind = event.get("type")
    if kind == "mouse":
        what = event.get("kind")
        if not isinstance(what, str) or what not in ("move", "down", "up", "wheel"):
            raise CdpError("bad_input")
        out = {"type": "mouse", "kind": what, "x": _finite(event.get("x"), 0.0, 1.0),
               "y": _finite(event.get("y"), 0.0, 1.0)}
        if what in ("down", "up"):
            button, clicks = event.get("button", "left"), event.get("clicks", 1)
            if not isinstance(button, str) or button not in _BUTTONS or isinstance(clicks, bool) \
                    or not isinstance(clicks, int) or clicks not in (1, 2, 3):
                raise CdpError("bad_input")
            out.update(button=button, clicks=clicks)
        if what == "wheel":
            out.update(dx=_finite(event.get("dx", 0), -MAX_WHEEL, MAX_WHEEL),
                       dy=_finite(event.get("dy", 0), -MAX_WHEEL, MAX_WHEEL))
        return out
    if kind == "text":
        text = event.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= MAX_TEXT:
            raise CdpError("bad_input")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate
            raise CdpError("bad_input") from None
        return {"type": "text", "text": text}
    if kind == "key":
        key, mods = event.get("key"), event.get("mods", [])
        if not isinstance(key, str) or not isinstance(mods, list) or not all(isinstance(m, str) for m in mods):
            raise CdpError("bad_input")
        combo = (key, tuple(sorted(mods)))
        if combo not in KEY_COMBOS:
            raise CdpError("bad_input")  # a letter alone is text; a shortcut outside the table is not a key
        return {"type": "key", "key": key, "mods": list(combo[1])}
    raise CdpError("bad_input")


class Hand:
    """A person's control of the browser, given by MC over the control socket
    only (the agent has no way to that socket). ``take``: the screen runs,
    the agent door is cut and the cut confirmed, only then the person has
    control. Input passes only while that holds, checked here at each event,
    not only by MC. ``done``: input shut, every key and button let go, menus
    closed, then the door opens. The agent never stays locked out: a keeper
    that starts has the door open, and a control MC stops renewing
    (:data:`HOLD_S`) ends by itself.

    The picture is the whole display, so input goes to the display (X's test
    input, :class:`XInput`): a share of the picture is a display pixel, and a
    click reaches tabs, the address bar, a dialog's buttons and menus like
    the page. Text goes the same way, as key events where the person sees the
    focus (a page field, the address bar, a dialog's field). Nothing typed
    ever goes into the log."""

    def __init__(self, keeper: Keeper, screen: Any, door: "Door", *, hold_s: float = HOLD_S,
                 x: Any = None) -> None:
        self.keeper, self.screen, self.door, self.hold_s = keeper, screen, door, hold_s
        self.x = x if x is not None else XInput(screen)
        self._lock = asyncio.Lock()
        self._timer: asyncio.TimerHandle | None = None
        #: Takes so far; each input line carries the number of its take, so a
        #: line of an earlier one (still on its way) never types into the next.
        #: It starts anywhere: a keeper that started again does not repeat one.
        self.takes = secrets.randbelow(1 << 40)
        self._ready: set[str] = set()  # the tabs made ready for an address in this take
        self._there_at_take: set[str] = set()  # the tabs when control was taken

    # -- take, hold, done -------------------------------------------------

    async def take(self) -> None:
        async with self._lock:
            k = self.keeper
            if k.door_taken:
                raise CdpError(DOOR_TAKEN)
            if k.person:
                self._hold()
                return
            if self.screen is not None:
                try:
                    await self.screen.ensure()
                except CdpError:
                    raise CdpError(NO_BROWSER) from None
            try:
                await self.door.cut()
            except CdpError:
                await self._open()  # nobody got anything: the agent's again
                raise CdpError(CUT_UNCONFIRMED) from None
            if k.door_state() != "closed":
                await self._open()
                raise CdpError(CUT_UNCONFIRMED)
            await self._let_go(close_menus=False, forget=True)  # nothing pressed, nothing copied from before
            self.takes += 1
            self._ready, self._there_at_take = set(), set(k.targets)
            k.person = True
            self._hold()
            logger.info("control_taken")
            k._changed()

    def hold(self) -> None:
        if not self.keeper.person:
            raise CdpError(NOT_IN_CONTROL)
        self._hold()

    def _hold(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(
            self.hold_s, lambda: asyncio.get_running_loop().create_task(self._expired()))

    async def _expired(self) -> None:
        logger.warning("control_expired")
        await self.done()

    async def release(self) -> None:
        """The person's line dropped: nothing stays pressed while they are
        away; control stays theirs."""
        if not self.keeper.person:
            raise CdpError(NOT_IN_CONTROL)
        async with self._lock:
            await self._let_go(close_menus=False)

    async def done(self) -> None:
        """Input shut first, everything let go and menus closed, then the door
        open; also when nobody had control."""
        had, self.keeper.person = self.keeper.person, False  # from here no event passes
        async with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            await self._let_go(close_menus=True, forget=True)
            # Before the door opens: the agent's next call may come at once.
            # Only a page that is there: one the browser took with it is gone,
            # and a browser that started anew is blank until somebody opens one.
            if had and self.keeper.shows_a_page():
                # The model now holds a page of this browser: if it ends, it hears so.
                self.keeper.untold, self.keeper.page_known = untold(HANDED_BACK), True
            elif had and (self.keeper.untold or {}).get("kind") == HANDED_BACK:
                self.keeper.untold = None  # the page it spoke of was closed before the model read it
            await self._open()
            logger.info("control_given_back")

    async def _open(self) -> None:
        try:
            await self.door.open()
        except OSError:
            self.keeper.open_door()  # bound already: it cannot fail; never left cut
        self.keeper._changed()

    async def end(self) -> None:
        """The keeper ends: let go of everything, then end the X child."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._let_go(close_menus=False, forget=True), INPUT_WAIT_S)
        await self.x.end()

    async def _let_go(self, *, close_menus: bool, forget: bool = False) -> None:
        """Every key and button up; with ``forget`` the clipboard and the
        selections lose their owner (what one side copied is not pasted by
        the other); then, unless a page's dialog is open (Escape would answer
        it), Escape until no menu or popup is left."""
        if self.keeper.display is None:
            return
        with contextlib.suppress(CdpError, OSError, asyncio.TimeoutError):
            await self.x.ask({"op": "release"})
            if forget:
                await self.x.ask({"op": "forget"})
            if not close_menus or any(self.keeper.dialogs.values()):
                return
            for _ in range(MAX_ESCAPES):
                if not (await self.x.ask({"op": "popups"})).get("n"):
                    return
                await self._press(["Escape"])

    # -- input --------------------------------------------------------------

    async def input(self, event: Any, take: Any = None) -> None:
        ev = checked_input(event)
        async with self._lock:
            k = self.keeper
            if not k.person or k.door_state() != "closed" or isinstance(take, bool) or take != self.takes:
                raise CdpError(NOT_IN_CONTROL)
            if k.display is None:
                raise CdpError("no_page")
            try:
                await self._ready_for_an_address()
                await self._dispatch(ev)
            except asyncio.TimeoutError:
                raise CdpError("browser_not_answering") from None

    async def _ready_for_an_address(self) -> None:
        """The person's first input on a blank tab: the cursor in an empty
        address bar, as in a new tab of a browser of one's own. So an address
        arrives typed at once, and also after a click into the bar (a bar that
        has the focus already only moves its cursor at a click, and what was
        typed went behind "about:blank"). Once per tab and take. The keeper
        knows the tab in front only as the one last opened or changed, so only
        while no tab shows a page, or for a new tab page opened during this
        take (it comes in front when it opens; a blank tab beside a page may
        be one a middle click opened behind it)."""
        k = self.keeper
        tab = k.front
        info = k.targets.get(tab) if tab else None
        if info is None or k.shows_a_page_in(info) or tab in self._ready:
            return
        if k.shows_a_page() and (tab in self._there_at_take or not str(info.get("url", "")).startswith(NEW_TAB)):
            return
        await self._press(["Control_L", "l"])
        await asyncio.sleep(READY_SETTLE_S)
        await self._press(["BackSpace"])
        self._ready.add(tab)

    def _point(self, x: float, y: float) -> tuple[int, int]:
        """A share of the picture as a display pixel: the picture is the display."""
        w, h = self.keeper.width, self.keeper.height
        return min(int(x * w), w - 1), min(int(y * h), h - 1)

    async def _dispatch(self, ev: dict) -> None:
        if ev["type"] == "text":
            await self._text(ev["text"])
            return
        if ev["type"] == "key":
            await self._press([_MODS[m] for m in ev["mods"]] + [KEYS[ev["key"]]])
            return
        px, py = self._point(ev["x"], ev["y"])
        what = ev["kind"]
        await self.x.ask({"op": "move", "x": px, "y": py})
        if what in ("down", "up"):
            await self.x.ask({"op": "button", "button": _BUTTONS[ev["button"]], "down": what == "down"})
        elif what == "wheel":
            for delta, less, more in ((ev["dy"], 4, 5), (ev["dx"], 6, 7)):
                if delta:
                    n = min(MAX_NOTCHES, max(1, round(abs(delta) / WHEEL_STEP)))
                    await self.x.ask({"op": "wheel", "button": more if delta > 0 else less, "n": n})
        if what in ("move", "down"):
            self.keeper.tell({"type": "pointer", "x": round(ev["x"], 4), "y": round(ev["y"], 4),
                              "click": what == "down"})

    async def _press(self, syms: list[str]) -> None:
        for sym in syms:
            await self.x.ask({"op": "key", "sym": sym, "down": True})
        for sym in reversed(syms):
            await self.x.ask({"op": "key", "sym": sym, "down": False})

    async def _text(self, text: str) -> None:
        """Through the display, like the keys: text goes where the person
        sees the focus, a page field, the address bar or a dialog. Not into
        the page over CDP: the page said it had the focus while the address
        bar had it (after the agent's own focus calls), and an address went
        into the page's field (measured). In pieces, so that a give-back
        stops the rest."""
        for at in range(0, len(text), TEXT_PIECE):
            if not self.keeper.person:
                return  # given back meanwhile: the rest is not typed
            await self.x.ask({"op": "text", "text": text[at:at + TEXT_PIECE]})


# ── X input: a child of the keeper on the screen's own display ──────────


class XInput:
    """The keeper's end of its X input child (``place-screen-keeper
    --xinput``, user ``screen``): one JSON line each way per act, in order.
    A child, not the keeper itself, because Xlib ends the process whose
    display goes away; the keeper starts it again for the next act. It
    reaches only the screen's display (its cookie is ``screen``'s alone)."""

    def __init__(self, screen: Any, command: list[str] | None = None) -> None:
        self.screen = screen
        self.command = command or [sys.executable, "-I", os.path.abspath(__file__), "--xinput"]
        self.proc: asyncio.subprocess.Process | None = None
        self.display: int | None = None
        self._lock = asyncio.Lock()

    async def ask(self, req: dict) -> dict:
        async with self._lock:
            proc = await self._proc()
            try:
                proc.stdin.write(json.dumps(req).encode() + b"\n")
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), INPUT_WAIT_S)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                line = b""
            if not line:
                await self._end()
                raise CdpError("no_display")
            got = json.loads(line)
            if got.get("error"):
                raise CdpError("no_display")
            return got

    async def _proc(self) -> asyncio.subprocess.Process:
        display = getattr(self.screen, "display", None)
        if self.proc is not None and self.proc.returncode is None and self.display == display:
            return self.proc
        await self._end()
        env = {"PATH": "/usr/bin:/bin", "DISPLAY": f":{display}",
               "XAUTHORITY": getattr(self.screen, "xauth", ""), "LANG": "C.UTF-8"}
        self.proc = await asyncio.create_subprocess_exec(
            *self.command, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        self.display = display
        return self.proc

    async def end(self) -> None:
        async with self._lock:
            await self._end()

    async def _end(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 2)


def keysym_of(ch: str) -> int | None:
    """X's keysym of one character; None for a control character."""
    cp = ord(ch)
    if ch == "\n":
        return 0xFF0D  # Return
    if ch == "\t":
        return 0xFF09
    if cp < 0x20 or 0x7F <= cp < 0xA0:
        return None
    return cp if cp <= 0xFF else 0x1000000 + cp


def xinput_main() -> int:  # pragma: no cover — needs a display; proven in a place (ADR-122 §5)
    """The child: XTEST on ``$DISPLAY`` with ``$XAUTHORITY``. Acts, one JSON
    line each: ``move`` x y, ``button`` button down, ``key`` sym down,
    ``wheel`` button n, ``text`` (a piece of text), ``popups`` (open menus
    and popup windows), ``forget`` (clipboard and selections without an
    owner), ``release`` (every key and button it pressed up). A
    character the keyboard has goes in with its own key (and shift); the
    others get free key codes mapped to them, a batch at a time, with a short
    wait before and after so that Chromium reads the new mapping (measured:
    re-mapping one code without the wait typed the next character's mapping).
    Never says what it typed."""
    import ctypes

    c_int, c_uint, c_ulong, c_void_p = ctypes.c_int, ctypes.c_uint, ctypes.c_ulong, ctypes.c_void_p

    class Attributes(ctypes.Structure):
        _fields_ = [("x", c_int), ("y", c_int), ("width", c_int), ("height", c_int), ("border_width", c_int),
                    ("depth", c_int), ("visual", c_void_p), ("root", c_ulong), ("c_class", c_int),
                    ("bit_gravity", c_int), ("win_gravity", c_int), ("backing_store", c_int),
                    ("backing_planes", c_ulong), ("backing_pixel", c_ulong), ("save_under", c_int),
                    ("colormap", c_ulong), ("map_installed", c_int), ("map_state", c_int),
                    ("all_event_masks", ctypes.c_long), ("your_event_mask", ctypes.c_long),
                    ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", c_int), ("screen", c_void_p)]

    xl, xt = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
    xl.XOpenDisplay.restype, xl.XOpenDisplay.argtypes = c_void_p, [ctypes.c_char_p]
    xl.XSync.argtypes = [c_void_p, c_int]
    xl.XDefaultRootWindow.restype, xl.XDefaultRootWindow.argtypes = c_ulong, [c_void_p]
    xl.XStringToKeysym.restype, xl.XStringToKeysym.argtypes = c_ulong, [ctypes.c_char_p]
    xl.XKeysymToKeycode.restype, xl.XKeysymToKeycode.argtypes = ctypes.c_ubyte, [c_void_p, c_ulong]
    xl.XDisplayKeycodes.argtypes = [c_void_p, ctypes.POINTER(c_int), ctypes.POINTER(c_int)]
    xl.XGetKeyboardMapping.restype = ctypes.POINTER(c_ulong)
    xl.XGetKeyboardMapping.argtypes = [c_void_p, ctypes.c_ubyte, c_int, ctypes.POINTER(c_int)]
    xl.XChangeKeyboardMapping.argtypes = [c_void_p, c_int, c_int, ctypes.POINTER(c_ulong), c_int]
    xl.XFree.argtypes = [c_void_p]
    xl.XQueryTree.argtypes = [c_void_p, c_ulong, ctypes.POINTER(c_ulong), ctypes.POINTER(c_ulong),
                              ctypes.POINTER(ctypes.POINTER(c_ulong)), ctypes.POINTER(c_uint)]
    xl.XGetWindowAttributes.argtypes = [c_void_p, c_ulong, ctypes.POINTER(Attributes)]
    xl.XInternAtom.restype, xl.XInternAtom.argtypes = c_ulong, [c_void_p, ctypes.c_char_p, c_int]
    xl.XSetSelectionOwner.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong]
    xt.XTestFakeMotionEvent.argtypes = [c_void_p, c_int, c_int, c_int, c_ulong]
    xt.XTestFakeButtonEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
    xt.XTestFakeKeyEvent.argtypes = [c_void_p, c_uint, c_int, c_ulong]
    handler = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)(lambda _d, _e: 0)  # a window gone meanwhile: no exit
    xl.XSetErrorHandler(handler)
    d = xl.XOpenDisplay(os.environ.get("DISPLAY", "").encode())
    if not d:
        sys.stdout.write(json.dumps({"error": "no_display"}) + "\n")
        return 1
    keys: set[int] = set()
    buttons: set[int] = set()

    def sync() -> None:
        xl.XSync(d, 0)

    def key(code: int, down: bool) -> None:
        xt.XTestFakeKeyEvent(d, code, 1 if down else 0, 0)
        (keys.add if down else keys.discard)(code)
        sync()

    def button(b: int, down: bool) -> None:
        xt.XTestFakeButtonEvent(d, b, 1 if down else 0, 0)
        (buttons.add if down else buttons.discard)(b)
        sync()

    def code_of(sym: int) -> tuple[int, bool] | None:
        code = xl.XKeysymToKeycode(d, sym)
        if not code:
            return None
        per = c_int()
        row = xl.XGetKeyboardMapping(d, code, 1, ctypes.byref(per))
        try:
            for level in range(min(per.value, 2)):
                if row[level] == sym:
                    return code, level == 1
        finally:
            xl.XFree(row)
        return None

    lo, hi = c_int(), c_int()
    xl.XDisplayKeycodes(d, ctypes.byref(lo), ctypes.byref(hi))
    per = c_int()
    table = xl.XGetKeyboardMapping(d, lo.value, hi.value - lo.value + 1, ctypes.byref(per))
    spares = [c for c in range(hi.value, lo.value - 1, -1)
              if all(table[(c - lo.value) * per.value + i] == 0 for i in range(per.value))][:SPARE_CODES]
    xl.XFree(table)
    shift = xl.XKeysymToKeycode(d, xl.XStringToKeysym(b"Shift_L"))
    remap_wait = 0.05

    def remap(code: int, sym: int) -> None:
        pair = (c_ulong * 2)(sym, sym)
        xl.XChangeKeyboardMapping(d, code, 2, pair, 1)

    def press(code: int, shifted: bool) -> None:
        if shifted:
            key(shift, True)
        key(code, True)
        key(code, False)
        if shifted:
            key(shift, False)

    def text(s: str) -> None:
        """Layout characters with their own keys; the others in batches: up
        to one per free key code mapped at once, one wait, typed, one wait,
        unmapped."""
        syms = [keysym_of(ch) for ch in s]
        own = {sym: code_of(sym) for sym in set(syms) if sym is not None}
        at = 0
        while at < len(syms):
            mapped: dict[int, int] = {}
            end = at
            while end < len(syms):
                sym = syms[end]
                if sym is not None and own[sym] is None and sym not in mapped:
                    if len(mapped) == len(spares):
                        break
                    mapped[sym] = spares[len(mapped)]
                end += 1
            for sym, code in mapped.items():
                remap(code, sym)
            if mapped:
                sync()
                time.sleep(remap_wait)
            for sym in syms[at:end]:
                if sym is None:
                    continue
                hit = own[sym]
                press(*(hit if hit is not None else (mapped[sym], False)))
            if mapped:
                time.sleep(remap_wait)
                for code in mapped.values():
                    remap(code, 0)
                sync()
            at = end

    def popups() -> int:
        root, parent = c_ulong(), c_ulong()
        children, n = ctypes.POINTER(c_ulong)(), c_uint()
        if not xl.XQueryTree(d, xl.XDefaultRootWindow(d), ctypes.byref(root), ctypes.byref(parent),
                             ctypes.byref(children), ctypes.byref(n)):
            return 0
        count = 0
        try:
            for i in range(n.value):
                a = Attributes()
                if xl.XGetWindowAttributes(d, children[i], ctypes.byref(a)) and a.map_state == 2 \
                        and a.override_redirect and a.width > 1 and a.height > 1:
                    count += 1
        finally:
            if children:
                xl.XFree(children)
        return count

    for line in sys.stdin:
        try:
            req = json.loads(line)
            op = req["op"]
            out: dict = {"ok": True}
            if op == "move":
                xt.XTestFakeMotionEvent(d, -1, int(req["x"]), int(req["y"]), 0)
                sync()
            elif op == "button":
                button(int(req["button"]), bool(req["down"]))
            elif op == "key":
                code = xl.XKeysymToKeycode(d, xl.XStringToKeysym(str(req["sym"]).encode()))
                if code:
                    key(code, bool(req["down"]))
            elif op == "wheel":
                for _ in range(min(int(req["n"]), MAX_NOTCHES)):
                    button(int(req["button"]), True)
                    button(int(req["button"]), False)
            elif op == "text":
                text(str(req["text"])[:TEXT_PIECE])
            elif op == "popups":
                out = {"n": popups()}
            elif op == "forget":
                for name in (b"PRIMARY", b"SECONDARY", b"CLIPBOARD"):
                    xl.XSetSelectionOwner(d, xl.XInternAtom(d, name, 0), 0, 0)  # no owner, CurrentTime
                sync()
            elif op == "release":
                for b in sorted(buttons):
                    button(b, False)
                for code in sorted(keys):
                    key(code, False)
                for code in spares:
                    remap(code, 0)
                sync()
            else:
                out = {"error": "bad_op"}
        except (ValueError, KeyError, TypeError):
            out = {"error": "bad_request"}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()
    return 0


# ── the control socket (user ``screen`` only) ───────────────────────────


class Control:
    def __init__(self, keeper: Keeper, screen: "Screen", door: Door, path: str) -> None:
        self.keeper, self.screen, self.door, self.path = keeper, screen, door, path
        self.server: asyncio.AbstractServer | None = None
        self.hand = Hand(keeper, screen, door)

    async def open(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        old = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(self._serve, self.path, limit=MAX_CONTROL_LINE)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        watcher = None
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, ConnectionError):
                    return
                if not line:
                    return
                try:
                    req = json.loads(line)
                    op = req.get("op") if isinstance(req, dict) else None
                except ValueError:
                    op = None
                if op in ("start", "door", "take") and self.keeper.door_taken:
                    # somebody else holds the agent's door: no take-over, nothing to give back
                    reply = {"type": "error", "reason": DOOR_TAKEN}
                elif op == "input":
                    reply = await self._hand(self.hand.input, req.get("event"), req.get("take"),
                                             answer={"type": "input", "ok": True})
                elif op == "take":
                    reply = await self._hand(self.hand.take)
                    if reply.get("type") == "state":
                        reply = {**reply, "take": self.hand.takes}
                elif op == "hold":
                    reply = await self._hand(self.hand.hold)
                elif op == "done":
                    reply = await self._hand(self.hand.done)
                elif op == "release":
                    reply = await self._hand(self.hand.release)
                elif op == "start":  # never a watcher
                    with contextlib.suppress(CdpError):
                        await self.screen.ensure()
                    reply = self.keeper.state()
                elif op == "stop":
                    if self.keeper.person:
                        await self.hand.done()
                    await self.screen.stop()
                    reply = self.keeper.state()
                elif op == "watch":
                    if watcher is None:
                        def watcher(msg: dict, w=writer) -> None:
                            if w.transport.get_write_buffer_size() < MAX_WATCH_BUFFER:
                                w.write(json.dumps(msg).encode() + b"\n")
                        self.keeper.watchers.add(watcher)
                    reply = self.keeper.state()
                elif op == "state":
                    reply = self.keeper.state()
                elif op == "door":
                    if req.get("open") is True and self.keeper.person:
                        await self.hand.done()
                        reply = {"type": "door", "door": self.keeper.door_state()}
                    elif req.get("open") is True:
                        try:
                            await self.door.open()
                            reply = {"type": "door", "door": "open"}
                        except OSError:
                            reply = {"type": "error", "reason": DOOR_TAKEN}
                    elif req.get("open") is False:
                        try:
                            n = await self.door.cut()
                            reply = {"type": "door", "door": "closed", "cut": n}
                        except CdpError as exc:
                            reply = {"type": "error", "reason": str(exc)}
                    else:
                        reply = {"type": "error", "reason": "bad_request"}
                else:
                    reply = {"type": "error", "reason": "bad_request"}
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
        finally:
            if watcher is not None:
                self.keeper.watchers.discard(watcher)
            with contextlib.suppress(Exception):
                writer.close()

    _HAND_REASONS = frozenset({DOOR_TAKEN, NO_BROWSER, CUT_UNCONFIRMED, NOT_IN_CONTROL, "bad_input", "no_page",
                               "browser_not_answering"})

    async def _hand(self, act: Callable, *args: Any, answer: dict | None = None) -> dict:
        """One act of the person's hand: the state after it, or why not. The
        reason is a code of its own, never what the person sent."""
        try:
            got = act(*args)
            if asyncio.iscoroutine(got):
                await got
        except CdpError as exc:
            reason = str(exc)
            return {"type": "error", "reason": reason if reason in self._HAND_REASONS else "failed"}
        except (asyncio.TimeoutError, OSError):
            return {"type": "error", "reason": "failed"}
        return answer if answer is not None else self.keeper.state()


# ── main ────────────────────────────────────────────────────────────────


def _already_running(path: str) -> bool:
    import socket

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


async def serve(run_dir: str = RUN_DIR) -> int:
    keeper = Keeper()
    screen = Screen(keeper, run_dir=run_dir)
    door = Door(keeper, screen.ensure)
    control = Control(keeper, screen, door, os.path.join(run_dir, CONTROL))
    await door.start()  # a door somebody else holds is said, and taken when free
    await control.open()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    logger.info("keeper_ready")
    await stop.wait()
    await control.hand.end()
    for proc in (screen.browser, screen.xvfb):
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
    screen._drop_fb()
    return 0


def main() -> int:
    if sys.argv[1:] == ["--xinput"]:
        return xinput_main()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    me = pwd.getpwuid(os.getuid()).pw_name
    # `docker exec -u screen` keeps the image's HOME, the agent's: never use it.
    os.environ["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    if me != USER:
        print(f"place-screen-keeper: runs only as user {USER!r}, not {me!r}", file=sys.stderr)
        return 2
    run_dir = RUN_DIR
    st = os.stat(run_dir)
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        print(f"place-screen-keeper: {run_dir} must belong to {USER} alone", file=sys.stderr)
        return 3
    if _already_running(os.path.join(run_dir, CONTROL)):
        return 0  # MC may start it again at every start; one is enough
    log = os.open(os.path.join(run_dir, "keeper.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(log, 2)
    return asyncio.run(serve(run_dir))


if __name__ == "__main__":
    sys.exit(main())
