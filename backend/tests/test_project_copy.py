"""ADR-124: a chat's own copy of a GitHub project, made once by MC before the
place starts. Real git against repositories on this disk; the place manager
runs against the stand-ins of ``place_fakes``."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil

import fakeredis.aioredis
import pytest

from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.models.repo import Repo
from app.services import place_disk, places, project_base, project_copy
from app.services.harness_compat import OMP_STREAM_IDLE_TIMEOUT_ENV
from app.services.sealed_places import journal_environment
from app.services.secrets_helper import upsert_secret_by_key
from tests.place_fakes import MODEL_ID, build, make_place, make_runtime, row
from tests.project_kit import KEY, git, hub, make_repo, with_hub
from tests.test_chat_core_write import _db

NAME = "acme/website"


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    manager, docker, _daemon, _guard, clock = build(tmp_path, redis=redis)
    rig = type("Rig", (), {})()
    rig.manager, rig.docker, rig.clock, rig.redis, rig.tmp = manager, docker, clock, redis, tmp_path
    rig.hub = hub(tmp_path, monkeypatch)
    rig.hub.make(NAME, {"README.md": "one", "src/a.py": "a", "src/b.py": "b"})
    with_hub(manager, rig.hub, tmp_path)
    rig.repo = await make_repo(NAME)
    rig.runtime = await make_runtime()
    rig.handed = []

    async def hand_over():
        rig.handed.append(1)

    monkeypatch.setattr(manager, "hand_over_waiting", hand_over)

    async def place(branch="main", **kw):
        return await make_place(rig.runtime, **{"repo_id": rig.repo.id, "project_name": NAME, "project_branch": branch,
                                                "copy_state": "fetching", **kw})

    rig.place = place
    rig.copy = lambda pid: manager.folder(pid) / "work" / "project"
    yield rig
    await manager.projects.settled()
    await redis.aclose()


async def _ready(rig, **kw):
    pid = await rig.place(**kw)
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "ready"
    return pid


def _everything(folder) -> bytes:
    found = []
    for at, folders, files in os.walk(folder):
        found += [n.encode() for n in (*folders, *files)]
        found += [open(os.path.join(at, n), "rb").read() for n in files if not os.path.islink(os.path.join(at, n))]
    return b"\n".join(found)


# ── the copy ─────────────────────────────────────────────────────────────


async def test_the_copy_is_the_projects_files_and_the_agents_own(rig, monkeypatch):
    owned = {}
    monkeypatch.setattr(os, "lchown", lambda path, uid, gid: owned.__setitem__(str(path), (uid, gid)))
    pid = await _ready(rig)
    copy, r = rig.copy(pid), await row(pid)
    assert (copy / "src/a.py").read_text() == "a" and git(copy, "status", "--porcelain") == ""
    assert git(copy, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(copy, "rev-parse", "--abbrev-ref", "main@{upstream}") == "origin/main"
    assert git(copy, "remote", "get-url", "origin") == f"https://github.com/{NAME}.git"
    assert r.base_sha == git(rig.hub.work(NAME), "rev-parse", "HEAD") == git(copy, "rev-parse", "HEAD")
    assert r.base_at.replace(tzinfo=None).isoformat() == "2030-01-02T01:04:05" and r.copied_at is not None
    want = 1 + sum(len(d) + len(f) for _at, d, f in os.walk(copy))
    assert len(owned) == want and set(owned.values()) == {(places.PLACE_UID, places.PLACE_UID)}
    assert rig.handed == [1], "what waited goes out at once"


async def test_neither_the_key_nor_the_base_is_anywhere_in_the_chats_folder(rig, caplog):
    caplog.set_level(logging.DEBUG)
    async with _db() as s:
        await upsert_secret_by_key(s, "github_token", KEY, provider="github")
        await s.commit()
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    config = (rig.copy(pid) / ".git" / "config").read_text()
    assert "@" not in config
    everything = _everything(rig.manager.folder(pid))
    assert b"README.md" in everything, "the search looks at the right folder"
    assert KEY.encode() not in everything and b"project-bases" not in everything
    assert KEY.encode() not in _everything(rig.manager.projects.bases._root())
    assert KEY not in caplog.text and KEY not in repr(rig.docker.calls)


async def test_the_key_stays_out_of_a_failure_too(rig, caplog):
    caplog.set_level(logging.DEBUG)
    shutil.rmtree(rig.hub.root / f"{NAME}.git")
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "unreachable"
    assert "project_unreachable" in caplog.text and KEY not in caplog.text
    assert project_base._why(f"fatal: https://x:{KEY}@github.com/a/b") == "fatal: https://github.com/a/b"


async def test_a_second_start_never_touches_a_copy_that_is_there(rig):
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    (rig.copy(pid) / "README.md").write_text("the agent's")
    (rig.copy(pid) / "src/a.py").unlink()
    rig.hub.make(NAME, {"README.md": "newer on GitHub"})
    assert (await rig.manager.turn_off(pid, operator=True)).status == "done"
    fetches = rig.hub.fetches
    await rig.manager.projects.bring(pid)
    await rig.manager.projects.round()
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    await rig.manager.projects.settled()
    assert (rig.copy(pid) / "README.md").read_text() == "the agent's" and not (rig.copy(pid) / "src/a.py").exists()
    assert rig.hub.fetches == fetches


async def test_a_copy_that_broke_off_is_replaced(rig):
    pid = await rig.place()
    rig.manager.make_folders(pid)
    half = rig.copy(pid)
    half.mkdir()
    (half / "half.txt").write_text("x")
    left = rig.manager.folder(pid) / "project-part-0"
    left.mkdir()
    await rig.manager.projects.round()  # the process that began it is gone
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"
    assert not (half / "half.txt").exists() and (half / "README.md").exists() and not left.exists()


async def test_a_copy_that_fails_half_way_leaves_nothing_and_says_so(rig, monkeypatch):
    real = project_base.make_copy

    def breaks(base, full_name, branch, into):
        real(base, full_name, branch, into)
        raise OSError(28, "no space left")

    monkeypatch.setattr(project_base, "make_copy", breaks)
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    r = await row(pid)
    assert r.copy_state == "unreachable" and r.copied_at is None
    assert not rig.copy(pid).exists() and not list(rig.manager.folder(pid).glob("project-part-*"))
    assert rig.handed == []


async def test_a_base_nothing_can_be_copied_from_is_made_anew(rig):
    await _ready(rig)
    base = rig.manager.projects.bases.folder(rig.repo.id)
    for pack in (base / "objects").rglob("*"):
        if pack.is_file():
            pack.unlink()
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "unreachable"
    rig.hub.down = False
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    if (await row(pid)).copy_state == "unreachable":  # found broken by the copy: the base went
        assert await rig.manager.projects.fetch_again(pid) is None
        await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"


async def test_two_at_once_make_one_copy(rig):
    pid = await rig.place()
    await asyncio.gather(rig.manager.projects.bring(pid), rig.manager.projects.bring(pid))
    first = os.stat(rig.copy(pid)).st_ino
    (rig.copy(pid) / "mine").write_text("x")
    await rig.manager.projects.bring(pid)
    assert os.stat(rig.copy(pid)).st_ino == first and (rig.copy(pid) / "mine").exists()
    assert (await row(pid)).copy_state == "ready" and rig.handed == [1]


async def test_another_branch_and_a_branch_below_a_former_one(rig):
    rig.hub.make(NAME, {"new.txt": "n"}, branch="redesign")
    pid = await _ready(rig, branch="redesign")
    assert (rig.copy(pid) / "new.txt").exists() and git(rig.copy(pid), "branch", "--show-current") == "redesign"
    work, bare = rig.hub.work(NAME), rig.hub.root / f"{NAME}.git"
    git(work, "checkout", "-q", "main")
    git(work, "branch", "-D", "redesign")
    git(bare, "update-ref", "-d", "refs/heads/redesign")
    rig.hub.make(NAME, {"two.txt": "2"}, branch="redesign/two")
    second = await _ready(rig, branch="redesign/two")
    assert (rig.copy(second) / "two.txt").exists()


async def test_hostile_content_runs_nothing_and_reaches_nothing(rig, tmp_path):
    work, ran = rig.hub.work(NAME), tmp_path / "ran"
    (work / ".gitattributes").write_text("* filter=evil diff=evil\n")
    os.symlink("/etc/hosts", work / "link")
    hooks = work / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {ran}\n")
    (hooks / "post-checkout").chmod(0o755)
    (work / ".gitmodules").write_text('[submodule "s"]\n\tpath = s\n\turl = ext::touch ' + str(ran) + "\n")
    git(work, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},s")
    rig.hub.commit(NAME)
    pid = await _ready(rig)
    assert os.readlink(rig.copy(pid) / "link") == "/etc/hosts" and not ran.exists()
    assert not list((rig.copy(pid) / "s").iterdir()) if (rig.copy(pid) / "s").exists() else True


# ── before a start ───────────────────────────────────────────────────────


async def test_without_a_copy_nothing_starts_and_the_place_waits(rig):
    rig.hub.down = True
    pid = await rig.place()
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_fetching")
    await rig.manager.projects.settled()
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_unreachable")
    r = await row(pid)
    assert r.state == "off" and r.copy_state == "unreachable"
    assert not {"run", "start"} & {c[0] for c in rig.docker.calls} and not rig.copy(pid).exists()
    assert rig.hub.looks == 1, "asked again only when somebody says so"
    rig.hub.down = False
    assert await rig.manager.projects.fetch_again(pid) is None
    await rig.manager.projects.settled()
    assert rig.handed == [1] and (await rig.manager.ensure_on(pid)).status == "ready"


async def test_without_github_the_last_state_is_copied(rig):
    await _ready(rig)
    sha = git(rig.hub.work(NAME), "rev-parse", "HEAD")
    rig.hub.make(NAME, {"later.txt": "x"})
    rig.hub.down = True
    pid = await _ready(rig)
    assert (await row(pid)).base_sha == sha and not (rig.copy(pid) / "later.txt").exists()


async def test_the_agent_works_in_the_copy_and_git_takes_it(rig):
    pid = await _ready(rig)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    run = next(c for c in rig.docker.calls if c[0] == "run")
    assert "OMP_DEFAULT_CWD=/workspace/project" in run and "OMP_DEFAULT_CWD=/workspace" not in run
    env = dict(a.split("=", 1) for f, a in zip(run, run[1:]) if f == "-e")
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory" and env["GIT_CONFIG_VALUE_0"] == "/workspace/project"
    assert not [a for a in run if "project-bases" in a or "project-part" in a]


_FORWARDER = "http://127.0.0.1:18080"
#: The environment of a place before there were projects, to the letter.
_ENV_BEFORE = {
    "MC_API_URL": f"{_FORWARDER}/mc", "OPENAI_BASE_URL": f"{_FORWARDER}/model/v1", "OPENAI_MODEL": MODEL_ID,
    "MC_AGENT_TOKEN": PLACEHOLDER_TOKEN, "OPENAI_API_KEY": PLACEHOLDER_TOKEN, "OMP_DRIVER": "acp",
    "OMP_ACP_PERMISSIONS": "yolo", **OMP_STREAM_IDLE_TIMEOUT_ENV, "OMP_IMAGE_COUNT_BUDGET": "20",
    "OMP_DEFAULT_CWD": "/workspace", "AGENT_NAME": "place", "HTTPS_PROXY": _FORWARDER, "HTTP_PROXY": _FORWARDER,
    "https_proxy": _FORWARDER, "http_proxy": _FORWARDER, "NO_PROXY": "127.0.0.1,localhost",
    "no_proxy": "127.0.0.1,localhost", "NODE_USE_ENV_PROXY": "1", "MC_PLACE": "1"}


async def test_a_chat_without_a_project_is_as_before(rig):
    pid = await make_place(rig.runtime)
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    run = next(c for c in rig.docker.calls if c[0] == "run")
    given = dict(a.split("=", 1) for f, a in zip(run, run[1:]) if f == "-e")
    async with _db() as s:  # beside it only what its runtime says, as before
        more = {**await places._runtime_values(s, rig.runtime), **journal_environment()}
    assert given == {**more, **_ENV_BEFORE}
    folder = rig.manager.folder(pid)
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")) == ["files", "omp", "work"]
    await rig.manager.projects.round()
    assert rig.hub.looks == 0 and not rig.manager.projects._running
    assert not rig.manager.projects.bases._root().exists()


async def test_a_copy_its_agent_removed_is_made_anew(rig):
    pid = await _ready(rig)
    shutil.rmtree(rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("waiting", "project_fetching")
    await rig.manager.projects.settled()
    assert (await rig.manager.ensure_on(pid)).status == "ready" and (rig.copy(pid) / "README.md").exists()


async def test_a_link_in_the_place_of_the_copy_is_refused(rig, tmp_path):
    pid = await _ready(rig)
    shutil.rmtree(rig.copy(pid))
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", rig.copy(pid))
    assert (await rig.manager.ensure_on(pid)) == places.Outcome("failed", "folder_not_real")
    await rig.manager.projects.round()
    await rig.manager.projects.settled()
    assert rig.copy(pid).is_symlink() and not list((tmp_path / "elsewhere").iterdir())
    assert not {"run", "start"} & {c[0] for c in rig.docker.calls}


async def test_a_full_disk_copies_nothing_and_goes_on_later(rig):
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "fetching" and rig.hub.looks == 0
    rig.manager._disk = lambda _path: None
    await rig.manager.projects.round()
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"


async def test_a_project_that_is_too_large_is_not_fetched(rig):
    said = rig.hub.said[NAME]
    rig.hub.said[NAME] = project_base.Said(said.main, said.public, project_base.MAX_KB + 1, said.branches)
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert (await row(pid)).copy_state == "unreachable" and rig.hub.fetches == 0


async def test_what_everybody_can_read_is_noted_from_github(rig):
    rig.hub.make(NAME, {"a": "b"}, public=True)
    await _ready(rig)
    async with _db() as s:
        assert (await s.get(Repo, rig.repo.id)).visibility == "public"


# ── another project ──────────────────────────────────────────────────────


async def _chosen(rig, repo, branch="main"):
    async with _db() as s:
        return await project_copy.choice(s, rig.redis, repo.id, branch)


async def test_another_project_only_while_there_is_no_copy(rig):
    other = await make_repo("acme/handbook")
    rig.hub.make("acme/handbook", {"book.md": "b"})
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    rig.hub.down = False
    assert await rig.manager.projects.change(pid, await _chosen(rig, other)) is None
    await rig.manager.projects.settled()
    r = await row(pid)
    assert (r.repo_id, r.project_name, r.copy_state) == (other.id, "acme/handbook", "ready")
    assert (rig.copy(pid) / "book.md").exists()
    assert await rig.manager.projects.change(pid, await _chosen(rig, rig.repo)) == "copy_exists"
    assert await rig.manager.projects.change(pid, None) == "copy_exists"
    assert await rig.manager.projects.fetch_again(pid) == "copy_exists"
    assert (await row(pid)).repo_id == other.id


async def test_another_project_while_the_first_is_being_fetched(rig):
    other = await make_repo("acme/handbook")
    rig.hub.make("acme/handbook", {"book.md": "b"})
    rig.hub.gate = asyncio.Event()
    pid = await rig.place()
    rig.manager.projects.begin(pid)
    while not rig.hub.fetches:
        await asyncio.sleep(0.01)
    assert await rig.manager.projects.change(pid, await _chosen(rig, other)) is None
    rig.hub.gate.set()
    await rig.manager.projects.settled()
    assert (await row(pid)).copy_state == "ready"
    assert (rig.copy(pid) / "book.md").exists() and not (rig.copy(pid) / "README.md").exists()


async def test_no_project_after_all_starts_as_a_chat_without(rig):
    rig.hub.down = True
    pid = await rig.place()
    await rig.manager.projects.bring(pid)
    assert await rig.manager.projects.change(pid, None) is None
    await rig.manager.projects.settled()
    r = await row(pid)
    assert {k: getattr(r, k) for k in project_copy.NONE} == project_copy.NONE and rig.handed == [1]
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert "OMP_DEFAULT_CWD=/workspace" in next(c for c in rig.docker.calls if c[0] == "run")
    assert await rig.manager.projects.change(pid, await _chosen(rig, rig.repo)) == "no_project"
    assert await rig.manager.projects.fetch_again(pid) == "no_project"


async def test_only_what_is_connected_and_named_by_github_can_be_chosen(rig):
    said = rig.hub.said[NAME]
    assert (await _chosen(rig, rig.repo))["project_branch"] == "main", "nothing known yet: the main branch"
    with pytest.raises(project_copy.NoSuchProject, match="branch_unknown"):
        await _chosen(rig, rig.repo, "redesign")
    await project_base.remember(rig.redis, rig.repo.id, project_base.Said(
        said.main, said.public, said.kb, [*said.branches, {"name": "redesign", "at": None}, {"name": "--x:y", "at": None}]))
    assert (await _chosen(rig, rig.repo, "redesign"))["copy_state"] == "fetching"
    for bad in ("mc/other", "--x:y", ""):
        with pytest.raises(project_copy.NoSuchProject, match="branch_unknown"):
            await _chosen(rig, rig.repo, bad)
    for kw in ({"full_name": "scratch/a"}, {"full_name": "acme/b", "source": "scratch"},
               {"full_name": "acme/c", "is_active": False}, {"full_name": "acme/d e"}):
        with pytest.raises(project_copy.NoSuchProject, match="project_unknown"):
            await _chosen(rig, await make_repo(kw.pop("full_name"), **kw))


# ── the GitHub key ───────────────────────────────────────────────────────


async def test_a_projects_chat_never_gets_the_github_key(rig):
    async with _db() as s:
        await upsert_secret_by_key(s, "github_token", KEY, provider="github")
        await s.commit()
    pid = await _ready(rig)
    assert (await rig.manager.set_github(pid, True)) == places.Outcome("refused", "project")
    assert (await row(pid)).github is False
    await rig.manager._set(pid, github=True)  # however it came there
    assert (await rig.manager.ensure_on(pid)).status == "ready"
    assert not rig.manager.key_file(pid).exists() and "mc-keys" not in repr(rig.docker.calls)
    assert (await rig.manager.set_github(pid, False)).status == "ready"
    plain = await make_place(rig.runtime)
    assert (await rig.manager.set_github(plain, True)).status == "done"
    assert (await rig.manager.ensure_on(plain)).status == "ready" and rig.manager.key_file(plain).read_text() == KEY


# ── the list ─────────────────────────────────────────────────────────────


async def test_the_list_newest_first_and_without_github_as_last_said(rig, monkeypatch):
    other = await make_repo("acme/handbook")
    scratch = await make_repo("scratch/x", source="scratch")
    rig.hub.make("acme/handbook", {"book.md": "b"}, public=True)
    rig.hub.said["acme/handbook"].branches[0]["at"] = "2031-01-01T00:00:00+00:00"
    repos = [rig.repo, other, scratch]
    got = await project_base.listed(rig.hub, rig.redis, repos)
    assert [(p["name"], p["public"], p["main"]) for p in got] == [("handbook", True, "main"), ("website", False, "main")]
    assert got[1] == {"id": str(rig.repo.id), "name": "website", "public": False, "main": "main",
                      "branches": [{"name": "main", "at": "2030-01-02T01:04:05+00:00"}]}
    assert await project_base.listed(rig.hub, rig.redis, repos) == got and rig.hub.looks == 1, "not asked each time"
    await rig.redis.delete(project_base._FRESH_KEY)
    rig.hub.down = True
    assert await project_base.listed(rig.hub, rig.redis, repos) == got
    await rig.redis.flushall()
    with pytest.raises(project_base.Unreachable):
        await project_base.listed(rig.hub, rig.redis, repos)
    twin = await make_repo("other/website")
    rig.hub.down = False
    rig.hub.said["other/website"] = rig.hub.said[NAME]
    assert {p["name"] for p in await project_base.listed(rig.hub, rig.redis, [*repos, twin])} == {
        "handbook", NAME, "other/website"}


async def test_what_github_says_in_its_own_words(monkeypatch):
    asked = []
    said = ('{"data":{"r0":{"isPrivate":false,"diskUsage":7,"defaultBranchRef":{"name":"main","target":{"committedDate":'
            '"2029-01-01T00:00:00Z"}},"refs":{"nodes":[{"name":"old","target":{"committedDate":"2028-01-01T00:00:00Z"}},'
            '{"name":"gh-readonly-queue/main/pr-1","target":{"committedDate":"2030-01-02T00:00:00Z"}},'
            '{"name":"new","target":{"committedDate":"2030-01-01T00:00:00Z"}}]}},"r1":null},"errors":[{"type":"NOT_FOUND"}]}')

    async def run(*args, **kw):
        asked.append(args)
        return 1, said, "gh: Could not resolve"

    github = project_base.Github()
    monkeypatch.setattr(github._git, "run", run)
    got = await github.look(["a/b", "a/gone"])
    assert got["a/gone"] is None and [b["name"] for b in got["a/b"].branches] == ["new", "main", "old"]
    assert (got["a/b"].main, got["a/b"].public, got["a/b"].kb) == ("main", True, 7)
    with pytest.raises(project_base.Unreachable):
        await github.look(['a/b"){x}'])
    assert len(asked) == 1
    said = ""
    with pytest.raises(project_base.Unreachable):
        await github.look(["a/b"])


async def test_the_main_branch_is_always_in_the_list():
    nodes = [{"name": f"b{n:02}", "target": {"committedDate": f"2030-01-{n + 1:02}T00:00:00Z"}} for n in range(30)]
    said = project_base._said({"isPrivate": True, "diskUsage": 1, "refs": {"nodes": nodes},
                               "defaultBranchRef": {"name": "main", "target": {"committedDate": "2020-01-01T00:00:00Z"}}})
    names = [b["name"] for b in said.branches]
    assert len(names) == project_base.MAX_BRANCHES and names[0] == "b29" and names[-1] == "main"


def test_an_address_is_built_from_the_name_alone():
    assert project_base.address("a/b.c") == "https://github.com/a/b.c.git"
    for bad in ("a", "a/b/c", "a/..", "x:y@evil/b", "a/b?c", "../b", ""):
        with pytest.raises(project_base.Unreachable):
            project_base.address(bad)
