"""The backend image builds from ``./backend``: that context needs its own
``.dockerignore``; the repository-root one is outside its context."""
from __future__ import annotations

import fnmatch
import shlex
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTEXT = REPO / "backend"

#: What the Dockerfile copies with ``COPY . .`` and the app / alembic read at
#: runtime or migration time.
KEPT = (
    "app",
    "alembic",
    "alembic.ini",
    "config",
    "templates",
    "scripts",
    "docker-entrypoint.sh",
    "pyproject.toml",
    "requirements.lock",
    "openapi.json",
)


def _patterns(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")]


def _ignored(path: str, patterns: list[str]) -> bool:
    for raw in patterns:
        pat = raw.strip("/")
        for candidate in (pat, pat.removeprefix("**/")):
            if path == candidate or path.startswith(candidate + "/") or fnmatch.fnmatchcase(path, candidate):
                return True
    return False


def test_backend_build_context_ignores_the_local_venv():
    ignore = CONTEXT / ".dockerignore"
    assert ignore.is_file(), "backend/Dockerfile builds with context ./backend; Docker reads backend/.dockerignore"
    patterns = _patterns(ignore)
    assert _ignored(".venv/pyvenv.cfg", patterns)
    for name in KEPT:
        assert not _ignored(name, patterns), name
    for line in (CONTEXT / "Dockerfile").read_text().splitlines():
        line = line.strip()
        if not line.startswith("COPY ") or "--from" in line:
            continue
        args = [arg for arg in shlex.split(line)[1:] if not arg.startswith("--")]
        for src in args[:-1]:
            if src == ".":
                continue
            assert (CONTEXT / src).exists(), src
            assert not _ignored(src, patterns), src
