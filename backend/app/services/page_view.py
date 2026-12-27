"""Serving an untrusted page with the files next to it, read-only, sandboxed.

The common part of the two routes that show a page an agent wrote as a real
page inside MC's sandboxed frame:

* ``routers/deliverable_view.py`` — a task deliverable's folder;
* ``routers/chat_result_view.py`` — a page in a chat's own files folder
  (``/workspace/files``, ADR-121).

The security boundary is described once, in ``deliverable_view.py``'s module
docstring; both routes keep it. This module only holds the pieces they share,
so the two cannot drift apart:

* the signed path token (HMAC with a key derived from the JWT secret and a
  label of each route, never a JWT; expiry checked here);
* the per-token request budget and the short cache of a checked grant;
* the request path inside the folder (``clean_relpath``) and the ONE open of
  the file (``open_file``: ``fs_service.safe_join`` as the containment check,
  then ``openat`` with ``O_NOFOLLOW`` from ``/`` down to the file, regular
  files only, the bytes from that one handle);
* MC's preview guard in front of every HTML page;
* the headers: the page's CSP (``sandbox allow-scripts`` without
  ``allow-same-origin``, sources limited to the token's folder URL plus
  ``https:``), nosniff, no-referrer, and the strict set on every answer that
  is not a file of the page (``ERROR_HEADERS``, ``view_route_class``);
* one byte range, streamed from the open handle;
* the fallback routes that answer anything else under a view prefix with the
  strict headers (wrong method 405, no file part 404).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import time
import traceback
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

import anyio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Message, Receive, Scope, Send

from app.config import settings
from app.log_redaction import redact_secrets
from app.services import fs_service
from app.services.fs_roots import FsRoot

# ── The token ──────────────────────────────────────────────────────────────
#
# "<prefix>.<claims>.<signature>", both parts base64url without padding. The
# key is HMAC(jwt_secret_key, label): the same secret MC already has, but a
# signature made with it can never pass as a JWT signature (and the claims
# are not a JWT header/payload either). Each route has its own prefix and
# label, so a token of one route never opens the other.

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-.]{1,8192}$")  # a folder path of 1 kB in letters JSON escapes takes about 4 kB


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(label: bytes, body: str) -> str:
    key = hmac.new(settings.jwt_secret_key.encode(), label, hashlib.sha256).digest()
    return b64(hmac.new(key, body.encode(), hashlib.sha256).digest())


def folder_tag(folder: str) -> str:
    """Binds a token to a folder without putting the path into the URL."""
    return b64(hashlib.sha256(folder.encode()).digest()[:16])


def sign_token(prefix: str, label: bytes, claims: dict[str, Any], ttl: int) -> str:
    """A token carrying ``claims`` plus its expiry (``exp``) and a nonce
    (``n``): every mint is a new URL, and so a new request budget, even twice
    in the same second."""
    claims = {**claims, "exp": int(time.time()) + int(ttl), "n": b64(os.urandom(6))}
    body = b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    return f"{prefix}.{body}.{_sign(label, body)}"


def read_token(token: str, prefix: str, label: bytes) -> dict[str, Any] | None:
    """The token's claims (``exp`` an int), or ``None`` when it is malformed,
    not signed by MC for this route, or expired."""
    if not _TOKEN_RE.match(token or ""):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != prefix:
        return None
    _, body, signature = parts
    if not hmac.compare_digest(_sign(label, body), signature):
        return None
    try:
        claims = json.loads(_unb64(body))
        if not isinstance(claims, dict):
            return None
        claims["exp"] = int(claims["exp"])
    except (ValueError, KeyError, TypeError):
        return None
    if time.time() >= claims["exp"]:
        return None
    return claims


# ── Per-token budget and check cache ───────────────────────────────────────
#
# In process (the backend runs one worker). Only correctly signed, unexpired
# tokens get an entry, and entries go with their token.

G = TypeVar("G")


def take_request(budgets: dict[str, list[int]], token: str, expires: int, limit: int) -> bool:
    """One request off this token's budget; False when it is used up."""
    now = time.time()
    if len(budgets) > 256:
        for old in [t for t, (_, exp) in budgets.items() if exp <= now]:
            budgets.pop(old, None)
    entry = budgets.setdefault(token, [limit, expires])
    if entry[0] <= 0:
        return False
    entry[0] -= 1
    return True


def forget_expired_grants(grants: dict[str, tuple[Any, float]], now: float) -> None:
    for old in [t for t, (_, until) in grants.items() if until <= now]:
        grants.pop(old, None)


def checked_grant(grants: dict[str, tuple[G, float]], token: str) -> G | None:
    """The grant checked for this token a moment ago, while it is fresh."""
    hit = grants.get(token)
    if hit is None:
        return None
    grant, until = hit
    if time.time() >= until:
        grants.pop(token, None)
        return None
    return grant


# ── The path and the one open ──────────────────────────────────────────────

NOT_ALLOWED = "Path not allowed"
NOT_FOUND = "File not found"


def clean_relpath(path: str) -> str:
    """The request path inside the folder, or 403/404. ``safe_join`` is the
    containment guard; this only refuses what never belongs in a page URL."""
    if not path or "\x00" in path or "\\" in path or path.startswith("/"):
        raise HTTPException(status_code=403, detail=NOT_ALLOWED)
    parts = path.split("/")
    if any(p in ("..", ".") for p in parts):
        raise HTTPException(status_code=403, detail=NOT_ALLOWED)
    if any(p.startswith(".") for p in parts if p):
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return path


# Every step of the walk: a directory, never followed if it is a symlink
# (Linux answers ENOTDIR, macOS ELOOP). O_PATH where it exists (Linux, the
# container): it needs only search permission on a folder, like a lookup by
# name, not read permission.
_DIR_FLAGS = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
# The file: never followed; O_NONBLOCK so a FIFO cannot hang the open (it
# is refused right after, by fstat).
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def _folder_root(real: Path) -> FsRoot:
    return FsRoot(
        key="page-view",
        label="",
        icon="",
        subpath="",
        native_open=False,
        sensitive=False,
        container_override=str(real),
    )


def _check_contained(real: Path, rel: str) -> None:
    """ADR-040's containment guard: the resolved path stays in the folder
    (403). Only a check — nothing is read through what it returns."""
    try:
        fs_service.safe_join(_folder_root(real), rel)
    except fs_service.FsAccessError:
        raise HTTPException(status_code=403, detail=NOT_ALLOWED) from None
    except (OSError, RuntimeError, ValueError):  # a symlink loop, a vanished folder
        raise HTTPException(status_code=403, detail=NOT_ALLOWED) from None


def _refusal(dir_fd: int, name: str, exc: OSError) -> HTTPException:
    """403 for a symlink (or anything unexpected), 404 for a name that is not
    there or not what the path needs. Only picks the status code — nothing
    is read through this lookup."""
    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
        try:
            if stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                return HTTPException(status_code=403, detail=NOT_ALLOWED)
        except OSError:
            pass
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return HTTPException(status_code=404, detail=NOT_FOUND)
    return HTTPException(status_code=403, detail=NOT_ALLOWED)


def open_in_folder(real: Path, rel: str) -> tuple[BinaryIO, int]:
    """Open ``real/rel`` ONCE for reading and return it with its size.

    The walk starts at ``/`` and opens every folder on the way relative to
    the one before (``dir_fd``) with ``O_NOFOLLOW``, the file too. A symlink
    anywhere — in the folder, or swapped into the path after a check — makes
    the open fail instead of being followed, so what is opened is exactly
    the file at that path, and the caller serves the bytes from this handle
    (no second lookup by name). 403 for a symlink, 404 for a missing name
    or anything but a regular file. ``rel`` is already clean
    (``clean_relpath``: no ``..``, ``.``, hidden or empty parts)."""
    steps = [*real.parts[1:], *rel.split("/")[:-1]]
    name = rel.split("/")[-1]
    fd = os.open("/", _DIR_FLAGS)
    try:
        for step in steps:
            try:
                nxt = os.open(step, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise _refusal(fd, step, exc) from None
            os.close(fd)
            fd = nxt
        try:
            file_fd = os.open(name, _FILE_FLAGS, dir_fd=fd)
        except OSError as exc:
            raise _refusal(fd, name, exc) from None
    finally:
        os.close(fd)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        return os.fdopen(file_fd, "rb", buffering=0), st.st_size
    except BaseException:
        os.close(file_fd)
        raise


async def open_file(real: Path, rel: str) -> tuple[BinaryIO, int]:
    """``_check_contained`` + ``open_in_folder`` off the event loop. Every
    filesystem surprise is a refusal, never a 500."""

    def work() -> tuple[BinaryIO, int]:
        _check_contained(real, rel)
        try:
            return open_in_folder(real, rel)
        except HTTPException:
            raise
        except (OSError, ValueError):
            raise HTTPException(status_code=403, detail=NOT_ALLOWED) from None

    return await anyio.to_thread.run_sync(work)


# ── The preview guard ──────────────────────────────────────────────────────

# One script for both ways a page is previewed: the frontend keeps a copy in
# components/task/previewGuard.ts, and a vitest test keeps the two equal.
PREVIEW_GUARD_SCRIPT = (Path(__file__).parent.parent / "routers" / "preview_guard.js").read_text(encoding="utf-8")
_GUARD_TAG = ("<script>" + PREVIEW_GUARD_SCRIPT + "</script>").encode()

# Pages up to this size get the guard (read whole into memory); larger ones
# are served unchanged, streamed. An agent's page is a few KB.
HTML_GUARD_MAX_BYTES = 4 * 1024 * 1024
HTML_SUFFIXES = frozenset({".html", ".htm"})

_BOM = b"\xef\xbb\xbf"
_SPACE = b" \t\n\r\f"
_CHUNK = 64 * 1024


def guard_insert_at(page: bytes) -> int:
    """Where the guard goes into a served page: right after a doctype that
    only a BOM, whitespace and comments come before (a script in front of
    the doctype would put the page into quirks mode), otherwise at the start
    (after a BOM) — a page without a leading doctype is in quirks mode
    anyway. A forward-only scan: each step moves on, so it stays linear on
    any input."""
    start = len(_BOM) if page.startswith(_BOM) else 0
    i, n = start, len(page)
    while True:
        while i < n and page[i] in _SPACE:
            i += 1
        if page.startswith(b"<!--", i):
            if page.startswith(b">", i + 4):  # <!--> : an abrupt empty comment
                i += 5
                continue
            if page.startswith(b"->", i + 4):  # <!--->
                i += 6
                continue
            end = page.find(b"-->", i + 4)
            if end == -1:
                return start
            i = end + 3
            continue
        if page[i:i + 9].lower() == b"<!doctype":
            end = page.find(b">", i + 9)
            return start if end == -1 else end + 1
        if page.startswith(b"<?", i) or page.startswith(b"<!", i):  # a bogus comment up to ">"
            end = page.find(b">", i + 2)
            if end == -1:
                return start
            i = end + 1
            continue
        return start


def guarded_page(page: bytes) -> bytes:
    at = guard_insert_at(page)
    return page[:at] + _GUARD_TAG + page[at:]


def read_all(handle: BinaryIO, size: int) -> bytes:
    """The whole OPEN file (``os.pread`` on its descriptor, like
    ``read_from``); closes the handle."""
    try:
        fd, parts, offset = handle.fileno(), [], 0
        while offset < size:
            chunk = os.pread(fd, min(_CHUNK, size - offset), offset)
            if not chunk:
                break
            parts.append(chunk)
            offset += len(chunk)
        return b"".join(parts)
    finally:
        handle.close()


# ── Response headers ───────────────────────────────────────────────────────

_HOST_RE = re.compile(r"^(?:[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")


def request_hosts(request: Request) -> list[str]:
    """The host(s) the browser used for this URL: ``Host``, and the original
    host when a dev proxy (Next rewrites) forwards it. Only well-formed
    values — they end up in a response header."""
    hosts: list[str] = []
    for raw in (request.headers.get("host"), request.headers.get("x-forwarded-host")):
        value = (raw or "").split(",")[0].strip()
        if value and _HOST_RE.match(value) and value not in hosts:
            hosts.append(value)
    return hosts


def page_csp(request: Request, folder_path: str) -> str:
    """The page's CSP: the sandbox, plus sources limited to the token's
    folder (``folder_path``: ``<view prefix>/<token>/``) and https:/data:/
    blob: like the srcdoc preview, for CDN libraries and fonts. No
    fetch/XHR, no forms, framed only by MC."""
    folder = " ".join(
        f"{scheme}://{host}{folder_path}"
        for host in request_hosts(request)
        for scheme in ("http", "https")
    )
    return "; ".join([
        "sandbox allow-scripts",
        "default-src 'none'",
        f"script-src {folder} 'unsafe-inline' 'unsafe-eval' https: data: blob:",
        f"style-src {folder} 'unsafe-inline' https: data:",
        f"img-src {folder} https: data: blob:",
        f"font-src {folder} https: data:",
        f"media-src {folder} https: data: blob:",
        f"frame-src {folder} https:",
        "connect-src 'none'",
        "form-action 'none'",
        f"base-uri {folder}".rstrip(),
        "frame-ancestors 'self'",
    ])


def page_headers(csp: str, expires: int, ttl: int) -> dict[str, str]:
    max_age = max(1, min(ttl, expires - int(time.time())))
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        # The URL is unique per mint: the operator's browser may keep a file
        # while the token lives, never a shared cache.
        "Cache-Control": f"private, max-age={max_age}",
        # Opaque-origin CORS requests (module scripts, crossorigin CSS,
        # fonts) carry Origin: null. The path token is the capability.
        "Access-Control-Allow-Origin": "*",
    }


# What every answer that is not a file of the page carries: an error page
# never runs a script, never sends a Referer, is never stored (a 404 can be a
# 200 a second later, a 403 must not outlive its reason). frame-ancestors as
# on the files, so an error inside the preview frame shows instead of being
# blocked by a TLS proxy's X-Frame-Options.
ERROR_HEADERS: dict[str, str] = {
    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def guard_start(message: Message) -> None:
    """Make an ``http.response.start`` safe to show: a file answer (200/206
    with its folder CSP) keeps its headers, everything else gets
    ``ERROR_HEADERS`` — also a 2xx that somehow lacks a CSP (fail closed)."""
    headers = MutableHeaders(scope=message)
    if message["status"] in (200, 206) and "content-security-policy" in headers:
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("Referrer-Policy", "no-referrer")
        return
    for key, value in ERROR_HEADERS.items():
        headers[key] = value
    # An error answer is no CORS resource of the page, and repeats no URL.
    for key in ("access-control-allow-origin", "location"):
        if key in headers:
            del headers[key]


def view_route_class(logger: logging.Logger, what: str) -> type[APIRoute]:
    """A route class whose every answer passes ``guard_start`` — the
    endpoint's files and HTTPExceptions, the 405 Starlette raises for a wrong
    method (outside the endpoint), and an unexpected error (logged as
    ``"<what> failed"``, answered with 500 and the strict headers instead of
    the bare error page)."""

    class ViewRoute(APIRoute):
        async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
            started = False

            async def guarded_send(message: Message) -> None:
                nonlocal started
                if message["type"] == "http.response.start":
                    started = True
                    guard_start(message)
                await send(message)

            try:
                await super().handle(scope, receive, guarded_send)
            except StarletteHTTPException as exc:
                if started:
                    raise
                await JSONResponse(
                    {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
                )(scope, receive, guarded_send)
            except Exception as exc:
                if started:
                    raise
                # The traceback, redacted here: the path (and so an error
                # message) carries the token, and the log filter only sees
                # the message, never exc_info.
                trace = "".join(traceback.format_exception(exc))
                logger.error("%s failed\n%s", what, redact_secrets(trace))
                await JSONResponse({"detail": "Internal Server Error"}, status_code=500)(
                    scope, receive, guarded_send
                )

    return ViewRoute


# ── One byte range, from the open handle ───────────────────────────────────

# At most 18 digits per number: more than any file size (10^18 bytes), and
# int() never sees a number it refuses (Python stops at 4300 digits with a
# ValueError, which would be a 500). A longer number does not match, so the
# range is ignored like any other malformed one.
_RANGE_RE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})")


def byte_range(request: Request, size: int) -> tuple[int, int] | None:
    """The one byte range to serve, as (first, last), or ``None`` for the
    whole file. A malformed range, another unit, several ranges, a number
    longer than 18 digits or an ``If-Range`` (this route sends no validator)
    are ignored — RFC 9110 allows that, and media players only ever ask for
    one range. 416 when the range lies past the end."""
    spec = (request.headers.get("range") or "").replace(" ", "")
    if not spec or "if-range" in request.headers:
        return None
    m = _RANGE_RE.fullmatch(spec)
    if not m or m.group(1) == m.group(2) == "":
        return None
    unsatisfiable = HTTPException(
        status_code=416, detail="Range not satisfiable", headers={"Content-Range": f"bytes */{size}"}
    )
    if m.group(1) == "":  # suffix: the last n bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            raise unsatisfiable
        return max(0, size - n), size - 1
    first = int(m.group(1))
    last = int(m.group(2)) if m.group(2) else size - 1
    if m.group(2) and last < first:
        return None  # invalid: ignored
    if first >= size:
        raise unsatisfiable
    return first, min(last, size - 1)


async def read_from(handle: BinaryIO, offset: int, length: int) -> AsyncIterator[bytes]:
    """The bytes of the OPEN file (``os.pread`` on its descriptor — never a
    second open by name); the handle is closed when the answer ends or the
    client goes away."""
    try:
        fd = handle.fileno()
        while length > 0:
            chunk = await anyio.to_thread.run_sync(os.pread, fd, min(_CHUNK, length), offset)
            if not chunk:
                break
            offset += len(chunk)
            length -= len(chunk)
            yield chunk
    finally:
        handle.close()


def file_response(
    request: Request, handle: BinaryIO, size: int, media_type: str, headers: dict[str, str]
) -> StreamingResponse:
    try:
        span = byte_range(request, size)
    except HTTPException:
        handle.close()
        raise
    headers = {**headers, "Accept-Ranges": "bytes"}
    if span is None:
        first, length, status = 0, size, 200
    else:
        first, last = span
        length, status = last - first + 1, 206
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
    headers["Content-Length"] = str(length)
    return StreamingResponse(
        read_from(handle, first, length), status_code=status, media_type=media_type, headers=headers
    )


# ── Everything else under a view prefix ────────────────────────────────────

_FALLBACK_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


async def _view_not_found(request: Request):
    rest = request.path_params.get("rest", "")
    if request.method != "GET" and "/" in rest:
        raise HTTPException(status_code=405, detail="Method Not Allowed", headers={"Allow": "GET"})
    raise HTTPException(status_code=404, detail="Not Found")


def add_fallback_routes(view_router: APIRouter, prefix: str) -> None:
    """Anything else under ``prefix`` is answered here, with the strict
    headers, instead of by the app's bare 404/405 or a slash redirect that
    would repeat the URL: another method on a file URL (405, GET only), and a
    path without a token or without a file part (404). Call it after the file
    route is registered, so a GET of a file never gets here."""
    view_router.add_api_route(prefix, _view_not_found, methods=_FALLBACK_METHODS, include_in_schema=False)
    view_router.add_api_route(
        prefix + "/{rest:path}", _view_not_found, methods=_FALLBACK_METHODS, include_in_schema=False
    )

