"""ADR-124: "no project after all". The agent stays in ``/workspace/project``,
empty from then on: its computer, its programs and its conversation stay, and
everywhere else the chat is one without a project."""
from __future__ import annotations

import os
import shutil
import uuid

import pytest

from app.models.chat_record import Chat
from app.services import chat_record, places, project_copy
from tests.place_fakes import row
from tests.project_kit import make_repo
from tests.test_chat_core_write import _db
from tests.test_chat_projects import CHATS, _no
from tests.test_chat_projects import rig as chats  # noqa: F401 — fixture used by name
from tests.test_project_copy import _chosen, _ready, rig  # noqa: F401 — fixture used by name

HELD = {k: None for k in project_copy.NONE if k != "copied_at"}


def _env(rig, pid) -> list[str]:
    return rig.docker.containers[rig.manager.name(pid)]["Config"]["Env"]


def _verbs(rig) -> list[str]:
    return [c[0] for c in rig.docker.calls]


def _beside(rig, pid) -> list[str]:
    return sorted(p.name for p in (rig.manager.folder(pid) / "work").iterdir())


async def _worked(rig) -> uuid.UUID:
    """It worked on the project; it is off, and its agent removed the copy."""
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert (await rig.manager.turn_off(pid, operator=True)).status == "done"
    shutil.rmtree(rig.copy(pid))
    return pid


async def _drop(rig, pid) -> None:
    assert await rig.manager.projects.change(pid, None) is None
    await rig.manager.projects.settled()


async def test_its_computer_stays_and_so_does_its_folder(rig):
    pid = await _worked(rig)
    before, renewed = rig.docker.containers[rig.manager.name(pid)], (await row(pid)).renewed_at
    await _drop(rig, pid)
    r = await row(pid)
    assert {k: getattr(r, k) for k in HELD} == HELD
    assert _beside(rig, pid) == ["project"] and not os.listdir(rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert rig.docker.containers[rig.manager.name(pid)] is before, "the same one, programs and all"
    assert "rm" not in _verbs(rig) and _verbs(rig).count("run") == 1 and (await row(pid)).renewed_at == renewed
    assert "OMP_DEFAULT_CWD=/workspace/project" in _env(rig, pid)


async def test_after_another_project_failed_too(rig):
    pid = await _worked(rig)
    other = await make_repo("acme/handbook")
    rig.hub.make("acme/handbook", {"b": "b"})
    to = await _chosen(rig, other)
    rig.hub.down = True
    assert await rig.manager.projects.change(pid, to) is None
    await rig.manager.projects.settled()
    before = rig.docker.containers[rig.manager.name(pid)]
    await _drop(rig, pid)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert rig.docker.containers[rig.manager.name(pid)] is before


async def test_what_the_agent_made_itself_meanwhile_stays_where_it_is(rig):
    """A's copy gone, B chosen and not to be had, and the agent goes on in a
    folder it made itself."""
    pid = await _worked(rig)
    other = await make_repo("acme/handbook")
    rig.hub.make("acme/handbook", {"b": "b"})
    to = await _chosen(rig, other)
    rig.hub.down = True
    await rig.manager.projects.change(pid, to)
    await rig.manager.projects.settled()
    rig.copy(pid).mkdir()
    (rig.copy(pid) / "mine").write_text("work")
    part = rig.manager.folder(pid) / "project-part-0"
    part.mkdir()
    await _drop(rig, pid)
    assert (rig.copy(pid) / "mine").read_text() == "work" and _beside(rig, pid) == ["project"] and not part.exists()


async def test_while_its_computer_runs(rig):
    pid = await _worked(rig)
    await rig.manager.projects.fetch_again(pid)
    await rig.manager.projects.settled()
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    shutil.rmtree(rig.copy(pid))
    await _drop(rig, pid)
    assert (await row(pid)).state == "on" and not os.listdir(rig.copy(pid)) and "rm" not in _verbs(rig)


async def test_a_computer_made_anew_later_works_in_the_same_folder(rig):
    """A new image, or the GitHub switch, which a chat without a project has again."""
    pid = await _worked(rig)
    await _drop(rig, pid)
    (rig.copy(pid) / "mine").write_text("x")
    assert (await rig.manager.set_github(pid, True)).status == "done"
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert "rm" in _verbs(rig) and "OMP_DEFAULT_CWD=/workspace/project" in _env(rig, pid)
    assert (rig.copy(pid) / "mine").read_text() == "x"


async def test_a_chat_that_never_ran_and_one_that_never_got_ready(rig):
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    await _drop(rig, pid)
    assert rig.handed == [1] and (await rig.manager.ensure_on(pid)).status == "ready"
    assert "OMP_DEFAULT_CWD=/workspace/project" in _env(rig, pid) and _beside(rig, pid) == ["project"]
    rig.hub.down = False
    second = await _ready(rig)
    name = rig.manager.name(second)
    rig.manager._daemon.silent.add(name)
    assert (await rig.manager.ensure_on(second)).status == "failed"
    shutil.rmtree(rig.copy(second))
    await _drop(rig, second)
    rig.manager._daemon.silent.clear()
    assert (await rig.manager.ensure_on(second)).status == "ready"


async def test_nothing_of_a_copy_that_failed_is_in_the_folder(rig):
    """Half a copy, a whole one nobody wrote down, and one that broke off beside."""
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    rig.manager.make_folders(pid)
    rig.copy(pid).mkdir()
    (rig.copy(pid) / "README.md").write_text("the project's")
    part = rig.manager.folder(pid) / "project-part-0"
    part.mkdir()
    (part / "x").write_text("x")
    await _drop(rig, pid)
    assert _beside(rig, pid) == ["project"] and not os.listdir(rig.copy(pid)) and not part.exists()


@pytest.mark.parametrize("what", ["link", "file"])
async def test_what_the_agent_put_in_its_place_is_laid_aside(rig, tmp_path, what):
    pid = await _worked(rig)
    if what == "link":
        os.symlink(tmp_path, rig.copy(pid))
    else:
        rig.copy(pid).write_text("mine")
    await _drop(rig, pid)
    aside, own = _beside(rig, pid)[::-1] if _beside(rig, pid)[0] == "project" else _beside(rig, pid)
    assert own == "project" and aside.startswith("project-before-")
    assert rig.copy(pid).is_dir() and not rig.copy(pid).is_symlink() and not os.listdir(rig.copy(pid))


async def test_a_folder_that_went_is_there_again_at_the_next_start(rig, tmp_path):
    pid = await _worked(rig)
    await _drop(rig, pid)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert (await rig.manager.turn_off(pid, operator=True)).status == "done"
    (rig.copy(pid)).rmdir()
    os.symlink(tmp_path, rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert rig.copy(pid).is_dir() and not rig.copy(pid).is_symlink()
    assert rig.hub.fetches == 1, "no project is fetched for it"


async def test_asleep_and_awake_again_nothing_is_touched(rig):
    pid = await _worked(rig)
    await _drop(rig, pid)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    (rig.copy(pid) / "mine").write_text("x")
    before = rig.docker.containers[rig.manager.name(pid)]
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    assert (await rig.manager.pause(pid)).status == "done" and (await rig.manager.ensure_on(pid)).status == "ready"
    assert (await rig.manager.turn_off(pid, operator=True)).status == "done"
    await rig.manager.projects.round()
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert rig.docker.containers[rig.manager.name(pid)] is before
    assert os.listdir(rig.copy(pid)) == ["mine"] and _beside(rig, pid) == ["project"]


async def test_there_is_no_way_back_to_a_project_and_its_files_stay(rig):
    pid = await _worked(rig)
    await _drop(rig, pid)
    (rig.copy(pid) / "mine").write_text("x")
    projects = rig.manager.projects
    assert await projects.change(pid, await _chosen(rig, rig.repo)) == "no_project"
    assert await projects.change(pid, None) == "no_project" and await projects.fetch_again(pid) == "no_project"
    assert (rig.copy(pid) / "mine").read_text() == "x" and (await row(pid)).project_branch is None


# ── everywhere else a chat without a project ─────────────────────────────


async def test_the_chat_is_one_without_a_project_everywhere(chats):
    chats.hub.down = True
    chat_id, place = await chats.on()
    assert (await chats.ask("PUT", chat_id, body={"project": None})).status_code == 200
    await chats.settled()
    plain = (await chats.new()).json()["id"]
    dropped, never = await chats.state(chat_id), await chats.state(plain)
    assert dropped.keys() == never.keys() and "project" not in dropped and dropped["place"] == never["place"]
    listed = {c["id"]: c for c in (await chats.client.get(CHATS, headers=chats.auth)).json()["chats"]}
    assert listed[chat_id].keys() == listed[plain].keys() and "project" not in listed[chat_id]
    async with _db() as s:
        assert "project" not in await chat_record.chat_view(s, await s.get(Chat, uuid.UUID(chat_id)))
    r = await chats.client.post(f"{CHATS}/{chat_id}/computer/github", json={"on": True}, headers=chats.auth)
    assert r.json() == {"on": True} and (await row(place)).github is True
    r = await chats.client.post(f"{CHATS}/{chat_id}/messages", headers=chats.auth,
                                json={"messageId": str(uuid.uuid4()), "text": "/new", "attachments": []})
    fresh = r.json()["newChat"]["id"]
    new = await row(await chats.place_of(fresh))
    assert (new.project_branch, new.copied_at) == (None, None) and "project" not in await chats.state(fresh)
    assert _no(await chats.ask("PUT", chat_id, body={"project": {"id": str(chats.website.id), "branch": "main"}})) == (
        409, "no_project")


async def test_what_the_agent_puts_into_files_is_listed(chats):
    """``/workspace/files`` is a folder of its own, beside the one the agent works in."""
    chats.hub.down = True
    chat_id, place = await chats.on()
    await chats.ask("PUT", chat_id, body={"project": None})
    await chats.settled()
    folder = chats.manager.folder(place)
    (folder / "files" / "page.html").write_text("<h1>x</h1>")
    (folder / "work" / "project" / "draft.html").write_text("x")
    got = (await chats.client.get(f"{CHATS}/{chat_id}/computer/files", headers=chats.auth)).json()
    assert [f["path"] for f in got["files"]] == ["page.html"]
    assert (await chats.client.get(f"{CHATS}/{chat_id}/computer/files/page.html", headers=chats.auth)).status_code == 200
