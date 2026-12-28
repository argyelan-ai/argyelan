"""The Files and Computer menu of a chat with a computer of its own (ADR-121).

A chat's place has folders of its own below ``<place_root>/<id>/``; ``files``
is the one the operator sees in **Files** (``/workspace/files`` in the place)
and it outlives the place. Everything here reads that folder without following
a link at any part, and every refusal carries a code of
``docs/specs/chat-commands.md``.

``WS …/computer/screen`` shows the place's screen to a person who watches
(``services/place_screen.py``); watching only, nothing goes into the place.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import stat
import uuid
from collections import deque
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, Request, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import WS_CLOSE_FORBIDDEN, WS_CLOSE_UNAUTHENTICATED, Role, has_role, require_role, websocket_user
from app.database import get_session, release_session
from app.routers.chat_commands import _CodedRoute, _no
from app.services import chat_record, place_screen, places
from app.services.open_below import open_below

logger = logging.getLogger("mc.chat_computer")

router = APIRouter(
    prefix="/api/v1/chat-record/chats/{chat_id}", tags=["chat-record"], route_class=_CodedRoute
)


#: What a browser may show by itself; everything else is only a download.
_SHOWN = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
#: Most files one listing answers with.
MAX_FILES = 500
#: Most folder entries one walk looks at.
MAX_SCAN = 5_000
#: Deepest folder level the walk enters below the files folder.
MAX_DEPTH = 12
_CHUNK = 64 * 1024

_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _files_root(place_id: uuid.UUID) -> Path:
    return places.place_root() / str(place_id) / "files"


async def _seeing(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
) -> uuid.UUID:
    """Read access: any viewer who may see the chat, archived or not, and only
    while it has a computer. The request's connection goes back to the pool before the disk
    is read."""
    place_id = await _chat_place(session, current_user, chat_id, archived=True)
    await release_session(session, route=request.url.path)
    return place_id


async def _switching(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> uuid.UUID:
    """Turning off and the GitHub switch: admins, on a chat they may see. The
    connection goes back to the pool before the manager is asked (a wait for
    the place's lock or Docker holds none)."""
    place_id = await _chat_place(session, current_user, chat_id)
    await release_session(session, route=request.url.path)
    return place_id


async def _chat_place(
    session: AsyncSession, user: Any, chat_id: uuid.UUID, *, archived: bool = False
) -> uuid.UUID:
    if not chat_record.enabled():
        raise _no("chat_record_disabled")
    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise _no("chat_gone")
    if chat.archived_at is not None and not archived:
        raise _no("chat_archived")
    if chat.place_id is None:
        raise _no("no_computer")
    return chat.place_id


def _answer(outcome: Any, *, on: bool | None = None) -> dict[str, Any]:
    status, reason = outcome.status, outcome.reason
    if status in ("done", "ready", "disabled"):
        return {} if on is None else {"on": on}
    if status == "gone":
        raise _no("chat_gone")
    if status == "waiting":
        raise _no("place_waiting", **({"working": outcome.working} if outcome.working is not None else {}))
    if status == "deferred":
        raise _no("place_deferred")
    if status == "failed":
        raise _no("place_failed", **({"why": reason} if reason else {}))
    if status == "refused":
        if reason == "locked":
            raise _no("agent_busy")
        if reason == "busy":
            raise _no("turn_running")
        if reason == "project":
            raise _no("project_no_github")
        if reason == "installing":
            raise _no("install_running")
        raise _no("place_deferred")
    raise _no("place_deferred")


@router.post("/computer/off")
async def turn_off_computer(place_id: uuid.UUID = Depends(_switching)) -> dict[str, Any]:
    """**Turn off now**: stop this chat's computer at once; its files and chat
    stay. Skipped: the watching check and an install; never a running turn
    (409 ``turn_running``)."""
    outcome = await places.manager().turn_off(place_id, operator=True, wait=False)
    return _answer(outcome)


class GithubBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: StrictBool


@router.post("/computer/github")
async def set_github_access(
    body: GithubBody, place_id: uuid.UUID = Depends(_switching)
) -> dict[str, Any]:
    """The chat's GitHub access switch; changing it renews the place at once.
    The same value changes nothing. 409 ``turn_running``, ``install_running``,
    ``place_deferred``; ``project_no_github``: never on in a chat with a project
    (ADR-124)."""
    outcome = await places.manager().set_github(place_id, body.on, wait=False)
    return _answer(outcome, on=body.on)


def _usable_name(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in name)


def _open_folder(root_fd: int, parts: tuple[str, ...]) -> int:
    """A folder below the root, every part opened relative to the one before
    it without following a link. The caller closes it."""
    fd = os.dup(root_fd)
    for part in parts:
        try:
            child = os.open(part, _ROOT_FLAGS, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def _walk_files(root: Path) -> tuple[list[dict[str, Any]], bool]:
    """Regular files below ``root`` (relative POSIX paths), newest first, and
    whether some are missing. Level by level, so a folder with thousands of
    files (``node_modules``) never uses up the walk before the files beside it
    are seen. Links, pipes and devices are skipped."""
    try:
        root_fd = os.open(root, _ROOT_FLAGS)
    except OSError:
        return [], False
    found: list[tuple[str, int, int]] = []
    folders: deque[tuple[str, ...]] = deque([()])
    scanned = 0
    truncated = too_deep = False
    try:
        while folders and not truncated:
            parts = folders.popleft()
            try:
                fd = _open_folder(root_fd, parts)
            except OSError:
                continue
            try:
                with os.scandir(fd) as it:  # never more names than may be looked at: a place can make millions
                    names = sorted(entry.name for entry in islice(it, MAX_SCAN + 1 - scanned))
                for name in names:
                    scanned += 1
                    if scanned > MAX_SCAN:
                        truncated = True
                        break
                    if not _usable_name(name):
                        continue
                    try:
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        found.append(("/".join((*parts, name)), st.st_size, st.st_mtime_ns))
                    elif stat.S_ISDIR(st.st_mode):
                        if len(parts) < MAX_DEPTH:
                            folders.append((*parts, name))
                        else:
                            too_deep = True
            except OSError:
                continue
            finally:
                os.close(fd)
    finally:
        os.close(root_fd)
    truncated = truncated or too_deep

    found.sort(key=lambda row: (-row[2], row[0]))
    if len(found) > MAX_FILES:
        truncated = True
        found = found[:MAX_FILES]
    files = [
        {
            "path": path,
            "size": size,
            "modified": datetime.fromtimestamp(mtime_ns / 1_000_000_000, timezone.utc).isoformat(),
        }
        for path, size, mtime_ns in found
    ]
    return files, truncated


@router.get("/computer/files")
async def get_computer_files(place_id: uuid.UUID = Depends(_seeing)) -> dict[str, Any]:
    """Every file of this chat's own files folder (``/workspace/files``),
    newest first: ``{"files": [{"path", "size", "modified"}], "truncated"}``.
    A missing folder is an empty list. Links are never followed."""
    root = _files_root(place_id)
    files, truncated = await asyncio.to_thread(_walk_files, root)
    return {"files": files, "truncated": truncated}


def _path_parts(raw: str) -> list[str]:
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise _no("file_unknown")
    parts = raw.split("/")
    if any(part in ("", ".", "..") or not _usable_name(part) for part in parts):
        raise _no("file_unknown")
    return parts


def _disposition(kind: str, name: str) -> str:
    fallback = "".join(c if 0x20 <= ord(c) < 0x7F and c not in '"\\' else "_" for c in name) or "file"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def _read_from(handle: BinaryIO, length: int) -> AsyncIterator[bytes]:
    try:
        fd = handle.fileno()
        offset = 0
        while offset < length:
            chunk = await anyio.to_thread.run_sync(os.pread, fd, min(_CHUNK, length - offset), offset)
            if not chunk:
                break
            offset += len(chunk)
            yield chunk
    finally:
        handle.close()


@router.get("/computer/files/{path:path}")
async def get_computer_file(path: str, place_id: uuid.UUID = Depends(_seeing)):
    """One file of this chat's own files folder, read from the opened
    descriptor without following a link. Images are inline; everything else
    (SVG and HTML above all) is a download. 404 ``file_unknown`` for every
    other name, link, folder, pipe or device."""
    parts = _path_parts(path)
    files = _files_root(place_id)
    try:  # from the place's own folder, which only MC writes: ``files`` itself is no link either
        handle = await asyncio.to_thread(open_below, files.parent, files.joinpath(*parts))
    except (OSError, ValueError):
        raise _no("file_unknown") from None
    try:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise _no("file_unknown")
        name = parts[-1]
        guessed = mimetypes.guess_type(name)[0] or ""
        shown = guessed in _SHOWN
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": _disposition("inline" if shown else "attachment", name),
            "Content-Length": str(st.st_size),
        }
        return StreamingResponse(
            _read_from(handle, st.st_size),
            media_type=guessed if shown else "application/octet-stream",
            headers=headers,
        )
    except BaseException:
        handle.close()
        raise


# ── the screen ──────────────────────────────────────────────────────────

#: How often an open screen looks again whether its person may still see the chat.
SCREEN_ACCESS_S = 15.0
#: The largest client message that is read at all: a ``text`` event of
#: 4000 characters, written out as JSON.
SCREEN_MESSAGE_CHARS = 32768
#: The keys a person may press (interface A). Every key with its modifiers
#: (sorted), exactly these and nothing else: no shortcut of the browser that
#: opens the inspector (ctrl+shift+c), the task manager (shift+Escape),
#: clearing data (ctrl+shift+Delete), tabs or windows. The keeper holds the
#: same table (a test compares them).
SCREEN_KEY_COMBOS: frozenset[tuple[str, tuple[str, ...]]] = frozenset(
    {(k, ()) for k in ("Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp",
                       "ArrowDown", "Home", "End", "PageUp", "PageDown")}
    | {(k, ("ctrl",)) for k in ("a", "c", "v", "x", "z")} | {("z", ("ctrl", "shift"))}
    | {(k, ("shift",)) for k in ("Tab", "Enter", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End",
                                 "PageUp", "PageDown")}
    | {(k, ("ctrl",)) for k in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "Backspace",
                                "Delete", "Enter", "Tab")}
    | {(k, ("ctrl", "shift")) for k in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "Tab")})
SCREEN_TEXT_CHARS = 4000
SCREEN_WHEEL = 2000
#: Reasons of interface A for a refused take, done or input.
_REFUSED = frozenset({"not_allowed", "other_has_control", "not_in_control", "no_browser", "cut_unconfirmed",
                      "door_taken", "too_fast", "failed"})
#: Close codes after the socket was accepted; the close reason is the code
#: of ``docs/specs/chat-commands.md``.
SCREEN_CLOSE = {"chat_gone": 4404, "chat_record_disabled": 4404, "no_computer": 4409}
_GOING_AWAY = 1001
_ARCHIVED = json.dumps({"type": "state", "screen": "off", "reason": "chat_archived", "width": None,
                        "height": None, "page": None, "control": "agent"})


async def _screen_of(user: Any, raw_id: str) -> tuple[uuid.UUID | None, str | None, bool]:
    """``(place_id, refusal, archived)`` for this person, as for ``…/entries``:
    a malformed id, an unknown chat and one they may not see are all
    ``chat_gone``. The connection is closed before the socket runs."""
    if not chat_record.enabled():
        return None, "chat_record_disabled", False
    try:
        chat_id = uuid.UUID(raw_id)
    except ValueError:
        return None, "chat_gone", False
    from app import database

    async with database.async_session_maker() as s:
        chat = await chat_record.get_chat(s, user, chat_id)
        if chat is None:
            return None, "chat_gone", False
        if chat.place_id is None:
            return None, "no_computer", False
        return chat.place_id, None, chat.archived_at is not None


async def _still_sees(user: Any, chat_id: str, place_id: uuid.UUID) -> str | None:
    """None while this person may go on watching, else why not."""
    found, refusal, archived = await _screen_of(user, chat_id)
    if refusal is not None:
        return refusal
    if found != place_id:
        return "chat_gone"
    return "chat_archived" if archived else None


def _seen_number(text: str) -> int | None:
    """``{"type": "seen", "n": <int>}``, else None."""
    doc = _client_message(text)
    return doc["n"] if doc is not None and doc["type"] == "seen" else None


def _num(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # an integer too big for a float
        return None
    return value if low <= value <= high else None  # NaN is never inside


def _utf8(text: str) -> bool:
    """False for a lone surrogate: it cannot be written to the place."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _client_message(text: str) -> dict | None:
    """A message of interface A, rebuilt from its known fields: ``seen``,
    ``take``, ``done``, ``mouse``, ``text``, ``key``. Anything else is None,
    dropped here and never guessed."""
    if len(text) > SCREEN_MESSAGE_CHARS:
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    kind = doc.get("type")
    if kind == "seen":
        n = doc.get("n")
        ok = isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 0xFFFFFFFF
        return {"type": "seen", "n": n} if ok else None
    if kind == "take":
        out = {"type": "take"}
        if doc.get("lang") in ("de", "en"):
            out["lang"] = doc["lang"]
        return out
    if kind == "done":
        return {"type": "done"}
    if kind == "mouse":
        what, x, y = doc.get("kind"), _num(doc.get("x"), 0, 1), _num(doc.get("y"), 0, 1)
        if not isinstance(what, str) or what not in ("move", "down", "up", "wheel") or x is None or y is None:
            return None
        out: dict[str, Any] = {"type": "mouse", "kind": what, "x": x, "y": y}
        if what in ("down", "up"):
            button, clicks = doc.get("button", "left"), doc.get("clicks", 1)
            if not isinstance(button, str) or button not in ("left", "middle", "right") or isinstance(clicks, bool) \
                    or not isinstance(clicks, int) or clicks not in (1, 2, 3):
                return None
            out.update(button=button, clicks=clicks)
        elif what == "wheel":
            dx, dy = _num(doc.get("dx", 0), -SCREEN_WHEEL, SCREEN_WHEEL), _num(doc.get("dy", 0), -SCREEN_WHEEL,
                                                                              SCREEN_WHEEL)
            if dx is None or dy is None:
                return None
            out.update(dx=dx, dy=dy)
        return out
    if kind == "text":
        typed = doc.get("text")
        if not isinstance(typed, str) or not 1 <= len(typed) <= SCREEN_TEXT_CHARS or not _utf8(typed):
            return None
        return {"type": "text", "text": typed}
    if kind == "key":
        key, mods = doc.get("key"), doc.get("mods", [])
        if not isinstance(key, str) or not isinstance(mods, list) or not all(isinstance(m, str) for m in mods):
            return None
        combo = (key, tuple(sorted(mods)))
        if combo not in SCREEN_KEY_COMBOS:
            return None
        return {"type": "key", "key": key, "mods": list(combo[1])}
    return None


@router.websocket("/computer/screen")
async def watch_computer_screen(websocket: WebSocket, chat_id: str, ticket: str | None = None) -> None:
    """Watch the screen of this chat's own computer (interface A,
    ``docs/specs/chat-commands.md``). A single-use stream ticket for exactly
    this path; the same right to see as ``…/entries``. Binary frames: 4 bytes
    picture number (big endian) and a JPEG; text frames: ``state`` and
    ``pointer``. The client says ``{"type":"seen","n":…}`` before it gets the
    next picture; nothing else it sends has any effect. Watching never starts
    a computer that is off."""
    user = await websocket_user(websocket, ticket=ticket)
    if user is None:
        await websocket.close(code=WS_CLOSE_UNAUTHENTICATED)
        return
    if not has_role(user, Role.VIEWER):
        await websocket.close(code=WS_CLOSE_FORBIDDEN)
        return
    await websocket.accept()
    place_id, refusal, archived = await _screen_of(user, chat_id)
    if refusal is not None:
        await websocket.close(code=SCREEN_CLOSE[refusal], reason=refusal)
        return
    if archived:  # an archived chat holds no computer that runs
        await websocket.send_text(_ARCHIVED)
        await websocket.close(code=1000)
        return

    from app.services import place_control

    control = place_control.control()
    me = str(user.id)
    may_control = has_role(user, Role.ADMIN)  # who may write in the chat (a viewer may not)
    await control.refresh(place_id)
    await control.line(place_id, me)  # the holder who comes back has control again
    sending = asyncio.Lock()
    said: dict[tuple[str, str], float] = {}

    async def out(doc: dict) -> None:
        async with sending:
            await websocket.send_text(json.dumps(doc))

    async def refuse(op: str, reason: str) -> None:
        reason = reason if reason in _REFUSED else "failed"
        now = asyncio.get_running_loop().time()
        if op == "input" and now - said.get((op, reason), -10.0) < 1.0:
            return  # one a second is enough to say it
        said[(op, reason)] = now
        await out({"type": "refused", "op": op, "reason": reason})

    async with place_screen.hub().watching(place_id) as watcher:
        acts: asyncio.Queue = asyncio.Queue(maxsize=4)

        async def send() -> tuple[int, str | None]:
            while (item := await watcher.next()) is not None:
                if isinstance(item, bytes):
                    async with sending:
                        await websocket.send_bytes(item)
                elif item.get("type") == "state":
                    await out({**item, "control": control.view(place_id, me, item.get("control"))})
                elif item.get("type") == "refused":
                    if control.holds(place_id, me):
                        await refuse("input", item["reason"])
                else:
                    await out(item)
            return _GOING_AWAY, None

        async def receive() -> None:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                text = message.get("text")
                doc = _client_message(text) if text is not None else None
                if doc is None:
                    continue
                if doc["type"] == "seen":
                    watcher.seen(doc["n"])
                elif not may_control:
                    await refuse("input" if doc["type"] not in ("take", "done") else doc["type"], "not_allowed")
                elif doc["type"] in ("take", "done"):
                    if acts.full():
                        await refuse(doc["type"], "too_fast")
                    else:
                        acts.put_nowait(doc)
                elif (reason := control.input(place_id, me, doc)) is not None:
                    await refuse("input", reason)

        async def act() -> None:
            """Take and done, one after the other, beside the pictures."""
            while True:
                doc = await acts.get()
                op = doc["type"]
                try:
                    if op == "take":
                        await control.take(place_id, uuid.UUID(chat_id), me, doc.get("lang"))
                    else:
                        await control.done(place_id, me)
                except place_control.NotTaken as exc:
                    await refuse(op, exc.reason)
                except Exception as exc:  # noqa: BLE001 — said as failed, the socket goes on
                    logger.error("chat_screen_control_failed op=%s error=%s", op, type(exc).__name__)
                    await refuse(op, "failed")

        async def access() -> tuple[int, str]:
            while True:
                await asyncio.sleep(SCREEN_ACCESS_S)
                refusal = await _still_sees(user, chat_id, place_id)
                if refusal is not None:
                    return SCREEN_CLOSE.get(refusal, 1000), refusal
                await control.line(place_id, me)

        tasks = [asyncio.create_task(job()) for job in (send, receive, access, act)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await control.left(place_id, me)  # nothing stays pressed while they are away
        if tasks[1] in done or (tasks[0] in done and tasks[0].exception() is not None):
            return  # the person left, or the socket broke
        ended = tasks[0] if tasks[0] in done else tasks[2]
        if ended.exception() is not None:
            logger.error("chat_screen_failed error=%s", type(ended.exception()).__name__)
            code, reason = 1011, None  # the view asks again
        else:
            code, reason = ended.result()
    try:
        if reason == "chat_archived":
            await websocket.send_text(_ARCHIVED)
        await websocket.close(code=code, reason=reason or "")
    except RuntimeError:  # already closed from the other side
        pass
