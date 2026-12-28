"""GitHub projects for the chat (ADR-124): what GitHub says of the connected
repositories, and MC's own base of each one a chat was started on.

A base is a bare repository in ``<MC home>/project-bases/<repo id>.git``. It
holds the newest commit of each branch a chat asked for, without history, and
no container ever sees it. It is fetched with MC's own key, which git gets from
the backend's credential helper for github.com only: the address never carries
it (:func:`address`), nor does the base.

A copy for a chat is made from the base (:func:`make_copy`) with an environment
that has no key at all.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any

from app.log_redaction import redact_secrets
from app.models.repo import Repo
from app.services.git_harden import hardened_argv, hardened_env
from app.services.git_service import GitService

logger = logging.getLogger("mc.projects")

_NAME = re.compile(r"[\w-][\w.-]*/[\w.-]+", re.ASCII)
#: What GitHub says a repository takes, with its whole history (kilobytes).
MAX_KB = 2 * 1024 * 1024
#: What a project may be once it is laid out. Measured: the largest one at hand
#: is 379 MB in 7307 files and folders, 6 deep; the deepest is 11 deep with
#: paths of 200 bytes. All of it lies on the host's disk, through Docker's file
#: sharing: a few packed kilobytes can be terabytes there, and a very deep tree
#: is more than some file systems and tools take. Copying writes about 60 MB/s.
MAX_BYTES = 1024 ** 3
MAX_ENTRIES = 40_000  # files, links and folders together
MAX_DEPTH = 40  # parts of a path
MAX_PATH = 800  # bytes; macOS ends at 1024, the place's own folder included
MAX_NAME = 255  # bytes, on every file system
MAX_FILE = 128 * 1024 ** 2  # GitHub itself takes 100 MiB
#: All ``.gitattributes`` together: git holds each one on the way to a file in
#: memory, 20 to 30 times its size (measured). Usual ones have a few kilobytes.
MAX_ATTRIBUTES = 1024 ** 2
MAX_LINK = 1000  # bytes of a link's target; macOS ends at 1023
#: One folder or commit as git stores it, which git reads whole: more than a
#: folder of ``MAX_ENTRIES`` of the longest names takes.
MAX_OBJECT = 12 * 1024 ** 2
#: The most memory one git process may take (Linux). The largest allowed file
#: with its line ends and encoding changed takes about a third of it.
GIT_MEMORY = 1536 * 1024 ** 2
#: What every file and folder takes at least.
_BLOCK = 4096
#: Branches shown per project, the main one always among them.
MAX_BRANCHES = 20
#: Branches looked at: GitHub sorts branches by name only, MC by date.
_ASKED_BRANCHES = 100
_REPOS_PER_QUESTION = 20
LIST_WAIT_S = 10.0
FETCH_WAIT_S = 600.0
COPY_WAIT_S = 300
#: How long GitHub's answer for the list is new enough not to ask again.
FRESH_S = 60
#: A lock file of git's in a base this old is nobody's: whatever git MC runs
#: there has been ended by then.
LOCK_LEFT_S = FETCH_WAIT_S + 60


class Unreachable(Exception):
    """GitHub gave no usable answer; ``reason`` is for MC's log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CopyFailed(Exception):
    """The base could not be copied; ``reason`` is for MC's log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TooBig(Exception):
    """More than MC lays out. ``what``: ``size`` or ``file`` (bytes), ``files``,
    ``depth``, ``path``, ``attributes``, ``memory`` (bytes); ``most``: the limit."""

    def __init__(self, what: str, most: int) -> None:
        super().__init__(f"{what} over {most}")
        self.what, self.most = what, most


@dataclass(frozen=True)
class Said:
    """What GitHub says of one repository."""

    main: str
    public: bool
    kb: int
    #: ``{"name", "at"}``, newest first.
    branches: list[dict[str, Any]]


def address(full_name: str) -> str:
    """Where a project is fetched from. Built from its name alone: a stored
    address could carry a key."""
    if not _NAME.fullmatch(full_name) or full_name.endswith(("/.", "/..")):
        raise Unreachable("bad_name")
    return f"https://github.com/{full_name}.git"


def usable_branch(name: str) -> bool:
    """A name git takes for a branch (``git check-ref-format``), whoever wrote it."""
    return (0 < len(name) <= 255 and not re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//", name)
            and not any(part.startswith(".") or part.endswith((".", ".lock")) for part in name.split("/"))
            and not name.startswith("/") and not name.endswith("/"))


def utc(raw: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return at.astimezone(timezone.utc) if at.tzinfo else None


def _why(stderr: str) -> str:
    """The last line of git's or gh's complaint, for the log."""
    lines = stderr.splitlines()
    return redact_secrets(re.sub(r"//[^/@\s]*@", "//", lines[-1] if lines else ""))[:200]


# ── what GitHub says ─────────────────────────────────────────────────────

_WANTED = """nameWithOwner isPrivate diskUsage
defaultBranchRef { name target { ... on Commit { committedDate } } }
refs(refPrefix: "refs/heads/", first: %d) { nodes { name target { ... on Commit { committedDate } } } }"""


def _question(names: list[str]) -> str:
    parts = []
    for i, full_name in enumerate(names):
        address(full_name)  # only a name of the known shape goes into the question
        owner, _, name = full_name.partition("/")
        parts.append(f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
                     f"{{ {_WANTED % _ASKED_BRANCHES} }}")
    return "query { " + " ".join(parts) + " }"


def _said(raw: Any) -> Said | None:
    """``None``: not there, not for MC's key, or without a commit."""
    main = raw.get("defaultBranchRef") if isinstance(raw, dict) else None
    if not isinstance(main, dict) or not main.get("name"):
        return None
    found = {n["name"]: utc((n.get("target") or {}).get("committedDate"))
             for n in [*((raw.get("refs") or {}).get("nodes") or []), main]}
    # The merge queue's own passing branches are nobody's work.
    names = [n for n in found if n == main["name"] or not n.startswith("gh-readonly-queue/")]
    names.sort(key=lambda n: (found[n] is not None, found[n] or 0), reverse=True)
    if main["name"] not in names[:MAX_BRANCHES]:
        names = [*names[:MAX_BRANCHES - 1], main["name"]]
    return Said(main=main["name"], public=raw.get("isPrivate") is not True, kb=int(raw.get("diskUsage") or 0),
                branches=[{"name": n, "at": found[n].isoformat() if found[n] else None} for n in names[:MAX_BRANCHES]])


#: Memory for speed, turned down: few threads, and packs read in small windows.
_SMALL = ("-c", "pack.threads=2", "-c", "core.packedGitWindowSize=32m", "-c", "core.packedGitLimit=256m")


def limited(argv: list[str]) -> list[str]:
    """``argv`` with a ceiling for its memory: whatever a project brings that
    git reads whole ends that git, not what else runs on the machine. macOS
    has no such ceiling and goes without."""
    return ["sh", "-c", f'ulimit -v {GIT_MEMORY // 1024} 2>/dev/null; exec "$@"', "sh", *argv]


def _no_memory(stderr: str) -> None:
    """git ended at the ceiling of :func:`limited`: the project is too large,
    and another try would end the same way."""
    if re.search(r"out of memory|cannot allocate memory", stderr, re.IGNORECASE):
        raise TooBig("memory", GIT_MEMORY)


class Github:
    """The two things MC asks GitHub for: what a project is, and its files."""

    def __init__(self) -> None:
        self._git = GitService()

    async def look(self, names: list[str], *, wait: float = LIST_WAIT_S) -> dict[str, Said | None]:
        """What GitHub says of each name; ``None``: it knows none such."""
        found: dict[str, Said | None] = {}
        for at in range(0, len(names), _REPOS_PER_QUESTION):
            some = names[at:at + _REPOS_PER_QUESTION]
            try:
                code, out, err = await self._git.run("gh", "api", "graphql", "-f", f"query={_question(some)}",
                                                     timeout=wait)
            except (OSError, TimeoutError) as exc:
                raise Unreachable(f"github_{type(exc).__name__}") from None
            try:  # one repository that is gone: exit code 1, and the others are in the answer
                data = json.loads(out).get("data")
            except (ValueError, AttributeError):
                data = None
            if not isinstance(data, dict):
                raise Unreachable(f"github_answer rc={code} {_why(err)}")
            for i, name in enumerate(some):
                found[name] = _said(data.get(f"r{i}"))
        return found

    async def fetch(self, full_name: str, base: Path, branch: str) -> None:
        """The newest commit of ``branch`` into ``base``, nothing else."""
        try:
            code, _out, err = await self._git.run(
                # git's own tidying stays inside this call and this lock
                "git", "-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false", *_SMALL,
                "fetch", "--quiet", "--depth", "1", "--no-tags", "--no-recurse-submodules",
                "--no-write-fetch-head", address(full_name), f"+refs/heads/{branch}:{kept_as(branch)}",
                cwd=str(base), timeout=FETCH_WAIT_S, wrap=limited)
        except (OSError, TimeoutError) as exc:
            raise Unreachable(f"fetch_{type(exc).__name__}") from None
        if code != 0:
            _no_memory(err)
            raise Unreachable(f"fetch rc={code} {_why(err)}")


# ── the list ─────────────────────────────────────────────────────────────


def _known_key(repo_id: uuid.UUID) -> str:
    return f"mc:chat-project:{repo_id}"


_FRESH_KEY = "mc:chat-projects:fresh"


def can_be_chosen(repo: Repo) -> bool:
    return bool(repo.is_active and repo.source != "scratch" and not repo.full_name.startswith("scratch/")
                and _NAME.fullmatch(repo.full_name))


async def known(redis: Any, repo_id: uuid.UUID) -> Said | None:
    """What GitHub last said of it, however long ago."""
    try:
        return Said(**json.loads(await redis.get(_known_key(repo_id))))
    except Exception:  # noqa: BLE001 — nothing known, or no Redis
        return None


async def remember(redis: Any, repo_id: uuid.UUID, said: Said) -> None:
    try:
        await redis.set(_known_key(repo_id), json.dumps(asdict(said)))
    except Exception:  # noqa: BLE001 — only the next look without GitHub knows less
        logger.debug("project %s: not remembered", repo_id)


def _newest(project: dict[str, Any]) -> str:
    return max((b["at"] or "" for b in project["branches"]), default="")


async def listed(github: Github, redis: Any, repos: Iterable[Repo]) -> list[dict[str, Any]]:
    """The projects to choose from, the one worked on last first. Without
    GitHub as it last said; :class:`Unreachable` when nothing is known of any."""
    repos = [r for r in repos if can_be_chosen(r)]
    if not repos:
        return []
    of = {r.id: await known(redis, r.id) for r in repos}
    try:
        fresh = bool(await redis.exists(_FRESH_KEY))
    except Exception:  # noqa: BLE001
        fresh = False
    if not fresh or None in of.values():
        try:
            found = await github.look([r.full_name for r in repos])
        except Unreachable as exc:
            logger.warning("project_list_not_fresh reason=%s", exc.reason)
            if not any(of.values()):
                raise
        else:
            of = {r.id: found[r.full_name] for r in repos}
            for repo_id, said in of.items():
                if said is not None:
                    await remember(redis, repo_id, said)
            try:
                await redis.set(_FRESH_KEY, "1", ex=FRESH_S)
            except Exception:  # noqa: BLE001
                pass
    short = [r.full_name.partition("/")[2] for r in repos]
    projects = [{"id": str(r.id), "name": shown_name(r.full_name, whole=short.count(r.full_name.partition("/")[2]) > 1),
                 "public": said.public, "main": said.main, "branches": said.branches}
                for r in repos if (said := of[r.id]) is not None]
    return sorted(projects, key=_newest, reverse=True)


def shown_name(full_name: str, *, whole: bool = False) -> str:
    return full_name if whole else full_name.rpartition("/")[2]


# ── the base ─────────────────────────────────────────────────────────────


def bases_root() -> Path:
    from app.services.fs_roots import mc_home

    return mc_home() / "project-bases"


def kept_as(branch: str) -> str:
    """The branch's name in the base. Not its own: ``a`` and ``a/b`` can both
    have been branches of a project, one after the other, never at once."""
    return f"refs/heads/b-{hashlib.sha1(branch.encode()).hexdigest()}"


#: For what MC does with its own files: no key, nobody's configuration. Paths
#: that a case-blind disk would take for ``.git`` are refused on every system
#: (the containers write to the Mac's disk).
_CLEAN = {"PATH": os.environ.get("PATH", os.defpath), "HOME": "/nonexistent", "LC_ALL": "C", "MALLOC_ARENA_MAX": "2",
          "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "3",
          "GIT_CONFIG_KEY_0": "core.protectHFS", "GIT_CONFIG_VALUE_0": "true",
          "GIT_CONFIG_KEY_1": "core.protectNTFS", "GIT_CONFIG_VALUE_1": "true",
          "GIT_CONFIG_KEY_2": "core.logAllRefUpdates", "GIT_CONFIG_VALUE_2": "false"}


def _run(folder: Path, *args: str) -> bytes:
    what = next((a for a in args if not a.startswith("-")), "")
    try:
        done = subprocess.run(limited(hardened_argv([*_SMALL, *args])), cwd=folder,
                              env=hardened_env(folder, args, _CLEAN), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=COPY_WAIT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CopyFailed(f"git_{what}_{type(exc).__name__}") from None
    if done.returncode != 0:
        _no_memory(done.stderr.decode(errors="replace"))
        raise CopyFailed(f"git_{what} rc={done.returncode} {_why(done.stderr.decode(errors='replace'))}")
    return done.stdout


def _git(folder: Path, *args: str) -> str:
    return _run(folder, *args).decode(errors="replace").strip()


@contextlib.contextmanager
def _reading(folder: Path, *args: str, given: Any = subprocess.DEVNULL) -> Iterator[subprocess.Popen]:
    """A git whose answer is read as it comes, never collected; ended with the block."""
    what = next((a for a in args if not a.startswith("-")), "")
    try:
        git = subprocess.Popen(limited(hardened_argv([*_SMALL, *args])), cwd=folder,
                               env=hardened_env(folder, args, _CLEAN), stdin=given, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise CopyFailed(f"git_{what}_{type(exc).__name__}") from None
    clock = threading.Timer(COPY_WAIT_S, git.kill)
    clock.start()
    try:
        yield git
        if given != subprocess.PIPE and git.wait() != 0:
            raise CopyFailed(f"git_{what} rc={git.returncode}")
    except OSError as exc:
        raise CopyFailed(f"git_{what}_{type(exc).__name__}") from None
    finally:
        clock.cancel()
        git.kill()
        git.wait()
        git.stdout.close()
        if git.stdin is not None:
            with contextlib.suppress(OSError):
                git.stdin.close()


def _fields(stream: Any) -> Iterator[bytes]:
    """What stands between the NUL bytes."""
    rest = b""
    while piece := stream.read1(1 << 16):
        *whole, rest = (rest + piece).split(b"\0")
        yield from whole


#: What a project's own ``.gitattributes`` can make of a file when it is laid out.
_GROWS = ("eol", "ident", "working-tree-encoding")
#: ``$Id$`` becomes ``$Id: <40 digits> $``.
_IDENT_ADDS = 43


def _in_encoding(size: int, name: str) -> int:
    """The most ``size`` bytes of UTF-8 take in the encoding ``name``."""
    plain = re.sub(r"[^A-Z0-9]", "", name.upper())
    if name in ("unspecified", "unset", "set", "") or plain == "UTF8":
        return size
    return size * (2 if plain.startswith("UTF16") else 4 if plain.startswith("UTF32") else 8) + 4


def _grown(folder: Path, tree: str, files: list[tuple[bytes, bytes, int]]) -> Iterator[tuple[int, int]]:
    """``(size in git, size laid out)`` of each file ``(sha, path, size)`` the
    project's attributes make larger: its line ends, its ``$Id$`` and its
    encoding, counted and not converted (that would take the memory that is to
    be saved). The attributes come from ``tree`` alone, as in ``make_copy``."""
    with (tempfile.TemporaryFile() as paths, contextlib.ExitStack() as later):
        for _sha, path, _size in files:
            paths.write(path + b"\0")
        paths.seek(0)
        asked = later.enter_context(
            _reading(folder, f"--attr-source={tree}", "check-attr", "-z", "--stdin", *_GROWS, given=paths))
        said = _fields(asked.stdout)
        reader: subprocess.Popen | None = None
        for sha, path, size in files:
            row = list(islice(said, 9))
            if len(row) != 9 or row[0] != path:
                raise CopyFailed("git_check-attr answer")
            eol, ident, encoding = (value.decode(errors="replace") for value in row[2::3])
            lines, ids = eol == "crlf", ident == "set"
            if not (lines or ids or _in_encoding(1, encoding) > 1):
                continue
            grown = size
            if lines or ids:
                if reader is None:
                    reader = later.enter_context(_reading(folder, "cat-file", "--batch", given=subprocess.PIPE))
                reader.stdin.write(sha + b"\n")
                reader.stdin.flush()
                if reader.stdout.readline().split() != [sha, b"blob", b"%d" % size]:
                    raise CopyFailed("git_cat-file answer")
                left, before = size, b""
                while left:
                    if not (piece := reader.stdout.read(min(left, 1 << 20))):
                        raise CopyFailed("git_cat-file ended")
                    left -= len(piece)
                    grown += piece.count(b"\n") if lines else 0
                    grown += (before + piece).count(b"$Id") * _IDENT_ADDS if ids else 0
                    before = piece[-2:]
                reader.stdout.read(1)
            yield size, _in_encoding(grown, encoding)


def _blocks(size: int) -> int:
    return max(1, -(-size // _BLOCK)) * _BLOCK


def measure(folder: Path, tree: str) -> None:
    """Raises :class:`TooBig` when ``tree`` would lay out more than MC allows,
    each file as large as the project's attributes make it. Read from git's
    objects, name by name, and given up at the first one too many: nothing is
    written, and what is read stays small however much the tree stands for."""
    with _reading(folder, "cat-file", "--batch-all-objects", "--unordered",
                  "--batch-check=%(objecttype) %(objectsize)") as objects:
        for line in objects.stdout:  # sizes only: a folder is read whole below
            kind, _, said = line.partition(b" ")
            if kind != b"blob" and int(said) > MAX_OBJECT:
                raise TooBig("files", MAX_ENTRIES)
    entries = size = attributes = 0
    files: list[tuple[bytes, bytes, int]] = []
    with _reading(folder, "ls-tree", "-r", "-t", "-l", "-z", "--full-tree", tree) as listing:
        for line in _fields(listing.stdout):
            about, _, path = line.partition(b"\t")
            mode, kind, sha, said = about.split()
            entries += 1
            parts = path.split(b"/")
            if entries > MAX_ENTRIES:
                raise TooBig("files", MAX_ENTRIES)
            if len(parts) > MAX_DEPTH:
                raise TooBig("depth", MAX_DEPTH)
            if len(parts[-1]) > MAX_NAME:
                raise TooBig("path", MAX_NAME)
            if len(path) > MAX_PATH:
                raise TooBig("path", MAX_PATH)
            if kind == b"blob" and not said.isdigit():
                raise CopyFailed("git_ls-tree object_missing")
            own = int(said) if kind == b"blob" else 0
            if own > MAX_FILE:
                raise TooBig("file", MAX_FILE)
            if mode == b"120000" and own > MAX_LINK:
                raise TooBig("path", MAX_LINK)
            size += _blocks(own)
            if size > MAX_BYTES:
                raise TooBig("size", MAX_BYTES)
            attributes += own if parts[-1] == b".gitattributes" else 0
            if attributes > MAX_ATTRIBUTES:
                raise TooBig("attributes", MAX_ATTRIBUTES)
            if kind == b"blob" and mode != b"120000":
                files.append((sha, path, own))
    if not attributes:
        return
    with contextlib.closing(_grown(folder, tree, files)) as grown:  # its gits end with it
        for own, laid_out in grown:
            if laid_out > MAX_FILE:
                raise TooBig("file", MAX_FILE)
            size += _blocks(laid_out) - _blocks(own)
            if size > MAX_BYTES:
                raise TooBig("size", MAX_BYTES)


def _git_works_in(folder: Path, proc: Path = Path("/proc")) -> bool:
    """A git process this container can see has ``folder`` as its own."""
    for one in proc.glob("[0-9]*"):
        try:
            if (one / "comm").read_text().startswith("git") and os.path.samefile(one / "cwd", folder):
                return True
        except OSError:
            continue  # it has ended, or is not ours to look at
    return False


def clear_locks(base: Path) -> None:
    """The lock files an ended git left in ``base``: they would keep every
    later fetch out for good. Only old ones, and only while no git works there;
    the caller holds the repository's lock."""
    found = [*base.glob("*.lock"), *base.glob("refs/**/*.lock"), *base.glob("objects/*.lock"),
             *base.glob("objects/info/**/*.lock")]
    if not found or _git_works_in(base):
        return
    for left in found:
        try:
            if time.time() - os.lstat(left).st_mtime > LOCK_LEFT_S:
                left.unlink()
                logger.warning("project_base_lock_removed base=%s name=%s", base.name, left.name)
        except FileNotFoundError:
            pass


def make_copy(base: Path, full_name: str, branch: str, into: Path) -> tuple[str, datetime | None]:
    """``branch`` as the base holds it, checked out in the new folder ``into``:
    a repository of its own that names GitHub as its origin and carries neither
    a key nor a trace of the base. Returns its commit and that commit's date.
    Submodules are not followed. Raises :class:`CopyFailed`, and
    :class:`TooBig` before anything is laid out."""
    origin = f"refs/remotes/origin/{branch}"
    into.mkdir(mode=0o755)
    _git(into, "init", "--quiet", "--template=")
    _git(into, "fetch", "--quiet", "--depth", "1", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
         str(base), f"+{kept_as(branch)}:{origin}")
    sha = _git(into, "rev-parse", "--verify", f"{origin}^{{commit}}")
    measure(into, sha)
    # Names of branches come from outside: they only ever stand inside a ref.
    _git(into, "update-ref", f"refs/heads/{branch}", sha)
    _git(into, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    for key, value in (("remote.origin.url", address(full_name)),
                       ("remote.origin.fetch", f"+refs/heads/{branch}:{origin}"),
                       (f"branch.{branch}.remote", "origin"), (f"branch.{branch}.merge", f"refs/heads/{branch}")):
        _git(into, "config", key, value)
    at = utc(_git(into, "show", "--no-patch", "--format=%cI", sha))
    # Last: from here on the folder holds what the project's authors wrote. Its
    # attributes are heeded, else git would find files changed that nobody
    # touched; and only those of the commit, the ones that were measured.
    _git(into, f"--attr-source={sha}", "reset", "--quiet", "--hard")
    return sha, at


class Bases:
    """MC's bases. :meth:`refresh` only under the repository's lock."""

    def __init__(self, root: Callable[[], Path] = bases_root, github: Github | None = None) -> None:
        self._root, self.github = root, github or Github()

    def folder(self, repo_id: uuid.UUID) -> Path:
        return self._root() / f"{repo_id}.git"

    async def refresh(self, repo: Repo, branch: str, *, heard: Callable[[Said], Awaitable[None]]) -> None:
        """The newest state of ``branch``. ``heard``: what GitHub says of the
        project, told before anything is fetched. Raises :class:`Unreachable`
        and :class:`TooBig`."""
        said = (await self.github.look([repo.full_name], wait=LIST_WAIT_S * 2))[repo.full_name]
        if said is None:
            raise Unreachable("not_on_github")
        await heard(said)
        if said.kb > MAX_KB:
            raise TooBig("size", MAX_KB * 1024)
        base = self.folder(repo.id)
        await asyncio.to_thread(clear_locks, base)
        await asyncio.to_thread(self._make, base)
        await self.github.fetch(repo.full_name, base, branch)

    @staticmethod
    def _make(base: Path) -> None:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:  # also one whose making broke off: it is made whole
            _git(base, "init", "--quiet", "--bare", "--template=")
        except CopyFailed as exc:
            raise Unreachable(exc.reason) from None

    async def holds(self, repo_id: uuid.UUID, branch: str) -> bool:
        def look() -> bool:
            base = self.folder(repo_id)
            if not base.is_dir():
                return False
            try:
                return bool(_git(base, "rev-parse", "--verify", f"{kept_as(branch)}^{{commit}}"))
            except CopyFailed:
                return False

        return await asyncio.to_thread(look)

    async def sound(self, repo_id: uuid.UUID, branch: str) -> bool:
        """Can everything of ``branch`` be read from the base? As a copy reads
        it, but written nowhere."""
        def look() -> bool:
            args, base = ("pack-objects", "--quiet", "--revs", "--stdout"), self.folder(repo_id)
            try:
                return subprocess.run(limited(hardened_argv([*_SMALL, *args])), cwd=base, env=hardened_env(base, args, _CLEAN),
                                      input=f"{kept_as(branch)}\n".encode(), stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, timeout=COPY_WAIT_S).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return base.is_dir()  # not known: it stays

        return await asyncio.to_thread(look)

    async def drop(self, repo_id: uuid.UUID) -> None:
        """A base no copy can be made from: the next fetch makes it anew."""
        await asyncio.to_thread(shutil.rmtree, self.folder(repo_id), True)
