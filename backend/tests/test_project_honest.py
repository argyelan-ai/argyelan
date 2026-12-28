"""ADR-124: what a chat is told of its copy is so. Nothing accepted that does
not happen, nothing "on the way" for ever, and a computer whose project is
missing waits for it, neither "on" nor "failed"."""
from __future__ import annotations

import asyncio
import shutil

import pytest

from app.config import settings
from app.services import places, project_base
from tests.place_fakes import row
from tests.test_project_copy import NAME, _chosen, _ready, rig  # noqa: F401 — fixture used by name
from tests.test_project_limits import _asks
from tests.project_kit import make_repo


async def _failed(rig):
    """A copy that could not be had; GitHub is back since."""
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "unreachable"
    rig.hub.down = False
    return pid


async def _running(rig):
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    rig.handed.clear()
    return pid


@pytest.mark.parametrize("name,off", [("chat_projects", False), ("places_per_chat", False), ("chat_core_mode", "off")])
async def test_switched_off_the_chat_shows_no_project_either(rig, monkeypatch, name, off):
    pid = await _ready(rig)
    assert (await _asks(rig, pid))["name"] == "website"
    monkeypatch.setattr(settings, name, off)
    assert await _asks(rig, pid) is None


async def test_once_more_while_another_holds_the_place(rig):
    """Held for a moment: it waits. Held for long: it says so. Never a yes to nothing."""
    pid = await _failed(rig)
    projects = rig.manager.projects
    projects.WAIT_S = 0.05
    async with rig.manager._locks.place(pid):
        assert await projects.fetch_again(pid) == "agent_busy"
    assert (await row(pid)).copy_state == "unreachable"
    projects.WAIT_S = 5
    async with rig.manager._locks.place(pid):
        asked = asyncio.create_task(projects.fetch_again(pid))
        await asyncio.sleep(0.05)
        assert not asked.done()
    assert await asked is None
    await projects.settled()
    assert (await row(pid)).copy_state == "ready"


async def test_once_more_while_it_is_on_the_way_is_a_yes(rig):
    rig.hub.gate = asyncio.Event()
    pid = await rig.place()
    rig.manager.projects.begin(pid)
    async with rig.manager._locks.place(pid):
        assert await rig.manager.projects.fetch_again(pid) is None
    rig.hub.gate.set()
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"


@pytest.mark.parametrize("how", ["again", "other"])
async def test_a_try_asked_for_while_the_last_one_still_ends_is_made(rig, how):
    """The task of the last try is there, but has read that it is over."""
    pid = await _failed(rig)
    projects, last = rig.manager.projects, asyncio.Event()
    task = asyncio.create_task(last.wait())
    projects._keep(pid, task)
    if how == "again":
        assert await projects.fetch_again(pid) is None
    else:
        other = await make_repo("acme/handbook")
        rig.hub.make("acme/handbook", {"b": "b"})
        assert await projects.change(pid, await _chosen(rig, other)) is None
    last.set()
    await projects.settled()
    assert (await row(pid)).copy_state == "ready"


@pytest.mark.parametrize("how", ["again", "none", "round"])
async def test_what_waits_goes_out_when_the_folder_was_there_already(rig, how):
    pid = await _running(rig)
    projects = rig.manager.projects
    await rig.manager._set(pid, copy_state="fetching" if how == "round" else "unreachable", copy_reason=None)
    if how == "round":
        await projects.round()
    elif how == "again":
        assert await projects.fetch_again(pid) is None
    else:
        assert await projects.change(pid, None) == "copy_exists"
    await projects.settled()
    assert (await row(pid)).copy_state == "ready" and rig.handed == [1]


@pytest.mark.parametrize("where", ["look", "fetch", "make_copy"])
async def test_what_nobody_expected_is_a_failure_and_not_for_ever_on_the_way(rig, monkeypatch, where):
    def surprise(*_a, **_k):
        raise ValueError("an answer of a shape nobody knows")

    if where == "make_copy":
        monkeypatch.setattr(project_base, "make_copy", surprise)
    else:
        monkeypatch.setattr(rig.hub, where, surprise)
    pid = await rig.place()
    rig.manager.projects.begin(pid)
    await rig.manager.projects.settled()
    seen = await _asks(rig, pid)
    assert (seen["copy"], seen["why"]) == ("unreachable", "copy_failed")
    assert not list(rig.manager.folder(pid).glob("project-part-*"))
    monkeypatch.undo()


async def test_made_anew_without_its_project_it_waits(rig):
    pid = await _running(rig)
    shutil.rmtree(rig.copy(pid))
    assert await rig.manager.renew(pid) == places.Outcome("waiting", "project_fetching")
    assert (await row(pid)).state == "off"
    await rig.manager.projects.settled()
    assert rig.handed == [1] and (await rig.manager.ensure_on(pid)).status == "ready"


@pytest.mark.parametrize("state", ["on", "paused", "failed"])
async def test_ended_and_without_its_project_it_is_off_and_waits(rig, state):
    pid = await _running(rig)
    shutil.rmtree(rig.copy(pid))
    rig.docker._set(rig.manager.name(pid), "exited")
    await rig.manager._set(pid, state=state)
    assert await rig.manager.ensure_on(pid) == places.Outcome("waiting", "project_fetching")
    assert (await row(pid)).state == "off"
    await rig.manager.projects.settled()
    assert rig.handed == [1] and (await rig.manager.ensure_on(pid)).status == "ready"


async def test_after_a_crash_without_its_project_it_is_off_too(rig):
    """MC's round finds it: never "failed", and the copy is on its way."""
    pid = await _running(rig)
    shutil.rmtree(rig.copy(pid))
    rig.docker._set(rig.manager.name(pid), "exited")
    await rig.manager.reconcile()
    assert (await row(pid)).state == "off"
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"


@pytest.mark.parametrize("words", ["fatal: Out of memory, malloc failed (tried to allocate 9 bytes)\nfatal: invalid index-pack output",
                                   "fatal: mmap failed: Cannot allocate memory"])
async def test_too_large_for_the_memory_ceiling_is_too_large_not_away(rig, monkeypatch, words):
    async def run(*args, **_k):
        return 128, "", words

    monkeypatch.setattr(rig.hub._git, "run", run)
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    seen = await _asks(rig, pid)
    assert (seen["why"], seen["tooBig"]) == ("project_too_big", {"what": "memory", "most": project_base.GIT_MEMORY})


def test_and_the_same_while_it_is_laid_out(tmp_path, monkeypatch):
    done = type("Done", (), {"returncode": 128, "stdout": b"", "stderr": b"fatal: Out of memory, realloc failed"})()
    monkeypatch.setattr(project_base.subprocess, "run", lambda *a, **k: done)
    with pytest.raises(project_base.TooBig, match="memory"):
        project_base._git(tmp_path, "reset")
