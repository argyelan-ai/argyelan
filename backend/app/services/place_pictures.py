"""The pictures of a chat outlive its computer (ADR-121 §7).

omp keeps every picture its model saw in ``<agent dir>/blobs``; without the
file it leaves the picture out of the next request and says nothing to the
person. A computer made today links that folder into the chat's omp folder
(``place-entrypoint.sh``). One made before keeps the pictures in its own
layer: :func:`keep` copies them out before MC removes it.

Docker gives the folder as a tar stream that MC reads itself: only real files
with omp's names are read, so no link, folder or right of the computer's ever
reaches the disk. What stands in the way in the omp folder is put aside, never
followed or deleted: no state of these folders may stop a chat for good.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from app.services import docker_gateway
from app.services.place_template import SESSIONS_TARGET

logger = logging.getLogger("mc.places")

#: omp's picture folder in the container: the sibling of its sessions folder.
SOURCE = f"{SESSIONS_TARGET.rsplit('/', 1)[0]}/blobs"
#: The folder in the chat's omp folder, and the link a computer has to it.
STORE = ".blobs"
LINK = f"sessions/{STORE}"
#: Where a copy lands first, beside the omp folder: no computer mounts it.
PART = "pictures-part"
#: One copy, at most. A picture is about 500 KB, so this is thousands of them.
MAX_BYTES = 2 * 10**9
MAX_SECONDS = 300.0
#: Entries of one copy that are looked at: each one costs memory.
MAX_ENTRIES = 100_000
#: omp's names: the content's SHA-256, and the same file with an extension.
_NAME = re.compile(r"[a-f0-9]{64}(?:\.[A-Za-z0-9][A-Za-z0-9._-]{0,31})?")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Archive:
    returncode: int
    stderr: str = ""
    cut: str | None = None  # "too_large" or "too_slow": only the start is there


Copy = Callable[[str, Path, int, float], Awaitable[Archive]]


async def docker_archive(source: str, dest: Path, limit: int, seconds: float) -> Archive:
    """``docker cp <source> -`` into ``dest``, broken off at ``limit`` bytes
    or after ``seconds``. In an update drain ``DockerDeferred`` passes."""
    proc = await docker_gateway.create_subprocess(["cp", source, "-"], stdout=asyncio.subprocess.PIPE,
                                                  stderr=asyncio.subprocess.PIPE)
    size, cut, said = 0, None, b""
    try:
        async with asyncio.timeout(seconds):
            with open(dest, "wb") as out:
                while cut is None and (chunk := await proc.stdout.read(1 << 20)):
                    out.write(chunk[: limit - size])
                    size += len(chunk)
                    cut = "too_large" if size > limit else None
            if cut is None:
                said = await proc.stderr.read()
                await proc.wait()
    except TimeoutError:
        cut = "too_slow"
    finally:
        if proc.returncode is None:
            proc.kill()
            # Not wait(): a pipe left full is never closed, and wait() waits for that.
            await proc.communicate()
    return Archive(proc.returncode, said.decode(errors="replace"), cut)


def writable(path: str | Path) -> None:
    """Give MC back a folder a computer closed. Never a link's target."""
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
            os.chmod(path, stat.S_IMODE(mode) | 0o700)
    except (FileNotFoundError, PermissionError):
        pass  # not there, or not MC's to change: what follows says so


def _own(fd: int, uid: int) -> None:
    try:
        os.fchown(fd, uid, uid)
    except PermissionError:
        pass  # as ``places._real_dir``


def _put_aside(folder: int, name: str) -> None:
    aside = f"aside-{secrets.token_hex(4)}-{name}"
    os.rename(name, aside, src_dir_fd=folder, dst_dir_fd=folder)
    logger.warning("place_pictures_put_aside name=%s now=%s", name, aside)


def _mode_of(folder: int, name: str) -> int | None:
    try:
        return os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def _store(omp: Path, uid: int) -> int:
    """``omp/.blobs`` opened, made if need be. The omp folder is the
    computer's to write in: both levels are opened without following a link,
    so nothing in there can lead a write elsewhere."""
    writable(omp)
    parent = os.open(omp, _FOLDER)
    try:
        mode = _mode_of(parent, STORE)
        if mode is not None and not stat.S_ISDIR(mode):
            _put_aside(parent, STORE)
            mode = None
        if mode is None:
            os.mkdir(STORE, 0o755, dir_fd=parent)
        else:
            writable(omp / STORE)
        store = os.open(STORE, _FOLDER, dir_fd=parent)
    finally:
        os.close(parent)
    _own(store, uid)
    return store


def _take(tar: Path, omp: Path, tmp: Path, uid: int) -> str | None:
    """Every whole picture of ``tar`` into ``omp/.blobs``; why it stopped
    before the end, if it did. No link of the archive is ever followed: a
    second name (omp makes ``<hash>.<ext>`` one) is linked to the picture
    written under its first, and costs no room."""
    store, size, written = None, 0, {}
    try:
        with tarfile.open(tar, "r:") as archive:
            for count, member in enumerate(archive, 1):
                if count > MAX_ENTRIES:
                    return "too_many"
                # Only what lies in the folder itself: ``blobs/x`` or ``./x``.
                top, _, name = member.name.partition("/")
                if top not in ("blobs", ".") or not _NAME.fullmatch(name):
                    continue
                if member.isreg():
                    size += member.size
                    if size > MAX_BYTES:
                        return "too_large"
                elif not (member.islnk() and member.linkname in written):
                    continue
                if store is None:
                    store = _store(omp, uid)
                tmp.unlink(missing_ok=True)  # never write into an earlier picture
                if member.islnk():
                    try:
                        os.link(written[member.linkname], tmp, src_dir_fd=store, follow_symlinks=False)
                    except OSError:
                        continue  # only a second name: omp reads the first
                else:
                    with archive.extractfile(member) as source, open(tmp, "wb") as out:
                        shutil.copyfileobj(source, out)
                        os.fchmod(out.fileno(), 0o644)
                        _own(out.fileno(), uid)
                    written[member.name] = name
                mode = _mode_of(store, name)
                if mode is not None and not stat.S_ISREG(mode):
                    _put_aside(store, name)
                os.replace(tmp, name, dst_dir_fd=store)
    except tarfile.ReadError:
        pass  # the end of a copy that was cut; a whole one is read to its end
    finally:
        if store is not None:
            os.close(store)
    return None


def _link_of(tar: Path) -> str | None:
    """Where ``agent/blobs`` leads, if it is a link."""
    try:
        with tarfile.open(tar, "r:") as archive:
            first = archive.next()
    except tarfile.ReadError:
        return None
    return first.linkname if first is not None and first.issym() else None


def _real_folder(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


async def keep(copy: Copy, container: str, folder: Path, uid: int, remove: Callable[[Path], None]) -> bool:
    """Copy the pictures of ``container`` into ``folder/omp/.blobs``, whether
    it runs or not. ``True``: it may go. ``False``: it must stay, Docker or
    the disk failed and the next try can succeed. Can be done again at any point.

    More than :data:`MAX_BYTES`, :data:`MAX_ENTRIES` or :data:`MAX_SECONDS`
    also answers ``True``, with a warning: the next try would be cut in the same place, and a chat
    must not wait for ever for a computer that cannot be made new."""
    part = folder / PART
    tar = part / "blobs.tar"
    omp = folder / "omp"
    try:
        remove(part)  # a copy that broke off
        part.mkdir(parents=True)
        got = await copy(f"{container}:{SOURCE}", tar, MAX_BYTES, MAX_SECONDS)
        if got.cut is None and got.returncode != 0:
            # never a picture, or no container: nothing to keep
            if "Could not find the file" in got.stderr or "No such container" in got.stderr:
                return True
            logger.warning("place_pictures_not_kept container=%s why=copy", container)
            return False
        link = _link_of(tar)
        if link is not None:
            if link == LINK and _real_folder(omp / STORE):
                return True  # this computer keeps them in the omp folder already
            got = await copy(f"{container}:{SOURCE}/.", tar, MAX_BYTES, MAX_SECONDS)  # follows it
            if got.cut is None and got.returncode != 0:
                # Docker answered just now, so it is the link: a loop, a file, nothing.
                logger.warning("place_pictures_link_leads_nowhere container=%s", container)
                return True
        if got.cut is not None:
            if tar.stat().st_size == 0:  # not one byte: Docker is not answering
                logger.warning("place_pictures_not_kept container=%s why=no_answer", container)
                return False
            logger.warning("place_pictures_cut container=%s why=%s the_rest_is_not_kept", container, got.cut)
        if stopped := await asyncio.to_thread(_take, tar, omp, part / "one", uid):
            logger.warning("place_pictures_cut container=%s why=%s the_rest_is_not_kept", container, stopped)
        return True
    except docker_gateway.DockerDeferred:
        raise
    except Exception as exc:  # noqa: BLE001 — whatever it is: the computer stays, the start ends
        logger.warning("place_pictures_not_kept container=%s why=%s", container, type(exc).__name__,
                       exc_info=not isinstance(exc, OSError))
        return False
    finally:
        try:
            remove(part)
        except OSError:  # the next copy or the delete takes it
            pass
