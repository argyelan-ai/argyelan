"""GitHub projects in the chat (ADR-124): the connected ones to choose from,
and the project of a chat that has one. A chat is started on a project with
``POST /chat-record/chats``; what it has stands in its state (``project``).

Admins only, as the new chat itself: the list names private repositories. The
refusals are codes of ``docs/specs/chat-commands.md``. While ``CHAT_PROJECTS``
is off every route here answers 404 ``projects_off``.
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.database import get_session, release_session
from app.models.repo import Repo
from app.redis_client import get_redis
from app.routers.chat_commands import _CodedRoute, _no
from app.routers.chat_computer import _switching
from app.services import places, project_base, project_copy
from app.services.project_copy import ProjectChoice


def _switched_on() -> None:
    if not project_copy.switched_on():
        raise _no("projects_off")


list_router = APIRouter(prefix="/api/v1/chat-projects", tags=["chat-record"], route_class=_CodedRoute)
router = APIRouter(prefix="/api/v1/chat-record/chats/{chat_id}/project", tags=["chat-record"], route_class=_CodedRoute)


class ChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: ``null``: no project after all. It has to be said.
    project: ProjectChoice | None


async def chosen(session: AsyncSession, project: ProjectChoice) -> dict[str, Any]:
    """What the place of a chat on ``project`` starts with, or the refusal."""
    try:
        return await project_copy.choice(session, await get_redis(), project.id, project.branch)
    except project_copy.NoSuchProject as exc:
        raise _no("project_unknown") if exc.reason == "project_unknown" else _no("branch_unknown") from None


@list_router.get("")
async def list_projects(
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """The connected repositories, the one worked on last first: ``{"projects":
    [{"id", "name", "public", "main", "branches": [{"name", "at"}]}]}``. Without
    GitHub as it last answered; 503 ``projects_unreachable`` when it never did."""
    _switched_on()
    repos = list((await session.exec(select(Repo))).all())
    await release_session(session, route="/chat-projects")  # GitHub can take seconds
    try:
        return {"projects": await project_base.listed(places.manager().projects.bases.github, await get_redis(), repos)}
    except project_base.Unreachable:
        raise _no("projects_unreachable") from None


@router.put("")
async def change_project(
    body: ChangeBody,
    session: AsyncSession = Depends(get_session),
    place_id: uuid.UUID = Depends(_switching),
) -> dict[str, Any]:
    """Another project for this chat, or none, as long as it has no copy."""
    _switched_on()
    to = await chosen(session, body.project) if body.project is not None else None
    await release_session(session, route="/chat-record/chats/project")
    _said(await places.manager().projects.change(place_id, to))
    return {}


@router.post("/fetch", status_code=202)
async def fetch_again(place_id: uuid.UUID = Depends(_switching)) -> dict[str, Any]:
    """Asks GitHub once more; the state says what became of it."""
    _switched_on()
    _said(await places.manager().projects.fetch_again(place_id))
    return {}


def _said(why: str | None) -> None:
    if why == "chat_gone":
        raise _no("chat_gone")
    if why == "agent_busy":
        raise _no("agent_busy")
    if why == "no_project":
        raise _no("no_project")
    if why == "turn_running":
        raise _no("turn_running")
    if why == "install_running":
        raise _no("install_running")
    if why == "place_deferred":
        raise _no("place_deferred")
    if why is not None:
        raise _no("copy_exists")
