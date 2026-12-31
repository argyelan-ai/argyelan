"""The pictures of a chat outlive its computer (ADR-121 §7).

omp keeps every picture its model saw in ``<agent dir>/blobs``; without the
file it leaves the picture out of the next request and says nothing to the
person. A computer made today links that folder into the chat's omp folder
(``place-entrypoint.sh``). One made before keeps the pictures in its own
layer: :func:`keep` copies them out before MC removes it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Awaitable, Callable

from app.services.place_template import SESSIONS_TARGET

logger = logging.getLogger("mc.places")

#: omp's picture folder in the container: the sibling of its sessions folder.
SOURCE = f"{SESSIONS_TARGET.rsplit('/', 1)[0]}/blobs"
#: The folder in the chat's omp folder the computer links ``SOURCE`` to.
STORE = ".blobs"
#: Where a copy lands first, beside the omp folder: no computer mounts it.
PART = "pictures-part"
#: omp's names: the content's SHA-256, and the same file with an extension.
_NAME = re.compile(r"[a-f0-9]{64}(?:\.[A-Za-z0-9][A-Za-z0-9._-]{0,31})?")


def _own(path: str | int, uid: int, dir_fd: int | None = None) -> None:
    try:
        os.chown(path, uid, uid, dir_fd=dir_fd, follow_symlinks=False)
    except PermissionError:
        pass  # as ``places._real_dir``


def _move(got: Path, omp: Path, uid: int) -> None:
    """Every picture of ``got`` into ``omp/.blobs``. The omp folder is the
    computer's to write in: both levels are opened without following a link,
    so nothing in there can lead a write elsewhere."""
    pictures = [e for e in os.scandir(got) if e.is_file(follow_symlinks=False) and _NAME.fullmatch(e.name)]
    if not pictures:
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(omp, flags)
    try:
        try:
            os.mkdir(STORE, 0o755, dir_fd=parent)
            _own(STORE, uid, parent)
        except FileExistsError:
            pass
        store = os.open(STORE, flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        for picture in pictures:
            os.chmod(picture.path, 0o644)
            _own(picture.path, uid)
            os.replace(picture.path, picture.name, dst_dir_fd=store)
    finally:
        os.close(store)


async def keep(docker: Callable[[list[str]], Awaitable], container: str, folder: Path, uid: int,
               remove: Callable[[Path], None]) -> bool:
    """Copy the pictures of ``container`` into ``folder/omp/.blobs``, whether
    it runs or not. ``True``: nothing is left that only the container has, it
    may go. ``False``: it must stay. Can be done again at any point."""
    part = folder / PART
    try:
        remove(part)  # a copy that broke off
        part.mkdir(parents=True)
        got = part / "got"
        ran = await docker(["cp", f"{container}:{SOURCE}", str(got)])
        if ran.returncode != 0:
            # never a picture, or no container: nothing to keep
            if "Could not find the file" in ran.stderr or "No such container" in ran.stderr:
                return True
            logger.warning("place_pictures_not_kept container=%s why=copy", container)
            return False
        # A link: this computer keeps them in the omp folder already.
        if not got.is_symlink() and got.is_dir():
            await asyncio.to_thread(_move, got, folder / "omp", uid)
        return True
    except OSError as exc:
        logger.warning("place_pictures_not_kept container=%s why=%s", container, type(exc).__name__)
        return False
    finally:
        try:
            remove(part)
        except OSError:  # the next copy or the delete takes it
            pass
