"""ADR-121 §7: the pictures of a chat outlive its computer. omp keeps them in
its ``agent/blobs``; a computer from before has them in its own layer, so MC
copies them into the chat's omp folder before it removes that computer."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from app.services import places
from app.services.place_template import SESSIONS_TARGET
from tests.place_fakes import IMAGE, IMAGE_ID, LINKED
from tests.test_places_manager import _on, redis, rig  # noqa: F401  (fixtures)
from tests.test_places_manager import row

ONE, TWO = "a" * 64, "b" * 64
NEW_IMAGE = "sha256:" + "b" * 64
BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"


def store(manager, pid) -> Path:
    return manager.folder(pid) / "omp" / ".blobs"


def kept(manager, pid) -> dict[str, bytes]:
    folder = store(manager, pid)
    return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}


async def _off_with_new_image(manager, docker, pid):
    assert (await manager.turn_off(pid)).status == "done"
    docker.images[IMAGE] = NEW_IMAGE


async def _old_computer(rig, files):
    """A place that is on, its pictures in the container's own layer."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.pictures[manager.name(pid)] = files
    return manager, docker, pid


def _verbs(docker, name):
    return [c[0] for c in docker.calls if c[0] in ("cp", "rm") and any(name in a for a in c)]


async def test_a_new_start_takes_the_pictures_before_it_removes(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one", f"{ONE}.png": b"one", TWO: b"two"})
    await _off_with_new_image(manager, docker, pid)
    assert await manager.ensure_on(pid) == places.Outcome("ready", "renewed")
    assert kept(manager, pid) == {ONE: b"one", f"{ONE}.png": b"one", TWO: b"two"}
    assert _verbs(docker, manager.name(pid)) == ["cp", "rm"]
    assert [p.name for p in manager.folder(pid).iterdir() if p.name.startswith("pictures")] == []
    assert all(os.stat(store(manager, pid) / n).st_mode & 0o444 == 0o444 for n in kept(manager, pid))


@pytest.mark.parametrize("state", ["on", "paused"])
async def test_a_renewal_of_a_computer_that_holds_its_slot_takes_them(rig, state):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    if state == "paused":
        clock = rig[4]
        clock.forward(places.QUIET_PAUSE_S + 1)
        assert (await manager.pause(pid)).status == "done"
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one"}
    assert _verbs(docker, manager.name(pid)) == ["cp", "rm"]


async def test_twice_keeps_the_earlier_ones_and_a_new_computer_copies_nothing(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    assert (await manager.renew(pid)).status == "ready"
    # still an old image: the new computer has a folder of its own again
    docker.pictures[manager.name(pid)] = {TWO: b"two"}
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one", TWO: b"two"}
    docker.pictures[manager.name(pid)] = LINKED
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one", TWO: b"two"}


async def test_a_computer_that_never_had_a_picture_is_renewed(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    assert (await manager.renew(pid)).status == "ready"
    assert not store(manager, pid).exists()


async def test_a_copy_that_fails_keeps_the_old_computer_at_a_start(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    name = manager.name(pid)
    await _off_with_new_image(manager, docker, pid)
    docker.cp_fails = True
    assert await manager.ensure_on(pid) == places.Outcome("failed", "pictures_not_kept")
    assert docker.containers[name]["Image"] == IMAGE_ID and docker.pictures[name] == {ONE: b"one"}
    assert (await row(pid)).state == "failed"
    docker.cp_fails = False  # the next try heals it
    assert (await manager.ensure_on(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one"}


async def test_a_copy_that_fails_leaves_a_running_computer_as_it_is(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    docker.cp_fails = True
    before = len(docker.calls)
    assert await manager.renew(pid) == places.Outcome("refused", "pictures_not_kept")
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    assert not {"rm", "stop"} & {c[0] for c in docker.calls[before:]}


async def test_a_drain_changes_nothing(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    docker.drained = True
    assert (await manager.renew(pid)).status == "deferred"
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"


async def test_only_pictures_are_taken_and_no_link_is_followed(rig, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("secret")
    manager, docker, pid = await _old_computer(rig, {ONE: b"one", TWO: outside, "notes.jsonl": b"x"})
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one"} and not (store(manager, pid) / TWO).is_symlink()


async def test_a_picture_folder_that_is_a_link_is_never_written_through(rig, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    store(manager, pid).symlink_to(outside)
    assert await manager.renew(pid) == places.Outcome("refused", "pictures_not_kept")
    assert list(outside.iterdir()) == [] and docker.pictures[manager.name(pid)] == {ONE: b"one"}


async def test_deleting_the_chats_place_takes_the_pictures_with_it(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    assert (await manager.renew(pid)).status == "ready"
    (manager.folder(pid) / "pictures-part").mkdir()  # a copy that broke off
    assert (await manager.delete(pid)).status == "done"
    assert not store(manager, pid).exists() and not (manager.folder(pid) / "pictures-part").exists()


def test_the_computer_keeps_the_pictures_in_the_mounted_omp_folder():
    """What the entrypoint links is what MC fills and what is mounted."""
    script = (BRIDGE / "place-entrypoint.sh").read_text()
    assert re.search(r'ln -sT? sessions/\.blobs "\$AGENT_DIR/blobs"', script)
    assert 'AGENT_DIR="$OMP_HOME/profiles/$OMP_PROFILE/agent"' in script
    assert SESSIONS_TARGET == "/home/agent/.omp/profiles/mc-agent/agent/sessions"
