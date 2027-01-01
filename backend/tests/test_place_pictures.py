"""ADR-121 §7: the pictures of a chat outlive its computer. omp keeps them in
its ``agent/blobs``; a computer from before has them in its own layer, so MC
copies them into the chat's omp folder before it removes that computer."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import stat
import tarfile
from pathlib import Path

import pytest

from app.services import docker_gateway, place_pictures, places
from app.services.place_template import SESSIONS_TARGET
from tests.place_fakes import IMAGE, IMAGE_ID, HardLink, Link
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
    docker.pictures[manager.name(pid)] = Link()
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


async def test_deleting_the_chats_place_takes_the_pictures_with_it(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    assert (await manager.renew(pid)).status == "ready"
    (manager.folder(pid) / "pictures-part").mkdir()  # a copy that broke off
    assert (await manager.delete(pid)).status == "done"
    assert not store(manager, pid).exists() and not (manager.folder(pid) / "pictures-part").exists()


def test_the_computer_keeps_the_pictures_in_the_mounted_omp_folder():
    """What the entrypoint links is what MC fills and what is mounted."""
    script = (BRIDGE / "place-entrypoint.sh").read_text()
    assert f'ln -sT {place_pictures.LINK} "$link"' in script
    assert 'agent="$OMP_HOME/profiles/$OMP_PROFILE/agent"' in script
    assert SESSIONS_TARGET == "/home/agent/.omp/profiles/mc-agent/agent/sessions"


# ── no state of the picture folders stops a chat ────────────────────────────


def _as_file(path, outside):
    path.write_text("mine")


def _as_link(path, outside):
    path.symlink_to(outside)


def _as_dead_link(path, outside):
    path.symlink_to(outside / "nowhere")


def _with_a_folder_at_a_name(path, outside):
    (path / ONE).mkdir(parents=True)
    (path / ONE / "mine").write_text("mine")


def _with_a_link_at_a_name(path, outside):
    path.mkdir()
    (path / ONE).symlink_to(outside / "secret")


@pytest.mark.parametrize("foreign", [_as_file, _as_link, _as_dead_link, _with_a_folder_at_a_name,
                                     _with_a_link_at_a_name])
async def test_a_foreign_thing_is_put_aside_and_the_chat_starts(rig, tmp_path, caplog, foreign):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    foreign(store(manager, pid), outside)
    await _off_with_new_image(manager, docker, pid)
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert (await manager.ensure_on(pid)).status == "ready"
    assert (store(manager, pid) / ONE).read_bytes() == b"one" and not (store(manager, pid) / ONE).is_symlink()
    assert [p.name for p in outside.iterdir()] == ["secret"] and (outside / "secret").read_text() == "secret"
    aside = [p for p in (manager.folder(pid) / "omp").rglob("aside-*")]
    assert len(aside) == 1, "kept, not deleted"
    assert "place_pictures_put_aside" in caplog.text


@pytest.mark.parametrize("closed", ["omp", "omp/.blobs"])
@pytest.mark.parametrize("mode", [0o500, 0o000])
async def test_a_folder_the_computer_closed_is_opened_again(rig, closed, mode):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    store(manager, pid).mkdir()
    (store(manager, pid) / TWO).write_bytes(b"earlier")
    (manager.folder(pid) / closed).chmod(mode)
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one", TWO: b"earlier"}


async def test_closed_folders_stop_neither_the_renewal_nor_the_delete(rig):
    files = {ONE: b"one", "sub": {"deeper": {TWO: b"x"}}}
    manager, docker, pid = await _old_computer(rig, files)
    assert (await manager.renew(pid)).status == "ready"
    docker.pictures[manager.name(pid)] = files
    assert (await manager.renew(pid)).status == "ready"  # nothing of the first copy is in the way
    mine = manager.folder(pid) / "omp" / "mine" / "deeper"
    mine.mkdir(parents=True)
    (mine / "file").write_text("x")
    mine.chmod(0o500)
    mine.parent.chmod(0o000)
    assert (await manager.delete(pid)).status == "done"
    assert not (manager.folder(pid) / "omp").exists()


# ── only the real sessions/.blobs counts as kept ────────────────────────────


@pytest.mark.parametrize("target", ["/home/agent/elsewhere", "sessions/.blobs/../../x", "blobs2"])
async def test_a_link_somewhere_else_is_followed(rig, target):
    manager, docker, pid = await _old_computer(rig, Link(target, {ONE: b"one"}))
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one"}


async def test_the_right_link_to_a_store_that_is_no_folder_is_followed(rig, tmp_path):
    manager, docker, pid = await _old_computer(rig, Link(files={ONE: b"one"}))
    store(manager, pid).symlink_to(tmp_path / "in-the-computer")
    assert (await manager.renew(pid)).status == "ready"
    assert not store(manager, pid).is_symlink() and kept(manager, pid) == {ONE: b"one"}


async def test_the_right_link_to_the_real_store_copies_nothing(rig):
    manager, docker, pid = await _old_computer(rig, Link(files={ONE: b"one"}))
    store(manager, pid).mkdir()
    assert (await manager.renew(pid)).status == "ready"
    assert [c[1].rsplit("/", 1)[-1] for c in docker.calls if c[0] == "cp"] == ["blobs"]


@pytest.mark.parametrize("found", [Link("blobs"), Link("/nowhere", None)])
async def test_a_link_that_leads_nowhere_stops_nothing(rig, caplog, found):
    manager, docker, pid = await _old_computer(rig, found)
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert (await manager.renew(pid)).status == "ready"
    assert "place_pictures_link_leads_nowhere" in caplog.text


# ── size and time ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["too_large", "too_slow"])
async def test_more_than_the_limit_keeps_what_fits_and_says_so(rig, caplog, monkeypatch, how):
    manager, docker, pid = await _old_computer(rig, {ONE: b"1" * 600, TWO: b"2" * 9000})
    if how == "too_large":
        monkeypatch.setattr(place_pictures, "MAX_BYTES", 4096)
    else:
        docker.cp_slow = 4096
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"1" * 600}, "the whole ones, never a half one"
    assert f"why={how}" in caplog.text and "place_pictures_cut" in caplog.text


async def test_nothing_at_all_in_time_is_docker_not_answering(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})

    async def silent(source, dest, limit, seconds):
        dest.write_bytes(b"")
        return place_pictures.Archive(-9, "", "too_slow")

    manager._archive = silent
    assert await manager.renew(pid) == places.Outcome("refused", "pictures_not_kept")
    assert docker.status(manager.name(pid)) == "running"


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """A ``docker`` on the PATH, so the real stream is what runs."""
    def make(body: str) -> None:
        path = tmp_path / "bin" / "docker"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        monkeypatch.setenv("PATH", f"{path.parent}:{os.environ['PATH']}")

    return make


async def test_the_real_stream_stops_at_the_size_and_at_the_time(tmp_path, fake_cli):
    out = tmp_path / "out"
    fake_cli("head -c 5000 /dev/zero")
    got = await place_pictures.docker_archive("c:/p", out, 10_000, 30)
    assert (got.returncode, got.cut, out.stat().st_size) == (0, None, 5000)
    fake_cli("exec cat /dev/zero")
    got = await place_pictures.docker_archive("c:/p", out, 10_000, 30)
    assert (got.cut, out.stat().st_size) == ("too_large", 10_000)
    fake_cli("echo some; exec sleep 30")
    got = await asyncio.wait_for(place_pictures.docker_archive("c:/p", out, 10_000, 0.5), 10)
    assert (got.cut, out.read_bytes()) == ("too_slow", b"some\n")
    fake_cli("echo 'Error: no' >&2; exit 1")
    got = await place_pictures.docker_archive("c:/p", out, 10_000, 30)
    assert got.returncode == 1 and "Error: no" in got.stderr


async def test_a_fast_stream_that_is_broken_off_ends(fake_cli):
    """The pipe is read to its end: a full one would keep the process, and the
    place's lock with it, for ever."""
    fake_cli("exec cat /dev/zero")
    for _ in range(5):
        got = await asyncio.wait_for(place_pictures.docker_archive("c:/p", Path("/dev/null"), 10**12, 0.3), 10)
        assert got.cut == "too_slow"


class _FakeStream:
    def __init__(self, chunks: list[bytes]):
        self.chunks = list(chunks)

    async def read(self, _n: int = -1) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


class _FakeProcess:
    def __init__(self, chunks: list[bytes], returncode: int | None):
        self.stdout = _FakeStream(chunks)
        self.stderr = _FakeStream([])
        self.returncode = returncode
        self.killed = False
        self.communicated = False

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def communicate(self) -> tuple[bytes, bytes]:
        self.communicated = True
        return b"", b""


async def test_the_size_limit_counts_all_chunks_together(tmp_path, monkeypatch):
    out = tmp_path / "out"
    proc = _FakeProcess([b"a" * 6, b"b" * 6], 0)

    async def subprocess(args, **kwargs):
        return proc

    monkeypatch.setattr(docker_gateway, "create_subprocess", subprocess)
    got = await place_pictures.docker_archive("c:/p", out, 10, 30)
    assert got.cut == "too_large"
    assert out.stat().st_size == 10


async def test_docker_archive_runs_docker_cp_to_stdout(tmp_path, monkeypatch):
    out = tmp_path / "out"
    proc = _FakeProcess([], 0)
    seen = []

    async def subprocess(args, **kwargs):
        seen.append((args, kwargs))
        return proc

    monkeypatch.setattr(docker_gateway, "create_subprocess", subprocess)
    got = await place_pictures.docker_archive("c:/p", out, 10, 30)
    assert got.cut is None
    assert [call[0] for call in seen] == [["cp", "c:/p", "-"]]
    assert seen[0][1]["stdout"] == asyncio.subprocess.PIPE
    assert seen[0][1]["stderr"] == asyncio.subprocess.PIPE


async def test_a_stopped_copy_ends_the_program_still_running(tmp_path, monkeypatch):
    out = tmp_path / "out"
    proc = _FakeProcess([b"a" * 20], None)

    async def subprocess(args, **kwargs):
        return proc

    monkeypatch.setattr(docker_gateway, "create_subprocess", subprocess)
    got = await place_pictures.docker_archive("c:/p", out, 10, 30)
    assert got.cut == "too_large"
    assert proc.killed and proc.communicated


async def test_both_copies_get_the_time_limit(tmp_path, monkeypatch):
    folder = tmp_path / "folder"
    calls = []

    def tar_with_link(path: Path) -> None:
        with tarfile.open(path, "w") as tar:
            info = tarfile.TarInfo("blobs")
            info.type, info.linkname = tarfile.SYMTYPE, "elsewhere"
            tar.addfile(info)

    def empty_tar(path: Path) -> None:
        with tarfile.open(path, "w"):
            pass

    async def copy(source, dest, limit, seconds):
        calls.append((source, limit, seconds))
        (tar_with_link if len(calls) == 1 else empty_tar)(dest)
        return place_pictures.Archive(0)

    monkeypatch.setattr(place_pictures, "MAX_BYTES", 9876)
    monkeypatch.setattr(place_pictures, "MAX_SECONDS", 12.5)
    assert await place_pictures.keep(copy, "c", folder, places.PLACE_UID,
                                     lambda path: shutil.rmtree(path, ignore_errors=True))
    assert len(calls) == 2
    assert [call[1:] for call in calls] == [(9876, 12.5), (9876, 12.5)]


# ── only real files are read ────────────────────────────────────────────────


def _tar_of(tmp_path, files: dict[str, bytes]) -> Path:
    tar = tmp_path / "t.tar"
    with tarfile.open(tar, "w") as t:
        for name, content in files.items():
            info = tarfile.TarInfo(f"blobs/{name}")
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return tar


async def test_a_link_to_itself_and_a_second_name_of_it_stop_nothing(rig):
    name = Path(f"blobs/{ONE}")
    manager, docker, pid = await _old_computer(rig, {ONE: Path(ONE), TWO: HardLink(ONE), str(name.name) + ".png": HardLink(ONE),
                                                     "c" * 64: b"c"})
    await _off_with_new_image(manager, docker, pid)
    assert (await manager.ensure_on(pid)).status == "ready"
    assert kept(manager, pid) == {"c" * 64: b"c"}


async def test_many_second_names_take_the_space_of_one_picture(rig, monkeypatch):
    files = {ONE: b"x" * 10_000, **{f"{ONE}.{n}": HardLink(ONE) for n in range(200)}}
    manager, docker, pid = await _old_computer(rig, files)
    monkeypatch.setattr(place_pictures, "MAX_BYTES", 200_000)
    assert (await manager.renew(pid)).status == "ready"
    found = list(store(manager, pid).iterdir())
    assert len(found) == 201 and len({p.stat().st_ino for p in found}) == 1


async def test_a_second_name_that_cannot_be_made_is_left_out(rig, monkeypatch):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one", f"{ONE}.png": HardLink(ONE), TWO: b"two"})

    def refused(*args, **kwargs):
        raise OSError(95, "not supported")

    monkeypatch.setattr(os, "link", refused)
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one", TWO: b"two"}


@pytest.mark.parametrize("limit,value,why", [("MAX_BYTES", 4096, "too_large"), ("MAX_ENTRIES", 2, "too_many")])
def test_what_is_written_and_read_is_limited(tmp_path, monkeypatch, limit, value, why):
    tar = _tar_of(tmp_path, {ONE: b"1" * 600, TWO: b"2" * 9000, "c" * 64: b"3"})
    (tmp_path / "omp").mkdir()
    monkeypatch.setattr(place_pictures, limit, value)
    assert place_pictures._take(tar, tmp_path / "omp", tmp_path / "tmp", places.PLACE_UID) == why
    found = {p.name for p in (tmp_path / "omp" / ".blobs").iterdir()}
    assert found == ({ONE} if why == "too_large" else {ONE, TWO})


def test_the_take_limit_counts_the_sum_of_all_pictures(tmp_path, monkeypatch):
    tar = _tar_of(tmp_path, {ONE: b"1" * 600, TWO: b"2" * 600})
    (tmp_path / "omp").mkdir()
    monkeypatch.setattr(place_pictures, "MAX_BYTES", 1000)
    assert place_pictures._take(tar, tmp_path / "omp", tmp_path / "tmp", places.PLACE_UID) == "too_large"
    assert {p.name for p in (tmp_path / "omp" / ".blobs").iterdir()} == {ONE}


async def test_a_limit_met_while_taking_is_said(rig, caplog, monkeypatch):
    manager, docker, pid = await _old_computer(rig, {ONE: b"1", TWO: b"2"})
    monkeypatch.setattr(place_pictures, "MAX_ENTRIES", 2)  # the folder itself is one
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert (await manager.renew(pid)).status == "ready"
    assert "place_pictures_cut" in caplog.text and "why=too_many" in caplog.text


@pytest.mark.parametrize("error", [RecursionError, ValueError, KeyError])
async def test_anything_unforeseen_while_taking_ends_in_order(rig, caplog, monkeypatch, error):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})

    def broken(*args):
        raise error("unforeseen")

    monkeypatch.setattr(place_pictures, "_take", broken)
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert await manager.renew(pid) == places.Outcome("refused", "pictures_not_kept")
        await _off_with_new_image(manager, docker, pid)
        assert await manager.ensure_on(pid) == places.Outcome("failed", "pictures_not_kept")
    assert (await row(pid)).state == "failed"
    assert docker.pictures[manager.name(pid)] == {ONE: b"one"} and error.__name__ in caplog.text


# ── broken off, owner and rights ────────────────────────────────────────────


async def test_the_backend_died_while_copying(rig):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one"})
    part = manager.folder(pid) / "pictures-part"
    part.mkdir()
    (part / "blobs.tar").write_bytes(b"half")
    (part / "one").write_bytes(b"half")
    assert (await manager.renew(pid)).status == "ready"
    assert kept(manager, pid) == {ONE: b"one"} and not part.exists()


async def test_a_computer_that_is_gone_is_renewed(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    await manager._set(pid, state="paused")  # "on" asks its daemon first, and nobody answers
    del docker.containers[manager.name(pid)]
    assert (await manager.renew(pid)).status == "ready"


async def test_the_copies_belong_to_the_agent_and_it_can_read_them(rig, monkeypatch):
    manager, docker, pid = await _old_computer(rig, {ONE: b"one", f"{ONE}.png": HardLink(ONE)})
    owned = {}
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owned.__setitem__(os.fstat(fd).st_ino, (uid, gid)))
    before = os.umask(0o077)
    try:
        assert (await manager.renew(pid)).status == "ready"
    finally:
        os.umask(before)
    assert kept(manager, pid) == {ONE: b"one", f"{ONE}.png": b"one"}
    assert (store(manager, pid) / ONE).stat().st_ino == (store(manager, pid) / f"{ONE}.png").stat().st_ino
    for path in (store(manager, pid), store(manager, pid) / ONE, store(manager, pid) / f"{ONE}.png"):
        assert owned[path.stat().st_ino] == (places.PLACE_UID, places.PLACE_UID), path
    assert stat.S_IMODE((store(manager, pid) / ONE).stat().st_mode) == 0o644


def test_an_omp_folder_that_is_a_link_is_never_written_through(tmp_path):
    outside, tar = tmp_path / "outside", tmp_path / "t.tar"
    outside.mkdir()
    (tmp_path / "omp").symlink_to(outside)
    source = tmp_path / ONE
    source.write_bytes(b"one")
    with tarfile.open(tar, "w") as t:
        t.add(source, f"blobs/{ONE}")
    with pytest.raises(OSError):
        place_pictures._take(tar, tmp_path / "omp", tmp_path / "tmp", places.PLACE_UID)
    assert list(outside.iterdir()) == []
