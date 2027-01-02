"""Runs ONE script on ONE device over SSH, can stop it, and says truthfully how it ended.

It knows no chats, windows, visits or routes (docs/specs/chat-devices.md). The
device side is a small *starter* (``app/device_starters/``): it says its process
number first, gets the script second, puts it into a group of the operating
system and only says ``end`` once that group is empty. The lines between the two:

1. to the device:   ``N <limit>`` (``N`` = 16 random hex characters, new per run)
2. from the device: ``N pid <pid> <start time>``
3. to the device:   ``<worker Base64 UTF-16LE> <script Base64 UTF-8> <length>.``
   (characters before the last space; without the right end nothing runs: ``no_script``)
4. from the device: the output of the script
5. from the device: ``N end <code> <word> <left>``, on a line of its own; the
   line break before it is not output. The input stays open until then, because
   closing it means "stop".

What must stay true here:

* The key comes from the vault entry of the target and from nowhere else: no
  general key, file, agent, password or ssh configuration. No key = :class:`NoKey`.
* The device must present exactly the pinned host key. This module never learns
  one and never writes to ``hosts``.
* No way leads to a running script without a group around it: any error of the
  starter before that ends it with ``no_job``, any later one ends it at once, and
  the system empties the group with it.
* Nothing is sent before ``started`` has said yes, and a run is never started twice.
* Nothing of script, output, ``N`` or key reaches a log or an exception text.

Trying it on a system other than Windows = one :func:`register` call.
"""
from __future__ import annotations

import asyncio
import base64
import errno
import functools
import ipaddress
import logging
import re
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import asyncssh

from app.services import runtime_manager
from app.services.heads.redact import mask_text
from app.services.ssh_host_keys import HostKeyPin, parse_key

logger = logging.getLogger("mc.device_exec")

CONNECT_S = 10
KEEPALIVE_S, KEEPALIVE_MISSES = 15, 3
#: The starter says its number after about a second; then it waits 30 s for a script.
PID_S = 30
#: Once the starter should be done by itself (limit over, or told to stop), it
#: gets this long to say so. Without an end line the run is "connection_lost".
GRACE_S = 30
END_S = 30

MAX_COMMAND = 8000  # Windows allows 8191
MAX_SCRIPT = 5600
MAX_LIMIT_S = 600

KB = 1024
HOLD_HEAD, HOLD_TAIL = 16 * KB, 48 * KB
SHOW_HEAD, SHOW_TAIL = 4 * KB, 12 * KB
#: Longer than any end line, so one that is split over two chunks is still found.
_EDGE = 128


@dataclass(frozen=True)
class Target:
    system: str  # a registered shell
    address: str
    account: str
    host_key: str  # the whole pinned line; empty = not allowed
    credential_id: uuid.UUID
    port: int = 22


class NoKey(Exception):
    """No readable private key in the vault, or no pinned host key."""


class Unreachable(Exception):
    def __init__(self, why: str):
        super().__init__(why)
        self.why = why  # "off" | "closed" | "refused" | "changed"


@dataclass(frozen=True)
class Ended:
    word: str  # done | stopped | time_limit | not_ended | no_job | not_sent | connection_lost
    exit_code: int | None = None  # only with "done"
    output: str = ""
    cut: bool = False
    masked: int = 0


# ── shells ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Shell:
    start: str  # command line of the starter
    work: str  # source of the worker; travels in line 3
    end: Callable[[int, int], str]  # command line that ends the starter (pid, start time)


_shells: dict[str, Shell] = {}


def register(system: str, shell: Shell) -> None:
    for command in (shell.start, shell.end(2**31 - 1, 2**63 - 1)):
        if len(command) >= MAX_COMMAND:
            raise ValueError(f"command line of '{system}' has {len(command)} characters")
    _shells[system] = shell


def _shell(system: str) -> Shell:
    if system not in _shells:
        raise ValueError("no such system")
    return _shells[system]


def _utf16(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-le")).decode()


def _windows() -> Shell:
    folder = Path(__file__).resolve().parents[1] / "device_starters"
    start, work, end = ((folder / f"windows_{n}.ps1").read_text(encoding="utf-8") for n in ("start", "work", "end"))

    def powershell(text: str) -> str:
        return ("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe "
                f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {_utf16(text)}")

    return Shell(powershell(start), work, lambda pid, started: powershell(f"$N={pid:d};$T={started:d};\n{end}"))


register("windows", _windows())


# ── the log of asyncssh ──────────────────────────────────────────────────────

#: asyncssh logs address, account and command line of every connection on INFO.
#: For ours only warnings pass. Its callbacks and tasks inherit this variable
#: from the call that opened the connection; all other connections log as before.
_ours: ContextVar[bool] = ContextVar("device_exec_connection", default=False)


def _only_warnings_of_ours(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.WARNING or not _ours.get()


logging.getLogger("asyncssh").addFilter(_only_warnings_of_ours)


def _quietly(call):
    @functools.wraps(call)
    async def quiet(*args, **kwargs):
        token = _ours.set(True)
        try:
            return await call(*args, **kwargs)
        finally:
            _ours.reset(token)

    return quiet


# ── the connection ───────────────────────────────────────────────────────────


async def _connect(target: Target) -> asyncssh.SSHClientConnection:
    expected = parse_key(target.host_key)
    if expected is None:
        raise NoKey("no host key")
    pem = await runtime_manager._load_vault_ssh_private_key(target.credential_id)
    try:
        key = asyncssh.import_private_key(pem) if pem else None
    except ValueError:  # KeyImportError and KeyEncryptionError are ValueErrors
        key = None
    if key is None:
        raise NoKey("no private key")
    if not target.address:
        raise Unreachable("off")  # asyncssh would take "" for this machine

    pinned = HostKeyPin(label="device", host_id=None, expected=expected).connect_kwargs()
    answered = False

    def client() -> asyncssh.SSHClient:  # made the moment the TCP connection stands
        nonlocal answered
        answered = True
        return pinned["client_factory"]()

    try:
        return await asyncssh.connect(
            target.address,
            port=target.port,
            username=target.account,
            client_keys=[key],
            # Each of these has a default that looks elsewhere for a way in.
            config=None,
            agent_path=None,
            preferred_auth=["publickey"],
            password_auth=False,
            kbdint_auth=False,
            host_based_auth=False,
            gss_kex=False,
            gss_auth=False,
            agent_forwarding=False,
            connect_timeout=CONNECT_S,
            keepalive_interval=KEEPALIVE_S,
            keepalive_count_max=KEEPALIVE_MISSES,
            **{**pinned, "client_factory": client},
        )
    except (OSError, asyncssh.Error) as exc:  # TimeoutError is an OSError
        why = _why(exc, answered)
    except (ValueError, OverflowError):  # an address, port or account nobody can use
        why = "off"
    raise Unreachable(why)  # outside of the except block: the cause names the address


def _why(exc: Exception, answered: bool) -> str:
    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return "changed"
    if isinstance(exc, asyncssh.KeyExchangeFailed) and "host key" in str(exc):
        return "changed"  # it has no key of the pinned kind any more
    if isinstance(exc, asyncssh.PermissionDenied):
        return "refused"
    # Several addresses behind one name: asyncio packs the errors into one text.
    shut = isinstance(exc, ConnectionRefusedError) or f"[Errno {errno.ECONNREFUSED}]" in str(exc)
    return "closed" if answered or shut or isinstance(exc, asyncssh.Error) else "off"


async def _command(conn: asyncssh.SSHClientConnection, command: str, **kwargs) -> asyncssh.SSHClientProcess:
    """No terminal; the error channel is read and thrown away, so it cannot block."""
    return await conn.create_process(command, encoding=None, stderr=asyncssh.DEVNULL, request_pty=False, **kwargs)


async def _close(conn: asyncssh.SSHClientConnection) -> None:
    conn.close()  # drops the connection at once, does not wait for the other side
    await conn.wait_closed()


def _address_class(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "name"
    if ip.is_loopback:
        return "loopback"
    return "private" if not ip.is_global else "public"


# ── the three calls ──────────────────────────────────────────────────────────


@_quietly
async def check(target: Target) -> None:
    """Gets in and out again; raises :class:`NoKey` or :class:`Unreachable`."""
    _shell(target.system)
    await _close(await _connect(target))


@_quietly
async def run(
    target: Target,
    script: str,
    limit_s: int,
    *,
    started: Callable[[int, int], Awaitable[bool]],
    stop: asyncio.Event,
) -> Ended:
    """Runs ``script`` and returns how it ended.

    ``started(pid, pid_started)`` stores both and answers whether the script may
    go. ``stop`` may be set at any time. Cancelling this call closes the
    connection, and the device then ends the script by itself.
    """
    shell = _shell(target.system)
    code = script.encode("utf-8")
    if not 1 <= len(code) <= MAX_SCRIPT:
        raise ValueError(f"script must be 1 to {MAX_SCRIPT} bytes")
    if type(limit_s) is not int or not 1 <= limit_s <= MAX_LIMIT_S:
        raise ValueError(f"limit_s must be 1 to {MAX_LIMIT_S}")
    if stop.is_set():
        return Ended("not_sent")
    began = time.monotonic()
    conn = await _connect(target)
    try:
        ended = await _run(conn, shell, code, limit_s, started, stop)
    finally:
        await _close(conn)
    logger.info("run on a device (%s address): %s after %.1f s",
                _address_class(target.address), ended.word, time.monotonic() - began)
    return ended


async def _run(conn, shell: Shell, code: bytes, limit_s: int, started, stop: asyncio.Event) -> Ended:
    n = secrets.token_hex(8).encode()
    line = _script_line(shell.work, code)
    hearing = asyncio.create_task(_on(stop, conn.close))  # nothing to end yet: just leave
    try:
        number = await _number(conn, shell.start, n, limit_s)
        if number is None:
            return Ended("not_sent")
        process, pid, pid_started, rest = number
        may_go = await started(pid, pid_started)
        # No await between this look and the write: a stop is either seen here
        # or follows the script as the line "stop".
        if not may_go or stop.is_set():
            return Ended("not_sent")
        hearing.cancel()
        try:
            process.stdin.write(line)
        except OSError:  # the channel is shut, not a byte left this machine
            return Ended("not_sent")
        return await _until_end(process, _Output(n), rest, limit_s, stop)
    finally:
        hearing.cancel()


def _script_line(work: str, code: bytes) -> bytes:
    """A cut-off script can still be a valid one, and a worse one. So the line ends with
    the length of what stands before, and a full stop, which Base64 does not have."""
    parts = base64.b64encode(work.encode("utf-16-le")) + b" " + base64.b64encode(code)
    return parts + b" %d.\n" % len(parts)


async def _on(stop: asyncio.Event, act: Callable[[], None]) -> None:
    await stop.wait()
    act()


async def _number(conn, command: str, n: bytes, limit_s: int):
    """Starts the starter: (process, pid, start time, what came behind), or None without its number."""
    wanted = re.compile(n + rb" pid (\d{1,10}) (\d{1,19})\r?\n")
    heard = b""
    try:
        async with asyncio.timeout(PID_S):
            process = await _command(conn, command)
            process.stdin.write(n + b" %d\n" % limit_s)
            while chunk := await process.stdout.read(64 * KB):
                heard = heard[-_EDGE:] + chunk
                if m := wanted.search(heard):
                    return process, int(m[1]), int(m[2]), heard[m.end():]
    except (OSError, asyncssh.Error):  # TimeoutError is an OSError
        pass
    return None


async def _until_end(process, said: _Output, rest: bytes, limit_s: int, stop: asyncio.Event) -> Ended:
    """From here on the script may have run: only an end line says how it ended."""
    loop = asyncio.get_running_loop()
    end = said.feed(rest)
    hearing = None
    try:
        async with asyncio.timeout(limit_s + GRACE_S) as clock:

            def tell() -> None:
                try:
                    process.stdin.write(b"stop\n")
                except OSError:
                    return  # it is over already
                if not clock.expired():
                    clock.reschedule(min(clock.when(), loop.time() + GRACE_S))

            hearing = asyncio.create_task(_on(stop, tell))
            while end is None and (chunk := await process.stdout.read(64 * KB)):
                end = said.feed(chunk)
    except (OSError, asyncssh.Error):
        pass
    finally:
        if hearing:
            hearing.cancel()
    if end is None:
        return Ended("connection_lost", None, *await asyncio.to_thread(said.told))
    word, exit_code = end
    if word == "no_script":  # the starter stopped waiting before the script came
        return Ended("not_sent")
    return Ended(word, exit_code if word == "done" else None, *await asyncio.to_thread(said.told))


@_quietly
async def end(target: Target, pid: int, pid_started: int) -> bool:
    """Ends a starter from a second connection. True: nothing of it runs any more.

    An error while looking proves nothing: every doubt is False."""
    shell = _shell(target.system)
    # Beyond 2^31 the device could not look the number up and would call it gone.
    if type(pid) is not int or type(pid_started) is not int or not 0 < pid < 2**31 or not 0 <= pid_started < 2**63:
        raise ValueError("pid and pid_started must be the numbers of the pid line")
    try:
        conn = await _connect(target)
    except (NoKey, Unreachable):
        return False
    try:
        async with asyncio.timeout(END_S):
            process = await _command(conn, shell.end(pid, pid_started), stdin=asyncssh.DEVNULL)
            heard = b""
            while len(heard) < 64 * KB and (chunk := await process.stdout.read(4 * KB)):
                heard += chunk
                if word := re.search(rb"^(gone|other|ended|not ended|unsure)\r?\n", heard, re.MULTILINE):
                    return word[1] in (b"gone", b"other", b"ended")
    except (OSError, asyncssh.Error):
        pass
    finally:
        await _close(conn)
    return False


# ── the output ───────────────────────────────────────────────────────────────


class _Output:
    """Finds the end line and holds the first and the last part of the rest."""

    def __init__(self, n: bytes):
        self._n = n
        # ``n`` is known to the two ends only, so wherever it stands it is the
        # starter's. The line break before it belongs to the starter as well.
        # ``70 no_job`` and ``75 no_script`` come without the count at the end.
        self._end = re.compile(
            rb"(?:\r?\n)?" + n + rb" end (-?\d{1,11}) "
            rb"(done|stopped|time_limit|not_ended|no_job|no_script)(?: -?\d{1,11})?\r?\n"
        )
        self._open = b""  # may still be the beginning of an end line
        self._head, self._tail = bytearray(), bytearray()
        self._missing = False

    def feed(self, chunk: bytes) -> tuple[str, int] | None:
        data = self._open + chunk
        if self._n in data and (m := self._end.search(data)):
            self._hold(data[: m.start()])
            self._open = b""
            return m[2].decode(), int(m[1])
        self._hold(data[:-_EDGE])
        self._open = data[-_EDGE:]
        return None

    def _hold(self, data: bytes) -> None:
        room = HOLD_HEAD - len(self._head)
        self._head += data[:room]
        self._tail += data[room:]
        if len(self._tail) > HOLD_TAIL:
            del self._tail[:-HOLD_TAIL]
            self._missing = True

    def told(self) -> tuple[str, bool, int]:
        """(output, cut, masked). Runs in a thread: masking 64 KB can take a while. Masks first, cuts second: a cut secret has no shape."""
        self._hold(self._open)
        self._open = b""
        if not self._missing:
            text, masked = _mask((self._head + self._tail).decode("utf-8", "replace"))
            if len(text.encode()) <= SHOW_HEAD + SHOW_TAIL:
                return text, False, masked
            return _joined(_first(text, SHOW_HEAD), _last(text, SHOW_TAIL)), True, masked
        head, in_head = _mask(_open_key_shut(self._head.decode("utf-8", "replace")))
        tail, in_tail = _mask(self._tail.decode("utf-8", "replace"))
        return (
            _joined(_first(_without_torn_end(head), SHOW_HEAD), _last(_without_torn_start(tail), SHOW_TAIL)),
            True,
            in_head + in_tail,
        )


_MARK = re.compile("<redacted>", re.IGNORECASE)
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
#: One line can be longer than all that is held. Then there is no line break to
#: cut at, and this much next to the gap goes instead: more than any secret has.
_TORN_HEAD, _TORN_TAIL = 8 * KB, 16 * KB


def _mask(text: str) -> tuple[str, int]:
    shown = mask_text(text)
    return shown, max(0, len(_MARK.findall(shown)) - len(_MARK.findall(text)))


def _open_key_shut(head: str) -> str:
    """A private key whose end is in the gap: nothing behind its first line stays."""
    closed = max((m.end() for m in _KEY_END.finditer(head)), default=0)
    begin = _KEY_BEGIN.search(head, closed)
    return head[: begin.end()] if begin else head


def _without_torn_end(head: str) -> str:
    at = head.rfind("\n")
    return head[: at + 1] if at >= 0 else head[:-_TORN_HEAD]


def _without_torn_start(tail: str) -> str:
    end = _KEY_END.search(tail)
    if end and not _KEY_BEGIN.search(tail, 0, end.start()):
        return tail[end.end():]  # the rest of a key that begins in the gap
    at = tail.find("\n")
    return tail[at + 1:] if 0 <= at < HOLD_TAIL - SHOW_TAIL else tail[_TORN_TAIL:]


def _first(text: str, size: int) -> str:
    return text.encode()[:size].decode("utf-8", "ignore")


def _last(text: str, size: int) -> str:
    return text.encode()[-size:].decode("utf-8", "ignore")


def _joined(head: str, tail: str) -> str:
    return head + ("\n" if head and not head.endswith("\n") else "") + tail
