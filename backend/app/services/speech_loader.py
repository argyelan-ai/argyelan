"""Loads the models of the speech service into their volume, then ends.

Compose service ``speech-loader``: the image of the backend, the internet and
the volume, nothing else. Only the standard library. The list of files is
``speech_models.json`` (source at a fixed revision, size, SHA-256).

What the speech service and the backend rely on:

* A file is written as ``<name>.part`` and renamed once its checksum is right.
  A folder changes as a whole: its new files wait as parts until all are there,
  ``model.bin`` leaves first and comes back last, files of another model go.
  So the old model works until the new one is complete, and a folder is never
  half of each.
* ``state.json`` says how far it is::

      {"v": 1, "phase": "loading|ready|failed", "set": "small|turbo", "done": bytes,
       "total": bytes, "why": "offline|space|checksum"|null, "at": unix seconds}

  ``done``/``total`` count the model files. A loader that was killed leaves
  "loading" behind: whether one runs, Docker knows.
* The exit code names the same end (``EXIT``), for a disk too full for the
  state; 0 is ready, 1 anything unexpected.

Started again, it goes on where it stopped. Two at once: the second one ends.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import http.client
import json
import os
import shutil
import sys
import time
import traceback
import urllib.request
from pathlib import Path

MODELS_FILE = Path(__file__).with_name("speech_models.json")
EXIT = {"offline": 10, "space": 11, "checksum": 12, "busy": 13}
#: Seconds before each new try; only tries in a row that brought too little count.
WAITS = (1, 2, 5, 10, 15)
TIMEOUT = 30
CHUNK = 1 << 20
#: Bytes that may wait in memory for the disk. Without this a fast line fills
#: the container's memory limit with them and the kernel kills the loader.
UNSYNCED = 32 << 20
#: Bytes that stay free on the disk, which is mostly the database's as well.
RESERVE = 1 << 30
#: A line that brings less than this in that time counts as broken, and a try
#: only counts as successful when it brought as much.
SLOW_BYTES = 1 << 20
SLOW_SECONDS = 300
FULL = (errno.ENOSPC, errno.EDQUOT)


class Stop(Exception):
    """The end of this run, with the reason that state.json names."""

    def __init__(self, why: str, detail: str, full: bool = False):
        super().__init__(f"{why}: {detail}")
        self.why, self.full = why, full  # full: the parts have to go as well


def log(message: str) -> None:
    print(f"speech-loader: {message}", flush=True)


def free_bytes(root: Path) -> int:
    return shutil.disk_usage(root).free


def write_all(out, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[out.write(view):]


def remove(path: Path) -> None:
    """Whatever stands there, and nothing a link points to."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Loader:
    def __init__(self, root: Path, name: str, files: list[dict]):
        self.root, self.name, self.files = root, name, files
        self.total = sum(f["size"] for f in files)
        self.have = {f["target"]: 0 for f in files}
        self._said = 0.0

    def final(self, f: dict) -> Path:
        return self.root / f["target"]

    def part(self, f: dict) -> Path:
        return self.root / f"{f['target']}.part"

    # ── state.json ──────────────────────────────────────────────────────
    def say(self, phase: str, why: str | None = None) -> None:
        text = json.dumps({"v": 1, "phase": phase, "set": self.name, "done": sum(self.have.values()),
                           "total": self.total, "why": why, "at": int(time.time())})
        state, fresh = self.root / "state.json", self.root / "state.json.tmp"
        try:
            fresh.write_text(text)
            os.replace(fresh, state)
        except OSError as e:
            fresh.unlink(missing_ok=True)
            if e.errno not in FULL or not state.exists():
                raise
            # Full to the last byte: the blocks the old state has are still ours.
            # Padded, so a reader never sees the end of the old text.
            with open(state, "r+b", buffering=0) as out:
                write_all(out, text.encode().ljust(state.stat().st_size))

    def progress(self) -> None:
        """At most once a second."""
        if time.monotonic() - self._said >= 1:
            self._said = time.monotonic()
            self.say("loading")

    # ── one file ────────────────────────────────────────────────────────
    def right(self, path: Path, f: dict) -> bool:
        try:
            if path.stat().st_size != f["size"]:
                return False
            digest = hashlib.sha256()
            with open(path, "rb") as data:
                while block := data.read(CHUNK):
                    digest.update(block)
                    self.progress()
            return digest.hexdigest() == f["sha256"]
        except FileNotFoundError:
            return False

    def _read(self, f: dict) -> None:
        """One request, from where the part ends."""
        part, target = self.part(f), f["target"]
        have = self.have[target]
        request = urllib.request.Request(f["url"], headers={"User-Agent": "argyelan-speech-loader"})
        if have:
            request.add_header("Range", f"bytes={have}-")
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            if have and not (answer.status == 206
                             and answer.headers.get("Content-Range", "").startswith(f"bytes {have}-")):
                if answer.status == 206:
                    raise OSError("the source answered with another part of the file")
                have = self.have[target] = 0
            try:
                out = open(part, "ab" if have else "wb", buffering=0)
            except OSError as e:
                raise DiskError(e) from e
            with out:
                synced = counted = have
                since = time.monotonic()
                while have < f["size"] and (block := answer.read1(min(CHUNK, f["size"] - have))):
                    try:
                        write_all(out, block)
                        have += len(block)
                        self.have[target] = have
                        if have - synced >= UNSYNCED:
                            os.fsync(out.fileno())
                            synced = have
                            if free_bytes(self.root) < RESERVE:
                                raise Stop("space", f"less than {RESERVE} bytes are free", full=True)
                        self.progress()
                    except OSError as e:
                        raise DiskError(e) from e
                    if time.monotonic() - since >= SLOW_SECONDS:
                        if have - counted < SLOW_BYTES:
                            raise TimeoutError(f"only {have - counted} bytes in {SLOW_SECONDS} s")
                        counted, since = have, time.monotonic()

    def _load(self, f: dict) -> None:
        part, target = self.part(f), f["target"]
        best, misses = self.have[target], 0
        while self.have[target] < f["size"]:
            try:
                self._read(f)
                problem = "the connection ended early"
            except (OSError, http.client.HTTPException) as e:
                problem = f"{type(e).__name__}: {e}"
                if getattr(e, "code", None) == 416:  # the part is not one of this file
                    part.unlink(missing_ok=True)
                    self.have[target] = 0
            if self.have[target] >= f["size"]:
                break
            if self.have[target] - best >= SLOW_BYTES:
                best, misses = self.have[target], 0
            if misses == len(WAITS):
                raise Stop("offline", f"{target}: {problem}")
            log(f"{target}: {problem}; at {self.have[target]} of {f['size']} bytes, trying again")
            time.sleep(WAITS[misses])
            misses += 1

    def fetch(self, f: dict) -> None:
        """The whole part with the right checksum, on the disk."""
        part = self.part(f)
        for _ in range(2):
            self._load(f)
            if self.right(part, f):
                with open(part, "rb") as data:
                    os.fsync(data.fileno())
                return
            log(f"{f['target']}: wrong checksum, deleted")
            part.unlink()
            self.have[f["target"]] = 0
        raise Stop("checksum", f["target"])

    # ── a folder ────────────────────────────────────────────────────────
    def put_in_place(self, folder: Path, files: list[dict], missing: list[dict]) -> None:
        names = {f["target"].split("/")[1] for f in files}
        stale = [p for p in folder.iterdir() if (p.is_symlink() or not p.is_dir()) and p.name not in names and p.name.removesuffix(".part") not in names]
        model = next((f for f in files if f["target"].endswith("/model.bin")), None)
        if model and (stale or missing):
            if model in missing:
                self.final(model).unlink(missing_ok=True)
            else:  # a good one only steps aside
                os.replace(self.final(model), self.part(model))
                missing = [*missing, model]
            _sync_folder(folder)
        for path in stale:
            path.unlink()
        # The large file last: model.bin, and a voice after its description.
        for f in sorted(missing, key=lambda f: f["size"] if f is not model else self.total + 1):
            os.replace(self.part(f), self.final(f))
        _sync_folder(folder)

    # ── all of it ───────────────────────────────────────────────────────
    def clear_places(self, folders) -> None:
        """Where a file belongs stands a file, where a folder belongs a folder.
        Before anything else: a link would lead out of the volume, and a folder
        in the way would stop every run after the good model had stepped aside."""
        for folder in folders:
            if folder.is_symlink() or not folder.is_dir():
                remove(folder)
                folder.mkdir()
        places = [self.root / "state.json", self.root / "state.json.tmp"]
        places += [p for f in self.files for p in (self.final(f), self.part(f))]
        for path in places:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                log(f"{path.relative_to(self.root)}: not a file, deleted")
                remove(path)

    def run(self) -> None:
        folders: dict[Path, list[dict]] = {}
        for f in self.files:
            folders.setdefault(self.final(f).parent, []).append(f)
        self.clear_places(folders)
        other = self._another_set_is_here()
        if other:
            self.drop_parts()
        missing = []
        for f in self.files:
            if self.right(self.final(f), f):
                self.have[f["target"]] = f["size"]
                self.part(f).unlink(missing_ok=True)
                continue
            missing.append(f)
            if not other and self.final(f).exists() and self.final(f).stat().st_size == f["size"]:
                log(f"{f['target']}: damaged, deleted")
                self.final(f).unlink()  # one of another set still works and stays
            if self.part(f).exists():
                size = self.part(f).stat().st_size
                if size > f["size"]:
                    self.part(f).unlink()
                    size = 0
                self.have[f["target"]] = size
        self.say("loading")
        self._said = time.monotonic()
        need = sum(f["size"] - self.have[f["target"]] for f in missing)
        free = free_bytes(self.root)
        if need and free < need + RESERVE:
            raise Stop("space", f"{need} bytes needed and {RESERVE} to stay free, {free} are free")
        for folder, files in folders.items():
            wanted = [f for f in files if f in missing]
            for f in wanted:
                log(f"{f['target']}: {self.have[f['target']]} of {f['size']} bytes are here")
                self.fetch(f)
            self.put_in_place(folder, files, wanted)
        self.say("ready")

    def _another_set_is_here(self) -> bool:
        try:
            return json.loads((self.root / "state.json").read_text())["set"] != self.name
        except (OSError, ValueError, KeyError, TypeError):
            return False  # unknown: the checksum finds out

    def drop_parts(self) -> None:
        for path in [p for folder in {self.final(f).parent for f in self.files} for p in folder.glob("*.part")]:
            remove(path)
            target = f"{path.parent.name}/{path.name.removesuffix('.part')}"
            if target in self.have:
                self.have[target] = 0


class DiskError(Exception):
    """An error of our own disk, never taken for one of the line."""

    def __init__(self, e: OSError):
        super().__init__(str(e))
        self.full = e.errno in FULL


def load(root: Path, name: str, files: list[dict]) -> int:
    """Loads one set of files into ``root``. Returns the exit code."""
    lock = os.open(root, os.O_RDONLY)  # the folder itself: needs no room on the disk
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another loader is at work")
            return EXIT["busy"]
        loader = Loader(root, name, files)
        why, full = None, False
        try:
            loader.run()
            log("ready")
            return 0
        except Stop as e:
            why, full = e.why, e.full
            log(f"stopped, {e}")
        except (DiskError, OSError) as e:
            full = e.full if isinstance(e, DiskError) else e.errno in FULL
            why = "space" if full else None
            log(f"stopped, {type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001 — whatever it was, the state must not stay on "loading"
            traceback.print_exc()
        try:
            if full:
                loader.drop_parts()  # give the room back, also for the state
            loader.say("failed", why)
        except OSError as e:
            log(f"state.json not written: {e}")
        return EXIT.get(why, 1)
    finally:
        os.close(lock)


def main() -> int:
    os.umask(0o022)  # the speech service reads as another user
    name = os.environ.get("SPEECH_MODEL_SET") or "small"
    sets = json.loads(MODELS_FILE.read_text(encoding="utf-8"))["sets"]
    if name not in sets:
        log(f"there is no set {name!r}, only {', '.join(sets)}")
        return 1
    return load(Path(os.environ.get("SPEECH_MODEL_DIR") or "/models"), name, sets[name])


if __name__ == "__main__":
    sys.exit(main())
