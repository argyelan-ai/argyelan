"""GitHub on the disk of a test: bare repositories that git reaches under
their real addresses (``url.….insteadOf``), and what GitHub would say of them."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.repo import Repo
from app.services import git_service, project_base
from app.services.github_config import GithubConfig
from tests.conftest import test_engine

#: MC's key in these tests. It may stand nowhere a chat or a person sees.
KEY = "ghp_" + "K3yOfThisInstallation" * 2


def git(folder: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.invalid", "GIT_AUTHOR_DATE": "2030-01-02T03:04:05+02:00",
        "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.invalid", "GIT_COMMITTER_DATE": "2030-01-02T03:04:05+02:00"}
    # As root on Linux a copy really belongs to the agent's user.
    return subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=folder, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Hub(project_base.Github):
    """Answers for GitHub; what it fetches, it fetches with the real git."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root, self.down, self.looks, self.fetches = root, False, 0, 0
        self.said: dict[str, project_base.Said | None] = {}
        self.gate = None  # an event a fetch waits for

    def work(self, full_name: str) -> Path:
        return self.root / "work" / full_name

    def make(self, full_name: str, files: dict[str, str], *, branch: str = "main", public: bool = False) -> None:
        work = self.work(full_name)
        if not work.exists():
            work.mkdir(parents=True)
            git(work, "init", "-q", "-b", branch)
        elif branch not in git(work, "branch", "--format=%(refname:short)").split():
            git(work, "checkout", "-q", "-b", branch)
        else:
            git(work, "checkout", "-q", branch)
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        self.commit(full_name)
        before = self.said.get(full_name)
        names = ([b["name"] for b in before.branches] if before else [])
        self.said[full_name] = project_base.Said(
            main=before.main if before else branch, public=public, kb=10,
            branches=[{"name": n, "at": "2030-01-02T01:04:05+00:00"} for n in dict.fromkeys([*names, branch])])

    def commit(self, full_name: str) -> str:
        work, bare = self.work(full_name), self.root / f"{full_name}.git"
        git(work, "add", "-A")
        git(work, "commit", "-q", "--allow-empty", "-m", "x")
        if not bare.exists():
            bare.mkdir(parents=True)
            git(bare, "init", "-q", "--bare")
        git(work, "push", "-q", "--force", "--all", str(bare))
        return git(work, "rev-parse", "HEAD")

    async def look(self, names, *, wait=0):
        self.looks += 1
        if self.down:
            raise project_base.Unreachable("down")
        return {n: self.said.get(n) for n in names}

    async def fetch(self, full_name, base, branch):
        self.fetches += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.down:
            raise project_base.Unreachable("down")
        await super().fetch(full_name, base, branch)


def hub(tmp_path: Path, monkeypatch) -> Hub:
    root = tmp_path / "github"
    root.mkdir()
    monkeypatch.setenv("GH_TOKEN", KEY)

    async def config():  # not over the app's own engine: no test may ask that database
        return GithubConfig(owner="acme", owner_source="vault", token=KEY, token_source="vault")

    monkeypatch.setattr(git_service, "resolve_github_config", config)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{root}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    return Hub(root)


async def make_repo(full_name: str, **kw) -> Repo:
    """A connected repository, whose stored address carries the key."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        repo = Repo(**{"full_name": full_name, "url": f"https://x-access-token:{KEY}@github.com/{full_name}", **kw})
        s.add(repo)
        await s.commit()
        return repo


def with_hub(manager, hub: Hub, tmp_path: Path) -> None:
    manager.projects.bases = project_base.Bases(lambda: tmp_path / "project-bases", hub)
