"""The project a chat works on: its own copy, and what the chat's view shows
of it (ADR-124).

A chat started on a project has it on its place's row. The copy is made once,
by MC, in ``<place>/work/project`` (``/workspace/project`` for the agent),
before the place starts for the first time: beside the working folder first,
then moved there whole, then written down (``copied_at``). From then on it is
the agent's, and MC never writes into it again.

Fetching waits for GitHub and may take minutes, so it holds no lock of a place;
copying takes seconds and does (:meth:`ProjectCopies.bring`). A place whose
copy is missing does not start (:meth:`ProjectCopies.waits_for`): its messages
stay with MC and go out once the copy is there.

A chat that takes no project after all keeps the folder, empty
(:func:`own_folder`): the program names its conversation after the folder it
works in, and the container was made for it. Such a place has ``copied_at`` and
no ``project_branch``; everywhere else it is one without a project.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_place import ChatPlace
from app.models.repo import Repo
from app.services import place_disk, project_base

logger = logging.getLogger("mc.projects")

#: The copy's folder below the place's working folder.
FOLDER = "project"
#: Where it grows, beside the working folder: no container ever sees it.
_PART = "project-part-"
#: What the agent had put in the copy's place, beside the fresh copy.
_BEFORE = "project-before-"
#: Fetches and copies at the same time, per process.
AT_ONCE = 2

#: What a place's row holds of a project; none of it: no project.
NONE = {"repo_id": None, "project_name": None, "project_branch": None, "base_sha": None, "base_at": None,
        "copy_state": None, "copy_reason": None, "copied_at": None, "from_chat_id": None}


class ProjectChoice(BaseModel):
    """What a client names: a connected repository and one of its branches."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    branch: str = Field(min_length=1, max_length=255)


#: The ``copy_reason`` of a project over MC's limits: this, what, and the limit.
TOO_BIG = "project_too_big"


def _too_big(place_id: uuid.UUID, exc: project_base.TooBig) -> str:
    logger.warning("project_too_big place=%s what=%s most=%d", place_id, exc.what, exc.most)
    return f"{TOO_BIG}:{exc.what}:{exc.most}"


class NoSuchProject(Exception):
    """``reason``: ``project_unknown`` or ``branch_unknown``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def switched_on() -> bool:
    """Can a project be chosen (the setting, and what it needs)."""
    from app.config import settings

    return settings.chat_projects and settings.places_per_chat and settings.chat_core_mode == "on"


async def choice(session: AsyncSession, redis: Any, project_id: uuid.UUID, branch: str) -> dict[str, Any]:
    """The columns of a place whose chat starts on this branch of this
    project. Only a connected repository, and only a branch GitHub named (or
    the main one MC knows it by)."""
    repo = await session.get(Repo, project_id)
    if repo is None or not project_base.can_be_chosen(repo):
        raise NoSuchProject("project_unknown")
    said = await project_base.known(redis, repo.id)
    names = {b["name"] for b in said.branches} | {said.main} if said is not None else {repo.default_branch}
    if branch not in names or not project_base.usable_branch(branch):
        raise NoSuchProject("branch_unknown")
    return {**NONE, "repo_id": repo.id, "project_name": repo.full_name, "project_branch": branch,
            "copy_state": "fetching"}


def _is_there(work: Path) -> bool:
    """The copy's folder exists, as a folder. A link or a file its agent put
    there is no copy."""
    try:
        return stat.S_ISDIR(os.lstat(work / FOLDER).st_mode)
    except FileNotFoundError:
        return False


def _make_room(work: Path, *, seen: bool) -> None:
    """Nothing in the way of a fresh copy. ``seen``: the place has run, so
    what lies there may be its agent's: it is laid aside, whole and beside the
    copy, never followed and never deleted. Else it is a copy of MC's own that
    nobody wrote down."""
    from app.services import places

    there = work / FOLDER
    if seen and os.path.lexists(there):
        os.rename(there, work / f"{_BEFORE}{uuid.uuid4().hex[:8]}")
    places._remove_tree(there)


def works_in_the_folder(row: ChatPlace) -> bool:
    """The agent's working folder is ``/workspace/project``: the chat has a
    project, or had one and dropped it."""
    return row.project_branch is not None or row.copied_at is not None


def own_folder(work: Path) -> None:
    """The folder of a chat that dropped its project, as a folder. What is in
    it is the agent's and stays; a link or a file in its place is laid aside."""
    from app.services import places

    if not _is_there(work):
        _make_room(work, seen=True)
        places._real_dir(work / FOLDER)


def _give_to_the_agent(folder: Path, uid: int) -> None:
    """Every part of a fresh copy to the agent's user; a link as a link."""
    def give(path: str) -> None:
        try:
            os.lchown(path, uid, uid)
        except PermissionError:
            pass  # as the place's other folders (``places._real_dir``)

    give(str(folder))
    for at, folders, files in os.walk(folder):
        for name in [*folders, *files]:
            give(os.path.join(at, name))


class ProjectCopies:
    """The copies of the places of one manager (``PlaceManager.projects``)."""

    #: How long "try again" waits for a place another holds, before it says so.
    WAIT_S = 5.0

    def __init__(self, manager: Any, *, bases: project_base.Bases | None = None) -> None:
        self._manager = manager
        self.bases = bases or project_base.Bases()
        self._running: dict[uuid.UUID, asyncio.Task] = {}
        self._again: set[uuid.UUID] = set()
        self._slots = asyncio.Semaphore(AT_ONCE)

    # -- before a start ----------------------------------------------------

    def waits_for(self, row: ChatPlace) -> str | None:
        """Why the place cannot start yet; ``None``: it can. Never a start
        with an empty folder instead. A copy its agent removed or put something
        else in the place of is made anew."""
        if row.project_branch is None:
            return None
        if row.copied_at is not None and _is_there(self._manager.folder(row.id) / "work"):
            return None
        if row.copy_state == "unreachable":
            return TOO_BIG if (row.copy_reason or "").startswith(TOO_BIG) else "project_unreachable"
        self.begin(row.id)
        return "project_fetching"

    # -- the copy ----------------------------------------------------------

    def begin(self, place_id: uuid.UUID, *, again: bool = False) -> None:
        """:meth:`bring` in the background, once per place at a time.
        ``again``: somebody asked for a new try; one that runs may have read
        the row before that, so another follows it."""
        if place_id not in self._running:
            self._keep(place_id, asyncio.create_task(self._bring_and_say(place_id)))
        elif again:
            self._again.add(place_id)

    def _keep(self, key: uuid.UUID, task: asyncio.Task) -> None:
        def ended(_task: asyncio.Task) -> None:
            self._running.pop(key, None)
            if key in self._again:
                self._again.discard(key)
                self.begin(key)

        self._running[key] = task
        task.add_done_callback(ended)

    def _hand_over_soon(self) -> None:
        """Nothing keeps what waits any more: out with it, not at MC's next round."""
        self._keep(uuid.uuid4(), asyncio.create_task(self._manager.hand_over_waiting()))

    async def _bring_and_say(self, place_id: uuid.UUID) -> None:
        try:
            await self.bring(place_id)
        except Exception:  # noqa: BLE001 — MC's round tries again
            logger.exception("project_copy_broke_off place=%s", place_id)

    async def settled(self) -> None:
        """Until nothing runs here any more (tests, and a tidy end)."""
        while self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)
            await asyncio.sleep(0)

    async def round(self) -> None:
        """MC's round: what a process that ended left on the way."""
        for row in await self._manager._rows():
            if row.copy_state == "fetching":
                self.begin(row.id)

    async def bring(self, place_id: uuid.UUID) -> None:
        """The place's project fetched and copied, or ``unreachable``. Asked
        twice, by two processes or after one ended half way, it still makes
        one copy: the row is read again under the place's lock."""
        manager = self._manager
        while True:
            row = await manager._row(place_id)
            if row is None or row.project_branch is None or row.copy_state == "unreachable":
                return
            if self._done(row):
                if row.copy_state == "ready":
                    return
            elif row.copy_state != "fetching":  # its agent removed the copy
                await manager._set(place_id, copy_state="fetching", copy_reason=None)
            if await manager.disk_problem() is not None:
                return  # stays on the way: the next round looks again
            async with self._slots:
                try:
                    repo, why = await self._fetch(row)
                except Exception:  # noqa: BLE001 — said as a failure, never "on the way" for ever
                    logger.exception("project_fetch_broke_off place=%s", place_id)
                    repo, why = None, "copy_failed"
            async with manager._locks.place(place_id):
                now = await manager._row(place_id)
                if now is None or now.project_branch is None:
                    return
                if self._done(now):
                    if now.copy_state == "ready":
                        return  # another process was faster, and hands over itself
                    why = None
                elif (now.repo_id, now.project_branch) != (row.repo_id, row.project_branch):
                    continue  # another project was chosen meanwhile
                elif why is None:
                    why = await self._copy(now, repo)
                if self._done(now):
                    # There already, or its agent made the folder itself meanwhile: that one is it.
                    await manager._set(place_id, copy_state="ready", copy_reason=None)
                elif why is not None:
                    await manager._set(place_id, copy_state="unreachable", copy_reason=why)
                    return
            await manager.hand_over_waiting()
            return

    def _done(self, row: ChatPlace) -> bool:
        try:
            return row.copied_at is not None and _is_there(self._manager.folder(row.id) / "work")
        except OSError:
            return True  # not to be read: a start says so

    async def _fetch(self, row: ChatPlace) -> tuple[Repo | None, str | None]:
        """The base brought up to date. Without GitHub the base as it is will
        do; the reason (``copy_reason``) only when there is none. A repository
        that was disconnected and connected again is found by its name."""
        manager = self._manager
        async with manager._sessions() as s:
            repo = await s.get(Repo, row.repo_id) if row.repo_id is not None else None
            if repo is None:
                repo = (await s.exec(select(Repo).where(Repo.full_name == row.project_name))).first()
        if repo is None or not project_base.can_be_chosen(repo):
            logger.warning("project_unreachable place=%s reason=disconnected", row.id)
            return None, "project_disconnected"

        async def heard(said: project_base.Said) -> None:
            redis = None
            try:
                redis = await manager._redis()
            except Exception:  # noqa: BLE001
                pass
            await project_base.remember(redis, repo.id, said)
            await self._note_public(repo.id, said.public)

        async with manager._locks.place(repo.id):  # one fetch of a repository at a time
            try:
                await self.bases.refresh(repo, row.project_branch, heard=heard)
            except project_base.TooBig as exc:
                return repo, _too_big(row.id, exc)
            except project_base.Unreachable as exc:
                if not await self.bases.holds(repo.id, row.project_branch):
                    logger.warning("project_unreachable place=%s reason=%s", row.id, exc.reason)
                    return repo, "github_unreachable"
                logger.warning("project_from_the_last_state place=%s reason=%s", row.id, exc.reason)
        return repo, None

    async def _note_public(self, repo_id: uuid.UUID, public: bool) -> None:
        """Whether everybody can read it decides what may be sent there."""
        async with self._manager._sessions() as s:
            repo = await s.get(Repo, repo_id)
            now = "public" if public else "private"
            if repo is not None and repo.visibility != now:
                repo.visibility = now
                s.add(repo)
                await s.commit()

    async def _copy(self, row: ChatPlace, repo: Repo) -> str | None:
        """Under the place's lock. ``None``: done, else the ``copy_reason``."""
        from app.services import places

        manager, folder = self._manager, self._manager.folder(row.id)
        part = folder / f"{_PART}{uuid.uuid4().hex}"

        def make() -> tuple[str, Any]:
            self._clear(row, copying=True)
            made = project_base.make_copy(self.bases.folder(repo.id), repo.full_name, row.project_branch, part)
            _give_to_the_agent(part, places.PLACE_UID)
            return made

        began = manager._mono()
        try:
            sha, at = await asyncio.to_thread(make)
            # Here, not in the thread: one that runs on after its task has
            # ended must never put its copy in the place of another.
            os.rename(part, folder / "work" / FOLDER)
        except Exception as exc:  # noqa: BLE001 — whatever it was, nothing stays and the chat hears it
            await asyncio.to_thread(shutil.rmtree, part, True)  # many files: never in the event loop
            if isinstance(exc, project_base.TooBig):
                return _too_big(row.id, exc)
            known = isinstance(exc, (OSError, places._Fail, project_base.CopyFailed, project_base.Unreachable))
            logger.warning("project_copy_failed place=%s reason=%s", row.id,
                           getattr(exc, "reason", None) or type(exc).__name__, exc_info=not known)
            if isinstance(exc, project_base.CopyFailed):
                async with manager._locks.place(repo.id, wait=False) as got:
                    # Other chats are made from it too: it goes only when it is broken itself.
                    if got and not await self.bases.sound(repo.id, row.project_branch):
                        await self.bases.drop(repo.id)
            return "copy_failed"
        await manager._set(row.id, repo_id=repo.id, copy_state="ready", copy_reason=None, copied_at=manager._clock(), base_sha=sha, base_at=at)
        logger.info("project_copied place=%s seconds=%.1f", row.id, manager._mono() - began)
        return None

    def _clear(self, row: ChatPlace, *, copying: bool) -> None:
        """Nothing left of a copy that broke off, and nothing where one goes.
        Without one to come, what lies there in a chat that has worked is its
        agent's, and stays."""
        from app.services import places

        worked = row.copied_at is not None or row.image is not None
        folder = self._manager.folder(row.id)
        self._manager.make_folders(row.id)
        if copying or not worked:
            _make_room(folder / "work", seen=worked)
        for left in folder.glob(f"{_PART}*"):
            places._remove_tree(left)

    # -- another one, or once more -----------------------------------------

    async def change(self, place_id: uuid.UUID, to: dict[str, Any] | None) -> str | None:
        """Another project (:func:`choice`), or none, as long as there is no
        copy. None: the agent goes on in the same folder, empty, with its
        computer and its conversation. The reason of a refusal, else ``None``."""
        from app.services import places

        async with self._manager.settling(place_id) as got:
            if not got:
                return "agent_busy"  # most likely the copy is being made
            row = await self._manager._row(place_id)
            if (why := self._no_project(row)) is not None:
                return why
            if self._done(row):
                if row.copy_state != "ready":
                    await self._manager._set(place_id, copy_state="ready", copy_reason=None)
                    self._hand_over_soon()
                return "copy_exists"
            if to is None:
                try:
                    await asyncio.to_thread(self._clear, row, copying=False)
                    await asyncio.to_thread(own_folder, self._manager.folder(place_id) / "work")
                except (OSError, places._Fail) as exc:
                    logger.warning("project_not_dropped place=%s reason=%s", place_id, type(exc).__name__)
                    return "place_deferred"
            # ``copied_at`` alone: the folder is the agent's own from here on.
            await self._manager._set(place_id, **(to or {**NONE, "copied_at": self._manager._clock()}))
        if to is not None:
            self.begin(place_id, again=True)
        else:
            self._hand_over_soon()
        return None

    async def fetch_again(self, place_id: uuid.UUID) -> str | None:
        """Tries GitHub once more. The reason of a refusal, else ``None``: then
        it is on its way, or there."""
        row = await self._manager._row(place_id)
        if row is not None and row.copy_state == "fetching":
            self.begin(place_id)
            return None
        async with self._manager._locks.place(place_id, within=self.WAIT_S) as got:
            if not got:
                return "agent_busy"
            row = await self._manager._row(place_id)
            if (why := self._no_project(row)) is not None:
                return why
            if self._done(row):
                if row.copy_state == "ready":
                    return "copy_exists"
                # Its agent made the folder after the copy had failed.
                await self._manager._set(place_id, copy_state="ready", copy_reason=None)
                self._hand_over_soon()
                return None
            await self._manager._set(place_id, copy_state="fetching", copy_reason=None)
        self.begin(place_id, again=True)
        return None

    @staticmethod
    def _no_project(row: ChatPlace | None) -> str | None:
        return "chat_gone" if row is None else "no_project" if row.project_branch is None else None


# ── what the chat's view shows ───────────────────────────────────────────


async def project_view(session: AsyncSession, chat: Any) -> dict[str, Any] | None:
    """``state.project``, from MC's rows only; ``None``: no project, or
    projects are switched off (as the chat list)."""
    row = await session.get(ChatPlace, chat.place_id) if chat.place_id is not None and switched_on() else None
    if row is None or row.project_branch is None:
        return None
    from app.services.chat_place import _iso

    repo = await session.get(Repo, row.repo_id) if row.repo_id is not None else None
    name = row.project_name or ""
    short = project_base.shown_name(name)
    twins = (await session.exec(select(Repo.id).where(
        Repo.is_active.is_(True), Repo.source != "scratch", Repo.full_name.endswith(f"/{short}", autoescape=True)))).all()
    why, _, more = ((row.copy_reason or "") if row.copy_state == "unreachable" else "").partition(":")
    what, _, most = more.partition(":")
    waits = None
    if row.copy_state == "fetching":
        from app.services import places

        problem = await places.manager().disk_problem()
        if problem is not None:
            waits = "disk_unknown" if problem == place_disk.UNKNOWN else "disk"
    return {
        "name": project_base.shown_name(name, whole=len(twins) > 1),
        # Not known: public, the careful way round.
        "public": repo is None or repo.visibility != "private",
        "branch": row.project_branch, "main": repo.default_branch if repo is not None else None,
        "at": _iso(row.base_at), "copy": row.copy_state, "waits": waits,
        "why": why or None, "tooBig": {"what": what, "most": int(most)} if what else None, "from": str(row.from_chat_id) if row.from_chat_id else None,
        "changes": None, "proposal": None,
    }

