"""Multi-file HTML deliverables, served as a real page inside a sandbox.

The task detail shows an HTML deliverable as the rendered page in an
``<iframe sandbox="allow-scripts">`` (frontend ``HtmlPreview``). A single-file
page goes in as ``srcdoc``. A page that links its own files (``style.css``,
``logo.png``, ``app.js``, ``about.html``) cannot work that way — a ``srcdoc``
frame has no folder to resolve them against, and an iframe cannot send the
operator's Bearer header to the file endpoint. So:

1. ``POST …/deliverables/{id}/view-url`` (operator auth, like the file
   download) mints a signed URL for the deliverable's FOLDER:
   ``/api/v1/deliverable-view/<token>/<page>.html``.
2. ``GET /api/v1/deliverable-view/<token>/<path>`` serves files from that
   folder only. The token is in the PATH on purpose: relative links in the
   page resolve to siblings under the same token.

Security boundary — the page is untrusted, model-written content, and the
token is readable by it (it is in the page's own URL):

* **The token opens one folder, read-only, for at most 10 minutes.** It is
  HMAC-signed with a key derived from the JWT secret (domain-separated, and
  not a JWT: no session decoder anywhere accepts it), bound to the operator
  (their ``token_version`` — logging out kills it, within
  ``GRANT_CACHE_SECONDS``), the task, the deliverable and the folder. GET
  only.
* **The folder is the task's own:** the deliverable's stored path must lie in
  the task's deliverable area (``deliverable_paths.accepted_path_prefixes``),
  the task's folder on disk must be a real folder inside a deliverables
  mount (no symlink to another task or out of the mount), and the served
  folder must stay inside it (realpath). A request passes
  ``fs_service.safe_join`` (ADR-040's one containment guard) and is then
  **opened once**: from ``/`` down to the file, every step is an
  ``openat`` with ``O_NOFOLLOW`` on the folder opened before it, and the
  bytes come from that one open handle (``page_view.open_in_folder``). So a symlink
  anywhere on the way is refused — also one swapped in between the check
  and the read (time-of-check to time-of-use) — and the folder view serves
  no symlinks at all. Only regular files are served (no FIFO, no device).
  ``..`` and hidden names (``.env``, ``.git``) are refused by name. A
  folder that changes under a cached check is a 403, never a 500.
  **Known limit — hard links are not detected.** A hard link is not a
  link one could see; it IS the file. So one inside the folder that names
  a file elsewhere on the same filesystem is served. Accepted: only
  someone who writes into this folder can make one, the target must sit on
  the same filesystem (from inside a container: on the same mount), and on
  Linux with ``fs.protected_hardlinks`` (the usual default) they must own
  the target or be allowed to read and write it — so that writer could
  have copied those bytes into the deliverable anyway. Refusing
  ``st_nlink > 1`` would also refuse every ordinary file that merely has a
  second name.
* **Every answer carries the sandbox as a header**, so the page runs in an
  opaque origin even when the URL is opened as its own tab: CSP
  ``sandbox allow-scripts`` (no ``allow-same-origin``), ``nosniff``,
  ``no-referrer``. Errors (403, 404, 405, 416, 429, a path without a
  token) get the strict set: ``sandbox; default-src 'none'``, nosniff,
  no-referrer, ``no-store`` (``page_view.view_route_class``). Two answers on this path come
  from middleware ahead of the router and carry only Caddy's headers: a
  CORS preflight (``OPTIONS`` with ``Access-Control-Request-Method``) and
  slowapi's per-IP 429 — both fixed text, no input echoed. Its sources are
  the token's folder URL plus ``https:``
  (CDN libraries and fonts, as in the srcdoc preview) — not ``'self'``:
  ``'self'`` would be all of MC (and WebKit does not match ``'self'`` inside
  a sandboxed page at all, measured 2026-10-21). Over plain http that keeps
  the page away from every other MC URL. Over https it does NOT: ``https:``
  covers MC's own origin. What keeps the page from acting as the operator
  there is the auth layer — the session cookie is no credential for a
  cross-site subrequest (``auth._cookie_allowed``), and the page cannot
  send a header. ``frame-ancestors 'self'``: only MC may frame it (it also
  wins over the ``X-Frame-Options: DENY`` a TLS proxy may add).
* **CORS:** ``Access-Control-Allow-Origin: *``. Module scripts,
  ``<link crossorigin>`` and fonts of an opaque-origin page are CORS
  requests with ``Origin: null`` and would be dropped otherwise. The token
  in the path is the capability; no credential is involved.
* **A page that floods runs out of its own requests:** at most
  ``VIEW_MAX_REQUESTS`` per token (then 429), and the DB/folder checks are
  reused for ``GRANT_CACHE_SECONDS`` instead of three DB reads per file.
  Answers may be cached privately while the token lives (the URL is unique
  per mint). MC's per-IP limit counts per path, so the flood never reaches
  the UI's routes.
* **No cookies:** this endpoint never reads one and never sets one.
* **Every HTML page starts with MC's preview guard** (``preview_guard.js``,
  the same script the srcdoc preview puts in its guard head): in-memory
  stand-ins for ``localStorage``, ``sessionStorage`` and ``document.cookie``
  (reading them throws a SecurityError in the opaque origin, which killed
  pages that keep a high score), and one fixed "page-error" message to MC
  when the page still throws. It goes after a leading doctype, so the page
  keeps standards mode; the sandbox and CSP stay as they are. A page asked
  for in byte ranges gets the whole guarded page; a page larger than
  ``HTML_GUARD_MAX_BYTES`` is served unchanged.

The pieces this route shares with the chat result view
(``routers/chat_result_view.py``) — token signing, the one open of a file,
the preview guard, the headers, byte ranges — live in
``services/page_view.py``; this boundary holds for both.
"""

from __future__ import annotations

import hmac
import logging
import mimetypes
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_user
from app.database import get_session, release_session
from app.services import fs_service, page_view
from app.services.deliverable_paths import accepted_path_prefixes

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["deliverable-view"])

VIEW_PATH = "/api/v1/deliverable-view"

# How long a minted view URL works. The frame loads the page and its files
# right away; a fresh URL is minted every time a preview opens.
VIEW_TTL_SECONDS = 600

# How many requests one view URL may make. A landing page with its CSS,
# images, scripts and a handful of sub-pages needs tens; a page in a loop
# (`new Image().src = 'a.png?' + n`) stops here (429) instead of keeping MC
# busy. Reopening the preview mints a new URL with a new budget.
VIEW_MAX_REQUESTS = 600

# How long a checked token's folder is reused before the user/deliverable/
# folder checks hit the DB again. Logging out or moving the deliverable
# takes effect within this window.
GRANT_CACHE_SECONDS = 10

# Per-token state, in process (the backend runs one worker). Only correctly
# signed, unexpired tokens get an entry, and entries go with their token.
_budgets: dict[str, list[int]] = {}  # token -> [requests left, token expiry]
_grants: dict[str, tuple["_Folder", float]] = {}  # token -> (folder, checked until)

# The backend's deliverable mounts (container paths, see docker-compose.yml
# and fs_service.resolve_deliverable). A folder is only served from strictly
# inside one of them.
ZONE_ROOTS: tuple[str, ...] = ("/deliverables", "/shared-deliverables", "/shared-mcp")

_HTML_SUFFIXES = page_view.HTML_SUFFIXES

# ── The token ──────────────────────────────────────────────────────────────
#
# "dv1.<claims>.<signature>" (``page_view.sign_token``), signed with a key of
# its own label: never a JWT, and never a token of the chat result view.

_TOKEN_PREFIX = "dv1"
_KEY_LABEL = b"mc/deliverable-view/v1"

_folder_tag = page_view.folder_tag


@dataclass(frozen=True)
class ViewClaims:
    user_id: uuid.UUID
    token_version: int
    task_id: uuid.UUID
    deliverable_id: uuid.UUID
    folder_tag: str
    expires: int


def mint_view_token(
    *,
    user_id: uuid.UUID,
    token_version: int,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    folder: str,
    ttl: int = VIEW_TTL_SECONDS,
) -> str:
    claims = {
        "u": str(user_id),
        "tv": int(token_version),
        "t": str(task_id),
        "d": str(deliverable_id),
        "f": _folder_tag(folder),
    }
    return page_view.sign_token(_TOKEN_PREFIX, _KEY_LABEL, claims, ttl)


def read_view_token(token: str) -> ViewClaims | None:
    """The token's claims, or ``None`` when it is malformed, not signed by
    MC, or expired."""
    claims = page_view.read_token(token, _TOKEN_PREFIX, _KEY_LABEL)
    if claims is None:
        return None
    try:
        return ViewClaims(
            user_id=uuid.UUID(claims["u"]),
            token_version=int(claims["tv"]),
            task_id=uuid.UUID(claims["t"]),
            deliverable_id=uuid.UUID(claims["d"]),
            folder_tag=str(claims["f"]),
            expires=claims["exp"],
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


# ── The folder ─────────────────────────────────────────────────────────────


class _NoFolderView(Exception):
    """This deliverable has no folder that may be served."""


@dataclass(frozen=True)
class _Folder:
    logical: str  # the stored-path form, what the token is bound to
    real: Path  # realpath on disk, strictly inside a deliverables mount
    entry: str | None  # the page itself, for a single-file deliverable

async def _view_folder(deliverable, session: AsyncSession) -> _Folder:
    """The folder a view URL of ``deliverable`` may serve from.

    A folder deliverable serves its own root; a file deliverable serves the
    folder it sits in — but only inside the task's deliverable area, never
    a legacy/back-end path whose parent could be any host folder.
    """
    stored = deliverable.path or ""
    if not stored or stored.startswith(("http://", "https://")) or "\x00" in stored:
        raise _NoFolderView("no local path")
    if ".." in stored.split("/"):
        raise _NoFolderView("path with ..")

    resolved = await fs_service.resolve_deliverable(deliverable, session, target="container")
    if not resolved:
        raise _NoFolderView("unresolvable")
    normalized = os.path.normpath(stored)
    if os.path.isdir(resolved):
        logical, on_disk, entry = normalized, resolved, None
    elif os.path.isfile(resolved):
        logical, on_disk = os.path.dirname(normalized), os.path.dirname(resolved)
        entry = os.path.basename(resolved)
    else:
        raise _NoFolderView("not on disk")

    prefixes = accepted_path_prefixes(deliverable.task_id)
    task_prefix = next((p for p in prefixes if (logical + "/").startswith(p)), None)
    if task_prefix is None:
        raise _NoFolderView("outside the task's deliverable area")

    zone = next((z for z in ZONE_ROOTS if resolved.startswith(z.rstrip("/") + "/")), None)
    if zone is None:
        raise _NoFolderView("outside the deliverable mounts")
    zone = zone.rstrip("/")
    zone_real = Path(zone).resolve()

    # The task's own folder, through the same resolver (slug layout
    # included), taken as its NAME under the real mount — never resolved: a
    # task folder that is a symlink (to another task's folder, or out of the
    # mount) would otherwise vouch for wherever it points. The served
    # folder's realpath must lie inside that name.
    task_root = await fs_service.resolve_deliverable(
        SimpleNamespace(path=task_prefix.rstrip("/"), agent_id=getattr(deliverable, "agent_id", None)),
        session,
        target="container",
    )
    if not task_root or not task_root.startswith(zone + "/"):
        raise _NoFolderView("task folder outside the deliverable mount")
    task_dir = zone_real / os.path.relpath(os.path.normpath(task_root), zone)
    real = Path(on_disk).resolve()
    if not real.is_relative_to(task_dir):
        raise _NoFolderView("folder points out of the task's folder")
    return _Folder(logical=logical, real=real, entry=entry)


_clean_relpath = page_view.clean_relpath


async def _open_file(folder: _Folder, rel: str) -> tuple[BinaryIO, int]:
    """``rel`` in the folder, checked and opened once (``page_view.open_file``):
    403 for a symlink anywhere, 404 for a missing name or anything but a
    regular file."""
    return await page_view.open_file(folder.real, rel)


# ── Per-token budget and check cache ───────────────────────────────────────


def _take_request(token: str, claims: ViewClaims) -> bool:
    """One request off this token's budget; False when it is used up."""
    if len(_budgets) > 256:
        page_view.forget_expired_grants(_grants, time.time())
    return page_view.take_request(_budgets, token, claims.expires, VIEW_MAX_REQUESTS)


def _checked_folder(token: str) -> _Folder | None:
    return page_view.checked_grant(_grants, token)


# ── The preview guard ──────────────────────────────────────────────────────

PREVIEW_GUARD_SCRIPT = page_view.PREVIEW_GUARD_SCRIPT
guard_insert_at = page_view.guard_insert_at

# Pages up to this size get the guard (read whole into memory); larger ones
# are served unchanged, streamed. An agent's page is a few KB.
HTML_GUARD_MAX_BYTES = page_view.HTML_GUARD_MAX_BYTES


# ── Response headers ───────────────────────────────────────────────────────


def view_csp(request: Request, token: str) -> str:
    """The page's CSP (``page_view.page_csp``) for this token's folder URL."""
    return page_view.page_csp(request, f"{VIEW_PATH}/{token}/")


def _view_headers(request: Request, token: str, claims: ViewClaims) -> dict[str, str]:
    return page_view.page_headers(view_csp(request, token), claims.expires, VIEW_TTL_SECONDS)


ERROR_HEADERS = page_view.ERROR_HEADERS
_ViewRoute = page_view.view_route_class(logger, "deliverable view")
_byte_range = page_view.byte_range
_file_response = page_view.file_response

# The page's own URLs: every answer passes ``page_view.guard_start``. Joined
# into ``router`` at the end of the module (the route class carries over).
view_router = APIRouter(route_class=_ViewRoute)


# ── Endpoints ──────────────────────────────────────────────────────────────


class ViewUrlBody(BaseModel):
    # A page inside a folder deliverable (relative to its root). Not used for
    # a single-file deliverable.
    subpath: str | None = None


@router.post("/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/view-url")
async def mint_deliverable_view_url(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    body: ViewUrlBody,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """A short-lived URL that shows an HTML deliverable with the files of its
    folder (CSS, images, scripts, other pages) — for the sandboxed preview
    frame. Same auth as the deliverable download; the URL itself opens only
    that folder, read-only, for ``expires_in`` seconds."""
    from app.models.deliverable import TaskDeliverable
    from app.models.task import Task

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if not deliverable or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    try:
        folder = await _view_folder(deliverable, session)
    except (_NoFolderView, OSError, RuntimeError, ValueError) as exc:
        logger.info("deliverable view refused for %s: %s", deliverable_id, exc)
        raise HTTPException(status_code=404, detail="No page view for this deliverable") from None

    if folder.entry is not None:
        if body.subpath:
            raise HTTPException(status_code=400, detail="A single-file deliverable has no subpath")
        page = folder.entry
    else:
        if not body.subpath:
            raise HTTPException(status_code=400, detail="Which page of the folder? (subpath)")
        try:
            page = _clean_relpath(body.subpath)
        except HTTPException:
            raise HTTPException(status_code=400, detail="Invalid subpath") from None
    if Path(page).suffix.lower() not in _HTML_SUFFIXES:
        raise HTTPException(status_code=400, detail="Only HTML pages have a page view")
    # The page must be what the view will serve: opened the same way (no
    # symlink on the way, a regular file), then closed again.
    try:
        handle, _ = await _open_file(folder, _clean_relpath(page))
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="Page not found") from None
        if folder.entry is not None:  # the deliverable's own file is a symlink
            raise HTTPException(status_code=404, detail="No page view for this deliverable") from None
        raise HTTPException(status_code=400, detail="Invalid subpath") from None
    handle.close()

    token = mint_view_token(
        user_id=current_user.id,
        token_version=getattr(current_user, "token_version", 0) or 0,
        task_id=task_id,
        deliverable_id=deliverable_id,
        folder=folder.logical,
    )
    return {
        "url": f"{VIEW_PATH}/{token}/{quote(page, safe='/')}",
        "expires_in": VIEW_TTL_SECONDS,
    }


@view_router.get("/deliverable-view/{token}/{file_path:path}")
async def serve_deliverable_view(
    token: str,
    file_path: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """One file of a deliverable folder, for the sandboxed page view.

    Auth is the signed token in the path — never a cookie, never a header
    (an iframe can send neither). See the module docstring."""
    from app.models.deliverable import TaskDeliverable
    from app.models.user import User

    denied = HTTPException(status_code=403, detail="View link invalid or expired")
    claims = read_view_token(token)
    if claims is None:
        raise denied
    if not _take_request(token, claims):
        raise HTTPException(status_code=429, detail="This page asked for too many files")

    folder = _checked_folder(token)
    if folder is None:
        user = await session.get(User, claims.user_id)
        if not user or not user.is_active or user.token_version != claims.token_version:
            raise denied
        deliverable = await session.get(TaskDeliverable, claims.deliverable_id)
        if not deliverable or deliverable.task_id != claims.task_id:
            raise denied
        try:
            folder = await _view_folder(deliverable, session)
        except (_NoFolderView, OSError, RuntimeError, ValueError):
            raise denied from None
        if not hmac.compare_digest(_folder_tag(folder.logical), claims.folder_tag):
            raise denied
        _grants[token] = (folder, time.time() + GRANT_CACHE_SECONDS)
        # All DB work is done; a large file must not pin a pool connection.
        await release_session(session, route=VIEW_PATH)

    rel = _clean_relpath(file_path)
    handle, size = await _open_file(folder, rel)
    media_type = mimetypes.guess_type(rel.rsplit("/", 1)[-1])[0] or "application/octet-stream"
    headers = _view_headers(request, token, claims)
    if media_type == "text/html" and size <= HTML_GUARD_MAX_BYTES:
        # The page with the preview guard in front (module docstring). The
        # guard shifts every byte, so a range request gets the whole page.
        page = await anyio.to_thread.run_sync(page_view.read_all, handle, size)
        return Response(page_view.guarded_page(page), media_type=media_type, headers=headers)
    return _file_response(request, handle, size, media_type, headers)


# Anything else under the view prefix is answered with the strict headers
# (``page_view.add_fallback_routes``): another method on a file URL (405, GET
# only), a path without a token or without a file part (404). Registered
# after the file route, so a GET of a file never gets there.
page_view.add_fallback_routes(view_router, "/deliverable-view")
router.include_router(view_router)
