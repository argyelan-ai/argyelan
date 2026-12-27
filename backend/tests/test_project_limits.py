"""ADR-124: what a project may bring, and no way for a chat to get stuck.

Trees that are too deep or too large are built as git objects only and never
laid out: the real limits are asked of the objects alone, and the whole way
through the manager runs with limits so small that even a tree that slipped
through would be a handful of files."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid

import pytest

from app.services import places, project_base, project_copy
from tests.place_fakes import row
from tests.project_kit import git, make_repo
from tests.test_chat_core_write import _db
from tests.test_project_copy import NAME, _chosen, _ready, rig  # noqa: F401 — fixture used by name

SIZE = 1000


def _in(folder, *args, given=b""):
    return subprocess.run(["git", *args], cwd=folder, input=given, check=True, capture_output=True).stdout.decode().strip()


def _bare(rig):
    return rig.hub.root / f"{NAME}.git"


def _blob(rig, data=b"x"):
    return _in(_bare(rig), "hash-object", "-w", "--stdin", given=data)


def _tree(rig, *entries):
    """``(mode, type, hash, name)``; what a hash names need not be there."""
    return _in(_bare(rig), "mktree", "--missing", "-z",
               given=b"".join(f"{m} {t} {h}\t".encode() + n + b"\0" for m, t, h, n in entries))


def _nested(rig, depth):
    tree = _tree(rig, ("100644", "blob", _blob(rig), b"f"))
    for _ in range(depth - 1):
        tree = _tree(rig, ("040000", "tree", tree, b"d"))
    return tree


def _as_branch(rig, tree, branch="main"):
    env = {**os.environ, **{f"GIT_{who}_{what}": "a@example.invalid" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
    sha = subprocess.run(["git", "commit-tree", tree, "-m", "x"], cwd=_bare(rig), env=env, check=True,
                         capture_output=True, text=True).stdout.strip()
    _in(_bare(rig), "update-ref", f"refs/heads/{branch}", sha)


def _too_big(rig, tree) -> tuple[str, int]:
    with pytest.raises(project_base.TooBig) as said:
        project_base.measure(_bare(rig), tree)
    return said.value.what, said.value.most


def _nothing_left(rig, pid) -> bool:
    return not os.path.lexists(rig.copy(pid)) and not list(rig.manager.folder(pid).glob("project-part-*"))


# ── the measure: objects only ────────────────────────────────────────────


async def test_the_limits_let_the_measured_projects_through(rig):
    """The largest project measured: 7307 entries, 379 MB, 6 deep; another
    one is 11 deep with a path of 200."""
    b = project_base
    assert b.MAX_ENTRIES >= 5 * 7307 and b.MAX_BYTES >= 2 * (379 << 20) and b.MAX_FILE >= 100 << 20
    assert 22 <= b.MAX_DEPTH <= 40 and b.MAX_PATH >= 400 and b.MAX_NAME == 255
    project_base.measure(_bare(rig), "refs/heads/main")
    project_base.measure(_bare(rig), _nested(rig, b.MAX_DEPTH))


async def test_too_deep(rig):
    assert _too_big(rig, _nested(rig, project_base.MAX_DEPTH + 1)) == ("depth", project_base.MAX_DEPTH)


async def test_a_few_objects_that_are_a_great_many_files(rig):
    """11 trees of 10 names each: 10^11 files. The answer comes at once."""
    tree = _tree(rig, *[("100644", "blob", _blob(rig), b"%d" % i) for i in range(10)])
    for _ in range(10):
        tree = _tree(rig, *[("040000", "tree", tree, b"%d" % i) for i in range(10)])
    began = time.monotonic()
    assert _too_big(rig, tree) == ("files", project_base.MAX_ENTRIES)
    assert time.monotonic() - began < 20


async def test_a_great_many_folders_without_a_file(rig):
    tree = _tree(rig)
    for _ in range(11):
        tree = _tree(rig, *[("040000", "tree", tree, b"%d" % i) for i in range(10)])
    assert _too_big(rig, tree) == ("files", project_base.MAX_ENTRIES)


async def test_one_small_object_that_is_a_great_size(rig, monkeypatch):
    monkeypatch.setattr(project_base, "MAX_BYTES", 40 * SIZE)
    blob = _blob(rig, b"\0" * SIZE)  # on a disk each of them takes a block
    ten = _tree(rig, *[("100644", "blob", blob, b"%d" % i) for i in range(10)])
    assert _too_big(rig, ten) == ("size", 40 * SIZE)
    project_base.measure(_bare(rig), _tree(rig, *[("100644", "blob", blob, b"%d" % i) for i in range(9)]))


async def test_one_large_file_and_long_names(rig, monkeypatch):
    name = _tree(rig, ("100644", "blob", _blob(rig), b"n" * 256))
    assert _too_big(rig, name) == ("path", 255)
    tree = _tree(rig, ("100644", "blob", _blob(rig), b"f"))
    for _ in range(5):
        tree = _tree(rig, ("040000", "tree", tree, b"n" * 200))
    assert _too_big(rig, tree) == ("path", project_base.MAX_PATH)
    assert _too_big(rig, _tree(rig, ("100644", "blob", _blob(rig), b"n" * 100_000))) == ("path", 255)
    monkeypatch.setattr(project_base, "MAX_FILE", SIZE - 1)
    assert _too_big(rig, _tree(rig, ("100644", "blob", _blob(rig, b"x" * SIZE), b"f"))) == ("file", SIZE - 1)


# ── what the project's own attributes make of its files ──────────────────


def _laid_out(folder) -> int:
    """Every file by the blocks it takes, as the measure counts."""
    return sum(max(1, -(-os.lstat(os.path.join(at, f)).st_size // 4096)) * 4096
               for at, folders, files in os.walk(folder) if ".git" not in at.split(os.sep) for f in files)


IDS, LINES = b"$Id$" * 2000, b"\n" * 8000  # 8000 bytes each: two blocks as git holds them


@pytest.mark.parametrize("attributes,body,grown", [
    (b"* text eol=crlf", LINES, 16_000), (b"* ident", IDS, 94_000), (b"f working-tree-encoding=UTF-32", IDS, 32_004),
    (b"f working-tree-encoding=UTF-16", IDS, 16_002), (b"f text ident working-tree-encoding=UTF-32", IDS, 376_004),
    (b"[attr]sly ident\n* sly", IDS, 94_000)], ids=["eol", "ident", "utf32", "utf16", "both", "macro"])
@pytest.mark.parametrize("name", [b".gitattributes", b".GitAttributes"], ids=["own", "odd"])
async def test_files_that_grow_when_laid_out_count_as_they_will_be(rig, monkeypatch, attributes, body, grown, name):
    """``eol``, ``ident`` and encodings, on their own, together and through a
    macro; the odd name is git's own file only on a disk blind to case."""
    _as_branch(rig, _tree(rig, ("100644", "blob", _blob(rig, attributes + b"\n"), name),
                          ("100644", "blob", _blob(rig, body), b"f")))
    heeded = name == b".gitattributes"
    needs = 4096 + -(-(grown if heeded else 8000) // 4096) * 4096
    monkeypatch.setattr(project_base, "MAX_BYTES", needs + 4096)  # the byte order mark's room
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "ready"
    assert abs((rig.copy(pid) / "f").stat().st_size - (grown if heeded else 8000)) <= 4
    assert _laid_out(rig.copy(pid)) <= project_base.MAX_BYTES
    assert git(rig.copy(pid), "status", "--porcelain") == ""
    monkeypatch.setattr(project_base, "MAX_BYTES", needs - 4096)
    second = await rig.place()
    await rig.manager.projects.bring(second)
    assert ((await _asks(rig, second))["tooBig"] or {}).get("what") == "size" and _nothing_left(rig, second)
    monkeypatch.setattr(project_base, "MAX_BYTES", 1 << 30)
    if heeded:
        monkeypatch.setattr(project_base, "MAX_FILE", grown - 100)
        third = await rig.place()
        await rig.manager.projects.bring(third)
        assert (await _asks(rig, third))["tooBig"]["what"] == "file" and _nothing_left(rig, third)


# ── what git would take whole into memory ────────────────────────────────


@pytest.mark.parametrize("how", ["one", "nested", "links"])
async def test_attributes_beyond_a_megabyte_are_refused_before_git_reads_them(rig, monkeypatch, how):
    """git holds every ``.gitattributes`` on the way to a file, 20 to 30 times its size."""
    assert project_base.MAX_ATTRIBUTES == 1 << 20
    monkeypatch.setattr(project_base, "MAX_ATTRIBUTES", 2900)
    monkeypatch.setattr(project_base, "_grown", lambda *a: pytest.fail("git was asked for the attributes"))
    size = 2901 if how == "one" else 970
    own = ("120000" if how == "links" else "100644", "blob", _blob(rig, b"a a\n" * (size // 4) + b"#" * (size % 4)), b".gitattributes")
    tree = _tree(rig, own)
    for _ in range(0 if how == "one" else 2):
        tree = _tree(rig, own, ("040000", "tree", tree, b"d"))
    assert _too_big(rig, tree) == ("attributes", 2900)
    monkeypatch.undo()
    project_base.measure(_bare(rig), tree)


async def test_a_link_longer_than_any_path_is_refused(rig):
    def link(size):
        return _tree(rig, ("120000", "blob", _blob(rig, b"x" * size), b"l"))

    project_base.measure(_bare(rig), link(project_base.MAX_LINK))
    assert _too_big(rig, link(project_base.MAX_LINK + 1)) == ("path", project_base.MAX_LINK)


async def test_one_folder_too_large_to_read_is_refused_before_it_is_read(rig, monkeypatch):
    assert project_base.MAX_OBJECT >= project_base.MAX_ENTRIES * (project_base.MAX_NAME + 28)
    tree = _tree(rig, *[("100644", "blob", _blob(rig), b"%04d" % i) for i in range(100)])  # 100 * 32 bytes
    monkeypatch.setattr(project_base, "MAX_OBJECT", 3200)
    project_base.measure(_bare(rig), tree)
    monkeypatch.setattr(project_base, "MAX_OBJECT", 3199)
    assert _too_big(rig, tree) == ("files", project_base.MAX_ENTRIES)


async def test_words_of_attributes_are_not_piled_up(rig, monkeypatch):
    """A long value comes back for each file: read one at a time, never kept."""
    monkeypatch.setattr(project_base, "_run", lambda *a, **k: pytest.fail("the answer was collected"))
    value = b"x" * 1500
    tree = _tree(rig, ("100644", "blob", _blob(rig, b"* working-tree-encoding=" + value + b" eol=" + value[:400] + b"\n"),
                       b".gitattributes"), *[("100644", "blob", _blob(rig, b"y" * 1000), b"%03d" % i) for i in range(300)])
    monkeypatch.setattr(project_base, "MAX_BYTES", 302 * 8192)
    project_base.measure(_bare(rig), tree)
    monkeypatch.setattr(project_base, "MAX_BYTES", 302 * 8192 - 1)
    assert _too_big(rig, tree)[0] == "size"


@pytest.mark.skipif(sys.platform != "linux", reason="macOS does not limit the memory of a process")
async def test_every_git_has_a_ceiling_for_its_memory():
    def takes(size):
        return subprocess.run(project_base.limited([sys.executable, "-c", f"bytearray({size})"]), capture_output=True).returncode

    assert takes(1 << 20) == 0 and takes(project_base.GIT_MEMORY + 1) != 0


async def test_and_none_goes_without(rig, monkeypatch):
    import asyncio as aio

    seen = []
    real_popen, real_exec = subprocess.Popen, aio.create_subprocess_exec

    class Popen(real_popen):
        def __init__(self, argv, *a, **k):
            seen.append(list(argv))
            super().__init__(argv, *a, **k)

    async def spawned(*argv, **k):
        seen.append(list(argv))
        return await real_exec(*argv, **k)

    pid = await rig.place()
    rig.hub.said[NAME]  # everything of GitHub's side is made
    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(aio, "create_subprocess_exec", spawned)
    await rig.manager.projects.bring(pid)
    await rig.manager.projects.bases.sound(rig.repo.id, "main")
    assert (await row(pid)).copy_state == "ready"
    work = [a for a in seen if {"fetch", "reset", "ls-tree", "cat-file", "rev-parse", "show", "pack-objects"} & set(a)]
    assert len(work) >= 8 and all(a[:2] == ["sh", "-c"] and "ulimit -v" in a[2] for a in work), work


async def test_a_project_with_encodings_and_line_ends_is_laid_out_as_its_authors_want(rig):
    """And the agent finds nothing changed in it, also once every file is read anew."""
    work = rig.hub.work(NAME)
    (work / ".gitattributes").write_bytes(b"*.rc text working-tree-encoding=UTF-16LE-BOM eol=crlf\n*.bat text eol=crlf\n*.x filter=lfs\n")
    (work / "a.rc").write_bytes(b"\xff\xfe" + "one\r\ntwo \u00e4\r\n".encode("utf-16-le"))
    (work / "b.bat").write_bytes(b"echo\r\n")
    (work / "c.x").write_bytes(b"pointer\n")
    rig.hub.commit(NAME)
    copy = rig.copy(await _ready(rig))
    for name in ("a.rc", "b.bat", "c.x"):
        assert (copy / name).read_bytes() == (work / name).read_bytes(), name
        os.utime(copy / name, (1, 1))  # git has to look inside
    assert git(copy, "status", "--porcelain") == ""


# ── what the chat gets ───────────────────────────────────────────────────


async def _asks(rig, pid):
    """The view's project, for the chat of this place."""
    from sqlmodel import select

    from app.models.chat_record import Chat

    async with _db() as s:
        return await project_copy.project_view(s, (await s.exec(select(Chat).where(Chat.place_id == pid))).one())


@pytest.mark.parametrize("limit,most,what", [("MAX_ENTRIES", 2, "files"), ("MAX_DEPTH", 1, "depth"), ("MAX_BYTES", 5000, "size"),
                                             ("MAX_FILE", 2, "file"), ("MAX_PATH", 7, "path")])
async def test_too_big_is_said_waits_and_leaves_nothing(rig, monkeypatch, limit, most, what):
    monkeypatch.setattr(project_base, limit, most)
    laid_out = []
    real = project_base._git
    monkeypatch.setattr(project_base, "_git", lambda folder, *a: laid_out.append(a[0]) or real(folder, *a))
    pid = await rig.place()
    assert (await rig.manager.ensure_on(pid)).reason == "project_fetching"
    await rig.manager.projects.settled()
    assert "reset" not in laid_out and _nothing_left(rig, pid)
    project = await _asks(rig, pid)
    assert (project["copy"], project["why"], project["tooBig"]) == ("unreachable", "project_too_big", {"what": what, "most": most})
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_too_big")
    assert rig.manager.projects.bases.folder(rig.repo.id).exists(), "the base is whole"
    assert await rig.manager.projects.change(pid, None) is None
    await rig.manager.projects.settled()
    assert (await rig.manager.ensure_on(pid)).status == "ready"


async def test_too_big_by_githubs_word_even_beside_an_earlier_state(rig):
    await _ready(rig)
    said = rig.hub.said[NAME]
    rig.hub.said[NAME] = project_base.Said(said.main, said.public, project_base.MAX_KB + 1, said.branches)
    pid = await rig.place()
    fetches = rig.hub.fetches
    await rig.manager.projects.bring(pid)
    assert rig.hub.fetches == fetches
    assert (await _asks(rig, pid))["tooBig"] == {"what": "size", "most": project_base.MAX_KB * 1024}


async def test_the_reason_goes_with_the_next_try(rig):
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert ((p := await _asks(rig, pid))["why"], p["tooBig"]) == ("github_unreachable", None)
    rig.hub.down = False
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    assert ((p := await _asks(rig, pid))["copy"], p["why"], p["tooBig"]) == ("ready", None, None)


# ── no dead end ──────────────────────────────────────────────────────────


def _beside(rig, pid):
    return sorted(p for p in rig.copy(pid).parent.iterdir() if p.name.startswith("project-before-"))


@pytest.mark.parametrize("what", ["link", "broken link", "file"])
async def test_something_else_in_the_copys_place_is_laid_aside(rig, tmp_path, what):
    pid = await _ready(rig)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "keep").write_text("k")
    shutil.rmtree(rig.copy(pid))
    if what == "file":
        rig.copy(pid).write_text("the agent's words")
    else:
        os.symlink(tmp_path / ("outside" if what == "link" else "nowhere"), rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_fetching"), "nothing is lost"
    await rig.manager.projects.settled()
    assert (rig.copy(pid) / "README.md").exists() and not rig.copy(pid).is_symlink()
    (aside,) = _beside(rig, pid)
    assert aside.read_text() == "the agent's words" if what == "file" else aside.is_symlink()
    assert os.listdir(tmp_path / "outside") == ["keep"]
    assert rig.handed == [1, 1] and (await rig.manager.ensure_on(pid)).status == "ready"


async def test_a_link_slipped_in_during_the_copy(rig, tmp_path, monkeypatch):
    pid = await _ready(rig)
    (tmp_path / "outside").mkdir()
    shutil.rmtree(rig.copy(pid))
    real = project_base.make_copy

    def swap(*args):
        made = real(*args)
        os.symlink(tmp_path / "outside", rig.copy(pid))
        return made

    monkeypatch.setattr(project_base, "make_copy", swap)
    await rig.manager.ensure_on(pid)
    await rig.manager.projects.settled()
    assert not os.listdir(tmp_path / "outside")
    monkeypatch.setattr(project_base, "make_copy", real)
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    assert (await rig.manager.ensure_on(pid)).status == "ready" and (rig.copy(pid) / "README.md").exists()


async def test_moved_work_stays_where_its_agent_put_it(rig):
    pid = await _ready(rig)
    (rig.copy(pid) / "mine").write_text("not sent")
    site = rig.copy(pid).parent / "site"
    os.rename(rig.copy(pid), site)
    os.symlink("site", rig.copy(pid))
    await rig.manager.ensure_on(pid)
    await rig.manager.projects.settled()
    assert (site / "mine").read_text() == "not sent" and not (rig.copy(pid) / "mine").exists()
    assert (await row(pid)).copy_state == "ready"


async def _stranded(rig) -> uuid.UUID:
    """It ran, its repository was disconnected, and its agent removed the copy."""
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert (await rig.manager.turn_off(pid, operator=True)).status == "done"
    await rig.manager._set(pid, repo_id=None)
    async with _db() as s:
        old = await s.get(type(rig.repo), rig.repo.id)
        await s.delete(old)
        await s.commit()
    shutil.rmtree(rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)).status == "waiting"
    await rig.manager.projects.settled()
    assert ((p := await _asks(rig, pid))["copy"], p["why"]) == ("unreachable", "project_disconnected")
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_unreachable")
    return pid


async def test_disconnected_and_gone_another_project(rig):
    pid = await _stranded(rig)
    other = await make_repo("acme/handbook")
    rig.hub.make("acme/handbook", {"book.md": "b"})
    assert await rig.manager.projects.change(pid, await _chosen(rig, other)) is None
    await rig.manager.projects.settled()
    assert (rig.copy(pid) / "book.md").exists() and (await rig.manager.ensure_on(pid)).status == "ready"


async def test_disconnected_and_gone_connected_again(rig):
    pid = await _stranded(rig)
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "unreachable"
    again = await make_repo(NAME)
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    r = await row(pid)
    assert (r.copy_state, r.repo_id) == ("ready", again.id) and (await rig.manager.ensure_on(pid)).status == "ready"


async def test_a_folder_the_agent_made_while_mc_copied(rig, monkeypatch):
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    shutil.rmtree(rig.copy(pid))
    real = project_base.make_copy

    def meanwhile(*args):
        made = real(*args)
        rig.copy(pid).mkdir()
        (rig.copy(pid) / "mine").write_text("work")
        return made

    monkeypatch.setattr(project_base, "make_copy", meanwhile)
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    seen = await _asks(rig, pid)
    assert (seen["copy"], seen["why"]) == ("ready", None) and (rig.copy(pid) / "mine").read_text() == "work"
    assert not list(rig.manager.folder(pid).glob("project-part-*"))


@pytest.mark.parametrize("how", ["again", "other", "none"])
async def test_a_folder_the_agent_made_after_the_copy_failed(rig, how):
    """Either button finds it, says so and takes the card away."""
    pid = await _stranded(rig)
    rig.copy(pid).mkdir()
    projects = rig.manager.projects
    if how == "again":
        assert await projects.fetch_again(pid) is None
    else:
        other = await make_repo("acme/handbook")
        assert await projects.change(pid, await _chosen(rig, other) if how == "other" else None) == "copy_exists"
    await projects.settled()
    seen = await _asks(rig, pid)
    assert (seen["copy"], seen["why"], seen["name"]) == ("ready", None, "website")


# ── what an ended process left in the base ───────────────────────────────

LEFT = ["config.lock", "shallow.lock", "packed-refs.lock", "HEAD.lock", "refs/heads/b-x.lock", "objects/maintenance.lock"]


def _leave(rig, name, age):
    path = rig.manager.projects.bases.folder(rig.repo.id) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    os.utime(path, (time.time() - age,) * 2)
    return path


@pytest.mark.parametrize("name", LEFT)
async def test_a_lock_nobody_holds_any_more_goes(rig, name):
    await _ready(rig)
    path = _leave(rig, name, project_base.LOCK_LEFT_S + 5)
    rig.hub.make(NAME, {"newer": "n"})
    rig.hub.make(NAME, {"r": "r"}, branch="redesign")
    assert (rig.copy(await _ready(rig, branch="redesign")) / "r").exists()
    assert (rig.copy(await _ready(rig)) / "newer").exists() and not path.exists()


async def test_a_lock_somebody_may_still_hold_stays(rig, monkeypatch, tmp_path):
    await _ready(rig)
    young, old = _leave(rig, "config.lock", 5), _leave(rig, "HEAD.lock", project_base.LOCK_LEFT_S + 5)
    base = young.parent
    assert project_base.LOCK_LEFT_S >= project_base.FETCH_WAIT_S
    monkeypatch.setattr(project_base, "_git_works_in", lambda folder: True)
    project_base.clear_locks(base)
    assert young.exists() and old.exists()
    monkeypatch.undo()
    project_base.clear_locks(base)
    assert young.exists() and not old.exists()


def test_who_works_in_a_base_is_read_from_proc(tmp_path):
    base, proc = tmp_path / "base.git", tmp_path / "proc"
    base.mkdir()
    for pid, comm, cwd in (("1", "python3", base), ("2", "git", tmp_path)):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "comm").write_text(comm + "\n")
        os.symlink(cwd, proc / pid / "cwd")
    assert project_base._git_works_in(base, proc) is False
    (proc / "2" / "cwd").unlink()
    os.symlink(base, proc / "2" / "cwd")
    assert project_base._git_works_in(base, proc) is True
    assert project_base._git_works_in(base, tmp_path / "none") is False


# ── a copy that fails ────────────────────────────────────────────────────


async def test_tidying_up_never_holds_the_event_loop(rig, monkeypatch):
    loop, where = threading.get_ident(), []
    for module, name in ((shutil, "rmtree"), (places, "_remove_tree")):
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, _r=real, **k: where.append(threading.get_ident()) or _r(*a, **k))
    real_copy = project_base.make_copy

    def breaks(*args):
        real_copy(*args)
        raise project_base.CopyFailed("git_reset_TimeoutExpired")

    monkeypatch.setattr(project_base, "make_copy", breaks)
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert _nothing_left(rig, pid) and where and loop not in where
    assert (await _asks(rig, pid))["why"] == "copy_failed"


async def test_a_branch_that_cannot_be_laid_out_keeps_the_base(rig):
    """Another chat of the project still gets its copy while GitHub is away."""
    await _ready(rig)
    inner = _tree(rig, ("100644", "blob", _blob(rig), b"config"))
    _as_branch(rig, _tree(rig, ("040000", "tree", inner, b".git")), "bad")
    bad = await rig.place(branch="bad")
    await rig.manager.projects.bring(bad)
    assert (await _asks(rig, bad))["why"] == "copy_failed" and _nothing_left(rig, bad)
    rig.hub.down = True
    await _ready(rig)


async def test_a_base_that_cannot_be_read_goes(rig):
    await _ready(rig)
    base = rig.manager.projects.bases.folder(rig.repo.id)
    assert await rig.manager.projects.bases.sound(rig.repo.id, "main") is True
    blob = git(rig.hub.work(NAME), "rev-parse", "HEAD:README.md")
    for left in [base / "objects" / blob[:2] / blob[2:], *(base / "objects/pack").glob("*.pack")]:
        if left.exists():
            left.chmod(0o600)
            left.write_bytes(left.read_bytes()[:-30] + b"\0" * 30)
    assert await rig.manager.projects.bases.sound(rig.repo.id, "main") is False
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "unreachable" and not base.exists()
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"
