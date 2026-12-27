"""A page an agent made in a chat's own files folder, shown as a real page.

The agent of a chat with a computer of its own (ADR-121) writes its results
to ``/workspace/files`` — on disk ``<place_root>/<place>/files``, which
outlives the computer. An HTML page there links its own ``style.css``,
``chart.png``, ``app.js``; the chat's result view shows it in MC's sandboxed
frame (frontend ``ResultView``). An iframe cannot send the operator's Bearer
header, so, exactly like a task deliverable (``routers/deliverable_view.py``,
whose module docstring is the security boundary this route keeps):

1. ``POST /api/v1/chat-record/chats/{chat}/computer/view-url`` with
   ``{"path": "site/index.html"}`` — the same right as reading the chat's
   files (``chat_computer._seeing``: any viewer who may see the chat, archived
   too, while it has a computer) — mints a signed URL of the page's FOLDER:
   ``/api/v1/chat-view/<token>/index.html``.
2. ``GET /api/v1/chat-view/<token>/<path>`` serves files of that folder only.
   The token is in the path, so relative links in the page resolve to
   siblings under the same token; ``../`` out of the folder is refused.

What differs from the deliverable route, and why it is no weaker:

* **Who:** the token is bound to the person (``token_version``: logging out
  ends it within ``GRANT_CACHE_SECONDS``), the chat, its place and the page's
  folder inside the files folder. While the URL lives, the server asks again
  every ``GRANT_CACHE_SECONDS`` whether that person still may see that chat
  (``chat_record.get_chat`` — the same check ``_seeing`` makes) and whether
  the chat still has that place; a person who lost the chat, or whose chat
  was given another computer, gets 403.
* **Where:** the folder is ``<place_root resolved>/<place>/files/<folder>``.
  Only the place root, which MC chose, is resolved; every part below it —
  the place's folder, ``files``, the page's folder and the file — is opened
  with ``O_NOFOLLOW`` (``page_view.open_file``), so a link the agent put
  anywhere in its folder is refused, never followed. Hidden names, ``..``,
  FIFOs, devices: refused as on the deliverable route.
* **Never the computer:** reading is disk only. Nothing here starts, wakes or
  enters the container, so the page shows while the computer sleeps.
* **Its own key:** ``cv1`` tokens are signed with a label of their own; a
  deliverable token never opens a chat folder and the other way round.

Everything else — the CSP sandbox header on every file (``sandbox
allow-scripts``, no ``allow-same-origin``), nosniff, no-referrer, the strict
headers on every error, MC's preview guard in front of every page, the
request budget, one byte range, GET only — is ``services/page_view.py``,
shared with the deliverable route.
"""

from __future__ import annotations

import logging
import mimetypes
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, StrictStr
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, has_role, require_user
from app.database import get_session, release_session
from app.routers.chat_commands import _CodedRoute, _no
from app.routers.chat_computer import _seeing
from app.services import chat_record, page_view, places

logger = logging.getLogger(__name__)

VIEW_PREFIX = "/chat-view"
VIEW_PATH = "/api/v1" + VIEW_PREFIX

#: How long a minted URL works; the view mints a new one every time it opens.
VIEW_TTL_SECONDS = 600
#: Requests one URL may make (a page in a loop stops here with 429).
VIEW_MAX_REQUESTS = 600
#: How long a checked grant is reused before the person and the chat are
#: looked up again: logging out or losing the chat takes effect within it.
GRANT_CACHE_SECONDS = 10

_TOKEN_PREFIX = "cv1"
_KEY_LABEL = b"mc/chat-result-view/v1"

_budgets: dict[str, list[int]] = {}  # token -> [requests left, token expiry]
_grants: dict[str, tuple[Path, float]] = {}  # token -> (folder on disk, checked until)


@dataclass(frozen=True)
class ViewClaims:
    user_id: uuid.UUID
    token_version: int
    chat_id: uuid.UUID
    place_id: uuid.UUID
    folder: str  # the page's folder below the files folder, "" for the folder itself
    expires: int


def mint_view_token(
    *,
    user_id: uuid.UUID,
    token_version: int,
    chat_id: uuid.UUID,
    place_id: uuid.UUID,
    folder: str,
    ttl: int = VIEW_TTL_SECONDS,
) -> str:
    claims = {"u": str(user_id), "tv": int(token_version), "c": str(chat_id), "p": str(place_id), "d": folder}
    return page_view.sign_token(_TOKEN_PREFIX, _KEY_LABEL, claims, ttl)


def read_view_token(token: str) -> ViewClaims | None:
    """The claims of a valid, unexpired chat view token, else ``None``."""
    claims = page_view.read_token(token, _TOKEN_PREFIX, _KEY_LABEL)
    if claims is None:
        return None
    try:
        folder = claims["d"]
        if not isinstance(folder, str):
            return None
        return ViewClaims(
            user_id=uuid.UUID(claims["u"]),
            token_version=int(claims["tv"]),
            chat_id=uuid.UUID(claims["c"]),
            place_id=uuid.UUID(claims["p"]),
            folder=folder,
            expires=claims["exp"],
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _folder_on_disk(place_id: uuid.UUID, folder: str) -> Path:
    """The page's folder: below the resolved place root, every further part
    by its name (the walk opens each one without following a link)."""
    files = places.place_root().resolve() / str(place_id) / "files"
    return files.joinpath(*folder.split("/")) if folder else files


# ── Minting ────────────────────────────────────────────────────────────────

mint_router = APIRouter(
    prefix="/api/v1/chat-record/chats/{chat_id}", tags=["chat-record"], route_class=_CodedRoute
)


class ViewUrlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: The page, relative to the files folder (``/workspace/files``).
    path: StrictStr


@mint_router.post("/computer/view-url")
async def mint_result_view_url(
    chat_id: uuid.UUID,
    body: ViewUrlBody,
    place_id: uuid.UUID = Depends(_seeing),
    current_user=Depends(require_user),
) -> dict:
    """A short-lived URL that shows an HTML page of this chat's files folder
    with the files next to it, for the sandboxed frame. The same right as the
    file list. 404 ``file_unknown`` when the page is not a regular file there
    (a link, a hidden name, a name that leaves the folder); 422
    ``bad_request`` for anything but ``.html``/``.htm``."""
    path = body.path
    try:
        rel = page_view.clean_relpath(path)
    except HTTPException:
        raise _no("file_unknown") from None
    if any(part == "" for part in rel.split("/")):
        raise _no("file_unknown")
    if Path(rel).suffix.lower() not in page_view.HTML_SUFFIXES:
        raise _no("bad_request")
    folder, _, page = rel.rpartition("/")
    # The page must be what the view will serve: opened the same way (no
    # link on the way, a regular file), then closed again. Disk only.
    try:
        handle, _ = await page_view.open_file(_folder_on_disk(place_id, folder), page)
    except HTTPException:
        raise _no("file_unknown") from None
    handle.close()
    token = mint_view_token(
        user_id=current_user.id,
        token_version=getattr(current_user, "token_version", 0) or 0,
        chat_id=chat_id,
        place_id=place_id,
        folder=folder,
    )
    return {"url": f"{VIEW_PATH}/{token}/{quote(page, safe='')}", "expires_in": VIEW_TTL_SECONDS}


# ── Serving ────────────────────────────────────────────────────────────────

_ViewRoute = page_view.view_route_class(logger, "chat result view")
view_router = APIRouter(prefix="/api/v1", tags=["chat-result-view"], route_class=_ViewRoute)


async def _grant(claims: ViewClaims, session: AsyncSession) -> Path | None:
    """The folder this token may serve now, or ``None``: the person is
    still active, has not logged out, may still see the chat, and the chat
    still has the place the token names."""
    from app.models.user import User

    if not chat_record.enabled():
        return None
    user = await session.get(User, claims.user_id)
    if not user or not user.is_active or user.token_version != claims.token_version:
        return None
    if not has_role(user, Role.VIEWER):
        return None
    chat = await chat_record.get_chat(session, user, claims.chat_id)
    if chat is None or chat.place_id != claims.place_id:
        return None
    return _folder_on_disk(claims.place_id, claims.folder)


@view_router.get(VIEW_PREFIX + "/{token}/{file_path:path}")
async def serve_result_view(
    token: str,
    file_path: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """One file of the page's folder, for the sandboxed frame. Auth is the
    signed token in the path — never a cookie, never a header (an iframe can
    send neither). See the module docstring."""
    denied = HTTPException(status_code=403, detail="View link invalid or expired")
    claims = read_view_token(token)
    if claims is None:
        raise denied
    if len(_budgets) > 256:
        page_view.forget_expired_grants(_grants, time.time())
    if not page_view.take_request(_budgets, token, claims.expires, VIEW_MAX_REQUESTS):
        raise HTTPException(status_code=429, detail="This page asked for too many files")

    folder = page_view.checked_grant(_grants, token)
    if folder is None:
        folder = await _grant(claims, session)
        if folder is None:
            raise denied
        _grants[token] = (folder, time.time() + GRANT_CACHE_SECONDS)
        # All DB work is done; a large file must not pin a pool connection.
        await release_session(session, route=VIEW_PATH)

    rel = page_view.clean_relpath(file_path)
    handle, size = await page_view.open_file(folder, rel)
    media_type = mimetypes.guess_type(rel.rsplit("/", 1)[-1])[0] or "application/octet-stream"
    headers = page_view.page_headers(
        page_view.page_csp(request, f"{VIEW_PATH}/{token}/"), claims.expires, VIEW_TTL_SECONDS
    )
    if media_type == "text/html" and size <= page_view.HTML_GUARD_MAX_BYTES:
        page = await anyio.to_thread.run_sync(page_view.read_all, handle, size)
        return Response(page_view.guarded_page(page), media_type=media_type, headers=headers)
    return page_view.file_response(request, handle, size, media_type, headers)


page_view.add_fallback_routes(view_router, VIEW_PREFIX)
