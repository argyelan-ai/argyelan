"""Devices a chat may use — the person's routes and the one setup report
(``docs/specs/chat-devices.md``).

Admins only, with a login; an agent token or a place token gets 401/403 on
every route of the admin router. The setup report is the single route without
a login: the one-time word is its credential, 32 random bytes stored as
SHA-256, redeemed once in one atomic step, and every "no" is the same 404.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.database import get_session
from app.services import chat_devices as devices

setup_router = APIRouter(prefix="/api/v1/device-setup", tags=["devices"])
REPORT_READ_S = 10.0

# ── setup report rate limit (same numbers as sign-in) ───────────────────────
_setup_attempts: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT_MAX = 5
_RATE_LIMIT_WINDOW = 900  # 15 minutes


def _check_rate_limit(client_ip: str) -> None:
    now = time.time()
    _setup_attempts[client_ip] = [t for t in _setup_attempts[client_ip] if now - t < _RATE_LIMIT_WINDOW]
    if len(_setup_attempts[client_ip]) >= _RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail="Too many setup attempts. Wait 15 minutes.",
        )


def _record_failed_attempt(client_ip: str) -> None:
    _setup_attempts[client_ip].append(time.time())


def _clear_attempts(client_ip: str) -> None:
    _setup_attempts.pop(client_ip, None)


class _CodedRoute(APIRoute):
    """A request of the wrong shape gets a contract code, never FastAPI's 422."""

    def get_route_handler(self) -> Callable:
        handle = super().get_route_handler()

        async def coded(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as exc:
                raise HTTPException(status_code=422, detail={"reason": "bad_request"}) from exc

        return coded


router = APIRouter(prefix="/api/v1/devices", tags=["devices"], route_class=_CodedRoute)


@asynccontextmanager
async def _said() -> AsyncIterator[None]:
    try:
        yield
    except devices.Refused as exc:
        raise HTTPException(exc.status, detail={"reason": exc.reason, **exc.more}) from None


_ADMIN = Depends(require_role(Role.ADMIN))


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    hostId: str | None = None
    address: str | None = None


class HostKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line: str | None = None


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str | None = None


class LockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    locked: bool | None = None


class AllowBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visit: str
    span: str
    tz: str | None = None


class DeclineBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visit: str


@router.get("")
async def list_devices(
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.list_devices(session)


@router.post("")
async def create_device(
    body: CreateBody,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.create_device(
            session, name=body.name, host_id=body.hostId, address=body.address if body.address is not None else "",
        )


@router.post("/{device_id}/setup")
async def setup_device(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.setup_device(session, device_id)


@router.put("/{device_id}/host-key")
async def set_host_key(
    device_id: str,
    body: HostKeyBody,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.set_host_key(session, device_id, body.line, request.url.path)


@router.post("/{device_id}/check")
async def check_device(
    device_id: str,
    request: Request,
    body: CheckBody | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.check_device(session, device_id, body.address if body else None, request.url.path)


@router.put("/{device_id}/lock")
async def lock_device(
    device_id: str,
    body: LockBody,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.lock_device(session, device_id, body.locked)


@router.post("/{device_id}/settle")
async def settle_device(
    device_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.settle_device(session, device_id)


@router.delete("/{device_id}")
async def delete_device(
    device_id: str,
    forget: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.delete_device(session, device_id, forget=forget)


@router.get("/{device_id}/visits")
async def list_visits(
    device_id: str,
    before: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
    current_user=_ADMIN,
):
    async with _said():
        return await devices.list_visits(session, device_id, before)


chat_router = APIRouter(
    prefix="/api/v1/chat-record/chats/{chat_id}/devices", tags=["devices"], route_class=_CodedRoute
)


async def _visible_device_chat(session: AsyncSession, user, chat_id: uuid.UUID):
    from app.services import chat_record

    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


@chat_router.put("/{device_id}")
async def allow_device(
    chat_id: uuid.UUID,
    device_id: str,
    body: AllowBody,
    current_user=_ADMIN,
    session: AsyncSession = Depends(get_session),
):
    from app.services import device_visits

    chat = await _visible_device_chat(session, current_user, chat_id)
    async with _said():
        out = await device_visits.allow(
            chat.id, device_id, body.visit, body.span, body.tz,
            user_id=getattr(current_user, "id", None),
        )
    return {"visit": out.get("visit") if isinstance(out, dict) else None}


@chat_router.delete("/{device_id}")
async def end_device(
    chat_id: uuid.UUID,
    device_id: str,
    current_user=_ADMIN,
    session: AsyncSession = Depends(get_session),
):
    from app.services import device_visits

    chat = await _visible_device_chat(session, current_user, chat_id)
    async with _said():
        await device_visits.end(
            chat.id, device_id, user_id=getattr(current_user, "id", None),
        )
    return {"visit": None}


@chat_router.post("/{device_id}/decline")
async def decline_device(
    chat_id: uuid.UUID,
    device_id: str,
    body: DeclineBody,
    current_user=_ADMIN,
    session: AsyncSession = Depends(get_session),
):
    from app.services import device_visits

    chat = await _visible_device_chat(session, current_user, chat_id)
    async with _said():
        out = await device_visits.decline(
            chat.id, device_id, body.visit,
            user_id=getattr(current_user, "id", None),
        )
    return {"visit": out.get("visit") if isinstance(out, dict) else None}


# ── the one route without a login ───────────────────────────────────────────


async def _read_report_body(request: Request) -> bytes:
    length_header = request.headers.get("content-length")
    if length_header is not None:
        try:
            declared = int(length_header)
        except ValueError:
            raise HTTPException(status_code=422, detail={"reason": "bad_request"}) from None
        if declared < 0:
            raise HTTPException(status_code=422, detail={"reason": "bad_request"})
        if declared > devices.MAX_REPORT_BODY:
            raise HTTPException(status_code=413, detail={"reason": "too_long"})
    chunks: list[bytes] = []
    total = 0
    try:
        async with asyncio.timeout(REPORT_READ_S):
            async for chunk in request.stream():
                total += len(chunk)
                if total > devices.MAX_REPORT_BODY:
                    raise HTTPException(status_code=413, detail={"reason": "too_long"})
                chunks.append(chunk)
    except TimeoutError:
        raise HTTPException(status_code=408, detail={"reason": "bad_request"}) from None
    return b"".join(chunks)


@setup_router.post("/report")
async def report_setup(request: Request, session: AsyncSession = Depends(get_session)):
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(client_ip)
    raw = await _read_report_body(request)
    try:
        doc = json.loads(raw) if raw else {}
    except (ValueError, UnicodeDecodeError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    word = doc.get("word")
    host_key = doc.get("hostKey")
    try:
        result = await devices.report_setup(session, word, host_key, request.url.path)
    except devices.Refused as exc:
        if exc.reason == "setup_word_invalid":
            _record_failed_attempt(client_ip)
        raise HTTPException(exc.status, detail={"reason": exc.reason, **exc.more}) from None
    _clear_attempts(client_ip)
    return result
