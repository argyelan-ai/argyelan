"""The screen of a chat's own computer, for watching (bauplan B3).

A person who opens the screen of a chat's place watches through
``WS …/computer/screen`` (``routers/chat_computer.py``). Behind it runs one
long-lived ``docker exec -i -u screen <place> place-screen`` per watched place, through
``docker_gateway``. No port and no network go into the place (ADR-121 §4).

Interface B, the helper's stdout: 1 byte kind (``F`` picture, ``J`` JSON),
4 bytes length (big endian), then the content. stdin: JSON lines; only the
input of the person who has control (``place_control.py``, ADR-122 §5) is
ever written to it, ``{"op":"input","event":…}``, and its end tells the
helper to stop. stderr is not read: it may hold what the place shows.

- **Hostile input.** Everything from the place is checked before it passes:
  the kind, the length (:data:`MAX_FRAME`; a JSON message
  :data:`MAX_JSON`), the start of a JPEG, every JSON field. The first wrong
  byte closes the channel (``failed`` with a code), and the helper is tried
  again after a pause. URL and title are cut to a length and passed as
  text, without control characters. The messages to a watcher are made
  here, field by field, never handed on as they came. No picture, URL or
  title goes into a log.
- **One exec, many watchers.** All watchers of a place share one channel.
  The exec ends when the last watcher leaves, on :meth:`ScreenHub.shutdown`,
  and when the place stops, pauses, fails or is renewed.
- **The newest picture, never a queue.** A watcher holds at most one state,
  one pointer and one picture that wait; a newer one replaces it. The next
  picture goes to a watcher only after its ``seen`` for the last one.
- **A computer from before the screen** has neither the user nor the helper:
  the exec ends at once without a word. That is said as ``failed`` /
  ``needs_renewal``, and no exec is tried again for that container. The place
  gets the screen when it is made new: at its next start after it went off
  (quiet for long, or turned off), never while it runs.
- **Watching wakes nothing.** The place's row is looked at every
  :data:`KEEP_S`; no exec while it is not ``on``. While it is on, the
  channel renews the place's watch lease (``PlaceManager.watch``), so it does
  not fall asleep while somebody watches; the lease lapses by itself
  (``places.WATCH_S``) once the last watcher has gone.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger("mc.place_screen")

#: The helper in the place's image (bauplan B2), run as the screen's own user
#: (ADR-122 §2), never as the agent.
HELPER = "place-screen"
USER = "screen"
#: ``docker exec`` could not start the helper: no such user (an image from
#: before the screen, 1) or no such program (126, 127). The helper itself
#: never ends with these (it says what failed in a message).
_NOT_IN_IMAGE = frozenset({1, 126, 127})
#: Interface B: the largest content of one message.
MAX_FRAME = 4 * 1024 * 1024
#: A JSON message is small; a larger one is wrong, not a picture.
MAX_JSON = 64 * 1024
URL_CHARS = 2048
TITLE_CHARS = 300
#: How often the place's row is looked at and its watch lease renewed
#: (well inside ``places.WATCH_S``).
KEEP_S = 5.0
#: Pauses before the helper is tried again, one after the other; the last one
#: repeats. A good message starts the row again.
RETRY_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0)
#: How long a helper may take to end once its stdin is closed.
END_WAIT_S = 2.0
_JPEG_START = b"\xff\xd8\xff"
#: ``off`` from the helper: no browser runs (``no_page``); watching starts none.
_SCREENS = frozenset({"off", "starting", "live", "failed"})
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_LIMIT = 16384
#: C0 and C1 control characters, and the marks that turn text around.
_HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class Proc(Protocol):
    """What :func:`gateway_spawn` gives: an ``asyncio`` subprocess."""

    stdin: Any
    stdout: asyncio.StreamReader
    returncode: int | None

    async def wait(self) -> int: ...

    def kill(self) -> None: ...


@dataclass(frozen=True)
class Look:
    """What the place's row says: ``on``, ``starting``, ``paused``, ``off``,
    ``failed``; ``disabled`` while places are switched off; None: gone."""

    state: str | None
    renewed_at: Any = None


class Broken(Exception):
    """The helper's output is wrong; ``code`` says how (never its content)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Ended(Exception):
    """The helper's output ended between two messages."""


# ── reading interface B ─────────────────────────────────────────────────


async def read_message(stdout: asyncio.StreamReader) -> tuple[str, Any]:
    """One checked message: ``("F", jpeg bytes)`` or ``("J", dict)``. Raises
    :class:`Ended` at a clean end, :class:`Broken` for everything else. A
    length over the limit is refused before anything of it is read."""
    try:
        head = await stdout.readexactly(5)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            raise Ended() from None
        raise Broken("torn") from None
    kind, length = head[:1], int.from_bytes(head[1:], "big")
    if kind not in (b"F", b"J"):
        raise Broken("bad_kind")
    if length > (MAX_FRAME if kind == b"F" else MAX_JSON):
        raise Broken("too_large")
    try:
        body = await stdout.readexactly(length)
    except asyncio.IncompleteReadError:
        raise Broken("torn") from None
    if kind == b"F":
        if not body.startswith(_JPEG_START):
            raise Broken("bad_picture")
        return "F", body
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Broken("bad_json") from None
    return "J", _checked(doc)


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise Broken("bad_fields")
    return _HIDDEN.sub("", value[: limit * 4])[:limit]


def _size(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= _LIMIT:
        raise Broken("bad_fields")
    return value


def _share(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Broken("bad_fields")
    value = float(value)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise Broken("bad_fields")
    return value


def _checked(doc: Any) -> dict[str, Any]:
    """The helper's JSON, rebuilt from its known fields only."""
    if not isinstance(doc, dict):
        raise Broken("bad_fields")
    kind = doc.get("type")
    if kind == "state":
        screen = doc.get("screen")
        if screen not in _SCREENS:
            raise Broken("bad_fields")
        reason = doc.get("reason")
        if reason is not None and not (isinstance(reason, str) and _CODE.fullmatch(reason)):
            raise Broken("bad_fields")
        page = doc.get("page")
        if page is not None:
            if not isinstance(page, dict):
                raise Broken("bad_fields")
            page = {"url": _text(page.get("url", ""), URL_CHARS), "title": _text(page.get("title", ""), TITLE_CHARS)}
        # what the keeper says: a person has control or the agent (interface
        # A says it per person, ``place_control.view``)
        return {"type": "state", "screen": screen, "reason": reason, "width": _size(doc.get("width")),
                "height": _size(doc.get("height")), "page": page,
                "control": "person" if doc.get("control") == "person" else "agent"}
    if kind == "pointer":
        click = doc.get("click", False)
        if not isinstance(click, bool):
            raise Broken("bad_fields")
        return {"type": "pointer", "x": _share(doc.get("x")), "y": _share(doc.get("y")), "click": click}
    if kind == "refused":
        reason = doc.get("reason")
        if doc.get("op") != "input" or not (isinstance(reason, str) and _CODE.fullmatch(reason)):
            raise Broken("bad_fields")
        return {"type": "refused", "op": "input", "reason": reason}
    raise Broken("bad_fields")


# ── a watcher ───────────────────────────────────────────────────────────


class Watcher:
    """One open screen socket. What waits for it is one item of each kind,
    the newest; :meth:`next` gives them in the order state, pointer,
    picture, and ``None`` once the channel has closed for good."""

    def __init__(self) -> None:
        self._state: dict | None = None
        self._pointer: dict | None = None
        self._picture: bytes | None = None
        self._note: dict | None = None  # the keeper refused a person's input
        self._out: int | None = None  # the number of the picture not yet seen
        self._closed = False
        self._ready = asyncio.Event()

    def _offer(self, *, state: dict | None = None, pointer: dict | None = None,
               picture: bytes | None = None, note: dict | None = None) -> None:
        if note is not None:
            self._note = note
        if state is not None:
            self._state = state
        if pointer is not None:
            self._pointer = pointer
        if picture is not None:
            self._picture = picture
        self._wake()

    def _close(self) -> None:
        self._closed = True
        self._wake()

    def _wake(self) -> None:
        if self._sendable():
            self._ready.set()

    def _sendable(self) -> bool:
        return (self._closed or self._state is not None or self._pointer is not None or self._note is not None
                or (self._picture is not None and self._out is None))

    def seen(self, n: int) -> None:
        """The person's ``seen``: only the number last sent counts."""
        if self._out is not None and n == self._out:
            self._out = None
            self._wake()

    async def next(self) -> dict | bytes | None:
        while True:
            await self._ready.wait()
            self._ready.clear()
            if self._state is not None:
                item, self._state = self._state, None
            elif self._note is not None:
                item, self._note = self._note, None
            elif self._pointer is not None:
                item, self._pointer = self._pointer, None
            elif self._picture is not None and self._out is None:
                item, self._picture = self._picture, None
                self._out = int.from_bytes(item[:4], "big")
            elif self._closed:
                self._ready.set()
                return None
            else:
                continue
            self._wake()
            return item


# ── one place's channel ─────────────────────────────────────────────────


def _kill(proc: Proc) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _state(screen: str, reason: str | None = None, *, width: int | None = None, height: int | None = None,
           page: dict | None = None) -> dict[str, Any]:
    return {"type": "state", "screen": screen, "reason": reason, "width": width, "height": height,
            "page": page, "control": "agent"}


class _Channel:
    def __init__(self, hub: "ScreenHub", place_id: uuid.UUID) -> None:
        self.hub, self.place_id = hub, place_id
        self.watchers: set[Watcher] = set()
        self.state: dict | None = None
        self.picture: bytes | None = None
        self.proc: Proc | None = None
        self._n = 0
        self._renewed_at: Any = None
        self._old: Any = ()  # renewed_at of a container without the screen
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"place-screen-{self.place_id}")

    def join(self, watcher: Watcher) -> None:
        self.watchers.add(watcher)
        watcher._offer(state=self.state, picture=self.picture)

    def _say(self, state: dict) -> None:
        if state == self.state:
            return
        self.state = state
        for w in self.watchers:
            w._offer(state=state)

    def _show(self, jpeg: bytes) -> None:
        self._n = self._n % 0xFFFFFFFF + 1
        self.picture = self._n.to_bytes(4, "big") + jpeg
        for w in self.watchers:
            w._offer(picture=self.picture)

    def _forget(self) -> None:
        """No picture of an earlier run is shown again: not to whoever joins,
        not one that still waits for a watcher's ``seen``."""
        self.picture = None
        for w in self.watchers:
            w._picture = w._pointer = None

    def _point(self, pointer: dict) -> None:
        for w in self.watchers:
            w._offer(pointer=pointer)

    def poke(self) -> None:
        """Who has control changed: each watcher gets the state again."""
        if self.state is not None:
            for w in self.watchers:
                w._offer(state=self.state)

    def input(self, event: dict, take: int | None) -> bool:
        """One event of the person with control to the helper, in order, with
        the number of its take. False: no helper runs, or it does not read
        (nothing is kept)."""
        proc = self.proc
        if proc is None or proc.returncode is not None or proc.stdin is None:
            return False
        transport = getattr(proc.stdin, "transport", None)
        if transport is not None and transport.get_write_buffer_size() > MAX_JSON * 16:
            return False
        try:
            proc.stdin.write(json.dumps({"op": "input", "event": event, "take": take},
                                        ensure_ascii=False).encode() + b"\n")
        except Exception:  # noqa: BLE001 — a pipe that broke; never what was in it
            return False
        return True

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — the helper and the watchers still end
                logger.error("place_screen_fault place=%s error=%s", self.place_id, type(exc).__name__)
        await self._end()
        for w in self.watchers:
            w._close()

    async def _end(self) -> None:
        """Close the helper's stdin (its sign to end), wait a little, then
        kill. A cancel on the way kills it at once and goes on: the caller
        waits for it again (:meth:`stop`)."""
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.returncode is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:  # noqa: BLE001 — a pipe already gone
                    pass
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), self.hub._end_wait_s)
                except asyncio.TimeoutError:
                    _kill(proc)
                    try:
                        await asyncio.wait_for(asyncio.shield(proc.wait()), self.hub._end_wait_s)
                    except asyncio.TimeoutError:
                        logger.warning("place_screen_not_ended place=%s", self.place_id)
        except asyncio.CancelledError:
            _kill(proc)
            raise
        if self.proc is proc:
            self.proc = None

    async def _look(self) -> Look:
        try:
            return await self.hub._look(self.place_id)
        except Exception:  # noqa: BLE001 — not known: no exec, look again later
            logger.warning("place_screen_look_failed place=%s", self.place_id)
            return Look("unknown")

    async def _keep(self) -> None:
        try:
            await self.hub._keep(self.place_id)
        except Exception:  # noqa: BLE001 — renewed again at the next look
            pass

    def _not_on(self, look: Look) -> None:
        self._forget()
        if look.state == "disabled":
            self._say(_state("off", "places_disabled"))
        elif look.state == "starting":
            self._say(_state("starting", "computer_starting"))
        elif look.state == "unknown":
            self._say(_state("failed", "computer_unknown"))
        else:
            self._say(_state("off", "computer_off"))

    async def _run(self) -> None:
        tries = 0
        try:
            while True:
                look = await self._look()
                if look.state != "on":
                    self._not_on(look)
                    tries = 0
                    await asyncio.sleep(self.hub._keep_s)
                    continue
                await self._keep()
                if look.renewed_at == self._old:  # the same old container: no exec
                    await asyncio.sleep(self.hub._keep_s)
                    continue
                code, good = await self._one_exec(look)
                if code is None:
                    tries = 0
                    continue  # the place stopped or was renewed: look at once
                self._say(_state("failed", code))
                if code == "needs_renewal":
                    self._old = look.renewed_at
                    continue
                tries = 0 if good else tries + 1
                retry = self.hub._retry_s
                await asyncio.sleep(retry[min(max(tries - 1, 0), len(retry) - 1)])
        finally:
            await self._end()

    async def _one_exec(self, look: Look) -> tuple[str | None, bool]:
        """One helper, until it ends, breaks, or the place is not on any more
        (``None``: no failure). ``good``: it said something right first."""
        if look.renewed_at != self._renewed_at:  # another container than the last picture's
            self._forget()
            self._renewed_at = look.renewed_at
        self._say(_state("starting"))
        try:
            self.proc = await self.hub._spawn(self.hub._name(self.place_id))
        except Exception as exc:  # noqa: BLE001 — Docker missing, drain, …
            logger.warning("place_screen_not_started place=%s error=%s", self.place_id, type(exc).__name__)
            return "cannot_start", False
        logger.info("place_screen_open place=%s", self.place_id)
        good = False
        reader = asyncio.create_task(self._read(self.proc))
        try:
            while True:
                done, _ = await asyncio.wait({reader}, timeout=self.hub._keep_s)
                if done:
                    try:
                        code, good = reader.result()
                    except Exception as exc:  # noqa: BLE001 — a fault of ours ends this try, not the channel
                        logger.error("place_screen_fault place=%s error=%s", self.place_id, type(exc).__name__)
                        code, good = "internal", False
                    if code == "ended" and not good and await self._exit_code() in _NOT_IN_IMAGE:
                        code = "needs_renewal"
                    logger.info("place_screen_closed place=%s reason=%s", self.place_id, code)
                    return code, good
                now = await self._look()
                if now.state != "on" or now.renewed_at != look.renewed_at:
                    logger.info("place_screen_closed place=%s reason=place_%s", self.place_id, now.state)
                    # Before the helper's end, which may take seconds: who
                    # joins meanwhile must not get the old screen.
                    self._forget()
                    if now.state != "on":
                        self._not_on(now)
                    else:
                        self._say(_state("starting"))
                    return None, True  # said once it has ended: the next look
                await self._keep()
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await self._end()

    async def _exit_code(self) -> int | None:
        proc = self.proc
        if proc is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(proc.wait()), self.hub._end_wait_s)
        except asyncio.TimeoutError:
            return None

    async def _read(self, proc: Proc) -> tuple[str, bool]:
        good = False
        failed: str | None = None
        width = height = page = None
        while True:
            try:
                kind, body = await read_message(proc.stdout)
            except Ended:
                return (failed or "ended"), good
            except Broken as exc:
                return exc.code, good
            except OSError:  # the pipe itself broke
                return "torn", good
            if kind == "F":
                self._show(body)
                good = True
                failed = None
            elif body["type"] == "pointer":
                self._point(body)
                good = True
            elif body["type"] == "refused":
                for w in self.watchers:
                    w._offer(note=body)
                good = True
            else:
                if body["screen"] == "off":
                    self._forget()  # no picture of a browser that is gone
                width, height, page = body["width"], body["height"], body["page"]
                self._say({**_state(body["screen"], body["reason"], width=width, height=height, page=page),
                           "control": body["control"]})
                if body["screen"] == "failed":
                    failed = body["reason"] or "failed"
                else:
                    good = True
                    failed = None


# ── the hub ─────────────────────────────────────────────────────────────


Spawn = Callable[[str], Awaitable[Proc]]


async def gateway_spawn(container: str) -> Proc:
    """``docker exec -i -u screen <container> place-screen``."""
    from app.services import docker_gateway

    return await docker_gateway.create_subprocess(
        ["exec", "-i", "-u", USER, container, HELPER], stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)


async def look_place(place_id: uuid.UUID) -> Look:
    """The place's row, read on a connection of its own."""
    from app import database
    from app.config import settings
    from app.models.chat_place import ChatPlace

    if not settings.places_per_chat:
        return Look("disabled")
    async with database.async_session_maker() as s:
        row = await s.get(ChatPlace, place_id)
        return Look(None) if row is None else Look(row.state, row.renewed_at)


async def keep_place(place_id: uuid.UUID) -> None:
    """Renew the place's watch lease; never waits for its lock."""
    from app.services import places

    await places.manager().watch(place_id, wait=False)


def place_name(place_id: uuid.UUID) -> str:
    from app.services import places

    return places.manager().name(place_id)


class ScreenHub:
    def __init__(self, *, spawn: Spawn = gateway_spawn,
                 look: Callable[[uuid.UUID], Awaitable[Look]] = look_place,
                 keep: Callable[[uuid.UUID], Awaitable[Any]] = keep_place,
                 name: Callable[[uuid.UUID], str] = place_name, keep_s: float = KEEP_S,
                 retry_s: Sequence[float] = RETRY_S, end_wait_s: float = END_WAIT_S) -> None:
        self._spawn, self._look, self._keep, self._name = spawn, look, keep, name
        self._keep_s, self._retry_s, self._end_wait_s = keep_s, tuple(retry_s), end_wait_s
        self._channels: dict[uuid.UUID, _Channel] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def poke(self, place_id: uuid.UUID) -> None:
        channel = self._channels.get(place_id)
        if channel is not None:
            channel.poke()

    def input(self, place_id: uuid.UUID, event: dict, take: int | None) -> bool:
        channel = self._channels.get(place_id)
        return channel is not None and channel.input(event, take)

    def running(self, place_id: uuid.UUID) -> bool:
        """Is an exec open for this place now."""
        channel = self._channels.get(place_id)
        return channel is not None and channel.proc is not None and channel.proc.returncode is None

    @asynccontextmanager
    async def watching(self, place_id: uuid.UUID) -> AsyncIterator[Watcher]:
        watcher = Watcher()
        async with self._lock:
            if self._closed:
                watcher._close()
                channel = None
            else:
                channel = self._channels.get(place_id)
                if channel is None:
                    channel = self._channels[place_id] = _Channel(self, place_id)
                    channel.start()
                channel.join(watcher)
        try:
            yield watcher
        finally:
            if channel is not None:
                await self._leave(channel, watcher)

    async def _leave(self, channel: _Channel, watcher: Watcher) -> None:
        async with self._lock:
            channel.watchers.discard(watcher)
            if channel.watchers or self._channels.get(channel.place_id) is not channel:
                return
            del self._channels[channel.place_id]  # a new watcher now gets a new channel
        await asyncio.shield(channel.stop())  # outside the lock: other screens open meanwhile

    async def shutdown(self) -> None:
        """The backend ends: every exec ends, every watcher hears ``None``."""
        async with self._lock:
            self._closed = True
            channels, self._channels = list(self._channels.values()), {}
        await asyncio.gather(*(c.stop() for c in channels), return_exceptions=True)


_hub: ScreenHub | None = None


def hub() -> ScreenHub:
    """The process's hub, on MC's own database, manager and Docker."""
    global _hub
    if _hub is None:
        _hub = ScreenHub()
    return _hub


async def shutdown() -> None:
    if _hub is not None:
        await _hub.shutdown()
