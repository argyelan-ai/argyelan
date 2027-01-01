"""The loader of the speech models: resumes, checks, replaces as a whole and
says in state.json how far it is. Against a real web server and a real folder.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from app.services import speech_loader as sl

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"
MODEL = bytes(range(256)) * 4096  # 1 MiB
SMALL = {
    "voices/de.onnx": b"voice" * 900,
    "voices/de.onnx.json": b"{}",
    "detect/config.json": b"detect",
    "detect/model.bin": b"tiny" * 500,
    "stt/config.json": b"small config",
    "stt/vocabulary.txt": b"small words",
    "stt/model.bin": MODEL,
}
TURBO = {k: v for k, v in SMALL.items() if not k.startswith("stt/")} | {
    "stt/config.json": b"turbo config",
    "stt/preprocessor_config.json": b"turbo mel",
    "stt/vocabulary.json": b"turbo words",
    "stt/model.bin": MODEL[::-1] + b"more",
}


class Source:
    """Serves files at /<set>/<target>. What goes wrong is switched on per test."""

    def __init__(self):
        self.content = {f"/{s}/{t}": d for s, files in (("small", SMALL), ("turbo", TURBO)) for t, d in files.items()}
        self.asked: list[tuple[str, str | None]] = []
        self.cut_after: list[int] = []   # bytes after which the next answers break off
        self.ignore_range = False
        self.delay = 0.0
        self.silent = threading.Event()  # set: no answer; cleared again by the test
        self.drip = 0.0                  # seconds between single bytes
        # Silent and dripping end by themselves: a loader that never gives up
        # fails its test instead of hanging it.
        self.until = time.monotonic() + 8
        source = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                wanted = self.headers.get("Range")
                source.asked.append((self.path, wanted))
                while source.silent.is_set() and time.monotonic() < source.until:
                    time.sleep(0.05)
                data = source.content.get(self.path)
                if data is None:
                    return self.send_error(404)
                start = int(wanted[6:-1]) if wanted and not source.ignore_range else 0
                if start >= len(data):
                    return self.send_error(416)
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                end = start + source.cut_after.pop(0) if source.cut_after and len(data) > 10000 else len(data)
                try:
                    while source.drip and start < end and time.monotonic() < source.until:
                        self.wfile.write(data[start:start + 1])
                        start += 1
                        time.sleep(source.drip)
                    for i in range(start, min(end, len(data)), 65536):
                        self.wfile.write(data[i:min(i + 65536, end)])
                        time.sleep(source.delay)
                except OSError:
                    pass  # the loader was killed

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def files(self, name: str) -> list[dict]:
        return [{"target": t, "url": f"{self.address}/{name}/{t}", "size": len(d), "sha256": hashlib.sha256(d).hexdigest()}
                for t, d in (SMALL if name == "small" else TURBO).items()]

    def asked_for(self, target: str) -> list[str | None]:
        return [r for path, r in self.asked if path.endswith(target)]


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(sl, "WAITS", (0, 0, 0))
    s = Source()
    yield s
    s.server.shutdown()
    s.server.server_close()


def state(root: Path) -> dict:
    return json.loads((root / "state.json").read_text())


def content(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file() and p.name != "state.json"}


# ── the way it should go ────────────────────────────────────────────────
def test_an_empty_folder_gets_every_file_and_says_ready(tmp_path, source):
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert content(tmp_path) == SMALL
    s = state(tmp_path)
    total = sum(map(len, SMALL.values()))
    assert {k: s[k] for k in ("v", "phase", "set", "done", "total", "why")} == {
        "v": 1, "phase": "ready", "set": "small", "done": total, "total": total, "why": None}
    assert set(s) == {"v", "phase", "set", "done", "total", "why", "at"}
    assert abs(s["at"] - time.time()) < 60 and isinstance(s["at"], int)


def test_a_second_run_asks_the_network_for_nothing(tmp_path, source):
    sl.load(tmp_path, "small", source.files("small"))
    source.asked.clear()
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert source.asked == [] and state(tmp_path)["phase"] == "ready"


def test_the_service_runs_as_another_user_and_can_read_all_of_it(tmp_path, source):
    files = tmp_path / "files.json"
    files.write_text(json.dumps({"sets": {"small": source.files("small")}}))
    root = tmp_path / "models"
    root.mkdir()
    done = subprocess.run([sys.executable, "-c", _MAIN, str(files)], cwd=BACKEND, preexec_fn=lambda: os.umask(0o077),
                          env={**os.environ, "SPEECH_MODEL_DIR": str(root), "SPEECH_MODEL_SET": ""})
    assert done.returncode == 0
    modes = {str(p.relative_to(root)): p.stat().st_mode & 0o777 for p in root.rglob("*")}
    assert {m for p, m in modes.items() if (root / p).is_dir()} == {0o755}
    assert {m for p, m in modes.items() if (root / p).is_file()} == {0o644}


_MAIN = """
import sys
from pathlib import Path
from app.services import speech_loader as sl
sl.MODELS_FILE = Path(sys.argv[1])
sys.exit(sl.main())
"""


# ── interrupted ─────────────────────────────────────────────────────────
def test_killed_in_the_middle_it_goes_on_from_there(tmp_path, source):
    files = tmp_path / "files.json"
    files.write_text(json.dumps({"sets": {"small": source.files("small")}}))
    root = tmp_path / "models"
    root.mkdir()
    source.delay = 0.05
    run = subprocess.Popen([sys.executable, "-c", _MAIN, str(files)], cwd=BACKEND,
                           env={**os.environ, "SPEECH_MODEL_DIR": str(root), "SPEECH_MODEL_SET": "small"})
    part = root / "stt" / "model.bin.part"
    for _ in range(600):
        if part.exists() and part.stat().st_size > 200_000:
            break
        time.sleep(0.02)
    run.send_signal(signal.SIGKILL)
    run.wait()
    had = part.stat().st_size
    assert 200_000 < had < len(MODEL) and not (root / "stt" / "model.bin").exists()
    assert state(root)["phase"] == "loading"
    source.delay = 0
    source.asked.clear()
    assert sl.load(root, "small", source.files("small")) == 0
    assert source.asked_for("stt/model.bin") == [f"bytes={had}-"]
    assert content(root) == SMALL


def test_a_line_that_breaks_is_taken_up_again(tmp_path, source):
    source.cut_after = [300_000, 300_000]
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert len(source.asked_for("stt/model.bin")) == 3
    assert content(tmp_path) == SMALL


def test_a_source_that_cannot_resume_is_read_from_the_start(tmp_path, source):
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(MODEL[:5000])
    source.ignore_range = True
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert content(tmp_path) == SMALL and len(source.asked_for("stt/model.bin")) == 1


@pytest.mark.parametrize("had", [MODEL, MODEL + b"too long"])
def test_a_part_that_is_whole_or_too_long(tmp_path, source, had):
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(had)
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert source.asked_for("stt/model.bin") == ([] if had == MODEL else [None])
    assert content(tmp_path) == SMALL


# ── damaged ─────────────────────────────────────────────────────────────
def test_one_wrong_byte_in_the_part_is_loaded_again(tmp_path, source):
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(b"X" + MODEL[1:5000])
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert source.asked_for("stt/model.bin") == ["bytes=5000-", None]
    assert content(tmp_path) == SMALL


def test_one_wrong_byte_in_a_finished_file_is_noticed(tmp_path, source):
    sl.load(tmp_path, "small", source.files("small"))
    (tmp_path / "stt" / "model.bin").write_bytes(MODEL[:-1] + b"X")
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert content(tmp_path) == SMALL


def test_a_damaged_file_leaves_at_once_and_its_room_counts(tmp_path, source, monkeypatch):
    sl.load(tmp_path, "small", source.files("small"))
    model = tmp_path / "stt" / "model.bin"
    model.write_bytes(MODEL[:-1] + b"X")
    monkeypatch.setattr(sl, "free_bytes", lambda _: sl.RESERVE + (1000 if model.exists() else len(MODEL) + 1000))
    assert sl.load(tmp_path, "small", [{**f, "url": "http://127.0.0.1:1/x"} for f in source.files("small")]) == sl.EXIT["offline"]
    assert not model.exists()
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert content(tmp_path) == SMALL


def test_a_source_that_stays_wrong_fails_and_nothing_wrong_is_put_in_place(tmp_path, source):
    source.content["/small/stt/model.bin"] = b"X" + MODEL[1:]
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["checksum"]
    s = state(tmp_path)
    assert (s["phase"], s["why"]) == ("failed", "checksum") and s["done"] < s["total"]
    assert len(source.asked_for("stt/model.bin")) == 2
    there = content(tmp_path)
    assert "stt/model.bin" not in there and "stt/model.bin.part" not in there
    assert there["voices/de.onnx"] == SMALL["voices/de.onnx"]


# ── a line that stands still ────────────────────────────────────────────
def test_a_source_that_never_answers_ends_as_offline(tmp_path, source, monkeypatch):
    monkeypatch.setattr(sl, "TIMEOUT", 0.2)
    source.silent.set()
    started = time.monotonic()
    try:
        assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["offline"]
    finally:
        source.silent.clear()
    assert len(source.asked) == 4 and time.monotonic() - started < 10


def test_a_dripping_line_ends_too(tmp_path, source, monkeypatch):
    monkeypatch.setattr(sl, "SLOW_SECONDS", 0.3)
    source.drip = 0.02
    started = time.monotonic()
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["offline"]
    assert len(source.asked) == 4 and time.monotonic() - started < 10
    assert state(tmp_path)["why"] == "offline"


def test_many_breaks_are_fine_as_long_as_it_gets_on(tmp_path, source, monkeypatch):
    monkeypatch.setattr(sl, "SLOW_BYTES", 50_000)
    source.cut_after = [100_000] * 10
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert len(source.asked_for("stt/model.bin")) == 11 and content(tmp_path) == SMALL


# ── something else in the place of a file ───────────────────────────────
@pytest.mark.parametrize("place", ["stt/config.json", "stt/model.bin", "stt/model.bin.part", "state.json", "state.json.tmp"])
@pytest.mark.parametrize("kind", ["folder", "link", "link to a folder"])
def test_what_stands_in_the_place_of_a_file_goes_and_nothing_outside(tmp_path, source, place, kind):
    root, outside = tmp_path / "models", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "keep").write_bytes(b"mine")
    sl.load(root, "small", source.files("small"))
    path = root / place
    path.unlink(missing_ok=True)
    if kind == "folder":
        path.mkdir()
        (path / "x").write_bytes(b"x")
        (path / "link").symlink_to(outside)
    else:
        path.symlink_to(outside / "keep" if kind == "link" else outside)
    assert sl.load(root, "small", source.files("small")) == 0
    assert content(root) == SMALL and not any(p.is_symlink() for p in root.rglob("*"))
    assert {p.name: p.read_bytes() for p in outside.iterdir()} == {"keep": b"mine"}


@pytest.mark.parametrize("old", ["small", "turbo"])
def test_a_link_in_the_place_of_a_folder_is_not_followed(tmp_path, source, old):
    root, outside = tmp_path / "models", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "model.bin.part").write_bytes(b"mine")
    (outside / "model.bin").write_bytes(b"mine")
    (root / "stt").symlink_to(outside)
    (root / "voices").write_bytes(b"a file")
    (root / "other").symlink_to(outside)
    (root / "state.json").write_text(json.dumps({"set": old}))
    assert sl.load(root, "small", source.files("small")) == 0
    (root / "other").unlink()
    assert content(root) == SMALL and not (root / "stt").is_symlink()
    assert {p.name: p.read_bytes() for p in outside.iterdir()} == {"model.bin.part": b"mine", "model.bin": b"mine"}


# ── no internet, no room ────────────────────────────────────────────────
def test_without_internet_it_says_so_and_keeps_what_it_has(tmp_path, source):
    files = [{**f, "url": "http://127.0.0.1:1/x"} for f in source.files("small")]
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(MODEL[:5000])
    assert sl.load(tmp_path, "small", files) == sl.EXIT["offline"]
    s = state(tmp_path)
    assert (s["phase"], s["why"], s["done"]) == ("failed", "offline", 5000)
    assert (tmp_path / "stt" / "model.bin.part").stat().st_size == 5000


def test_too_little_room_is_known_before_anything_is_asked(tmp_path, source, monkeypatch):
    monkeypatch.setattr(sl, "free_bytes", lambda _: 1000)
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["space"]
    assert source.asked == [] and state(tmp_path)["why"] == "space"


@pytest.mark.parametrize("spare, code", [(0, 0), (-1, sl.EXIT["space"])])
def test_the_reserve_stays_free_and_a_part_counts_as_here(tmp_path, source, monkeypatch, spare, code):
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(MODEL[:900_000])
    need = sum(map(len, SMALL.values())) - 900_000
    monkeypatch.setattr(sl, "free_bytes", lambda _: sl.RESERVE + need + spare)
    assert sl.load(tmp_path, "small", source.files("small")) == code
    if code:
        assert source.asked == [] and (tmp_path / "stt" / "model.bin.part").stat().st_size == 900_000


def test_a_complete_model_needs_no_room(tmp_path, source, monkeypatch):
    sl.load(tmp_path, "small", source.files("small"))
    monkeypatch.setattr(sl, "free_bytes", lambda _: 0)
    assert sl.load(tmp_path, "small", source.files("small")) == 0


@pytest.mark.parametrize("had", [0, 300_000])
def test_it_stops_when_somebody_else_eats_the_reserve(tmp_path, source, monkeypatch, had):
    monkeypatch.setattr(sl, "UNSYNCED", 200_000)
    monkeypatch.setattr(sl, "CHUNK", 65536)
    part = tmp_path / "stt" / "model.bin.part"
    if had:
        part.parent.mkdir()
        part.write_bytes(MODEL[:had])

    def free(_):
        squeezed = part.exists() and part.stat().st_size >= had + 200_000
        return sl.RESERVE - 1 if squeezed else sl.RESERVE + 10 * len(MODEL)

    monkeypatch.setattr(sl, "free_bytes", free)
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["space"]
    s = state(tmp_path)
    assert (s["phase"], s["why"]) == ("failed", "space") and not part.exists()


def _full_after(monkeypatch, limit: int):
    """The disk takes `limit` bytes of model data, then nothing at all until a part is gone."""
    real, real_replace, full = sl.write_all, os.replace, {"now": False}

    def write_all(out, data):
        if out.tell() + len(data) > limit:
            full["now"] = True
            raise OSError(errno.ENOSPC, "No space left on device")
        real(out, data)

    def replace(a, b):
        if str(b).endswith("state.json") and full["now"] and list(Path(b).parent.rglob("*.part")):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(a, b)

    monkeypatch.setattr(sl, "write_all", write_all)
    monkeypatch.setattr(sl.os, "replace", replace)


def test_full_in_the_middle_frees_its_part_and_says_space(tmp_path, source, monkeypatch):
    _full_after(monkeypatch, 400_000)
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["space"]
    s = state(tmp_path)
    assert (s["phase"], s["why"]) == ("failed", "space")
    assert list(tmp_path.rglob("*.part")) == [] and not (tmp_path / "stt" / "model.bin").exists()
    assert s["done"] == sum(len(d) for t, d in SMALL.items() if not t.startswith("stt/"))


def test_a_state_that_cannot_be_replaced_is_written_in_place(tmp_path, source, monkeypatch):
    sl.load(tmp_path, "small", source.files("small"))
    (tmp_path / "stt" / "model.bin").unlink()
    real = os.replace

    def replace(a, b):
        if str(b).endswith("state.json"):
            raise OSError(errno.ENOSPC, "No space left on device")
        real(a, b)

    monkeypatch.setattr(sl.os, "replace", replace)
    monkeypatch.setattr(sl, "free_bytes", lambda _: 0)
    assert sl.load(tmp_path, "small", source.files("small")) == sl.EXIT["space"]
    assert (state(tmp_path)["phase"], state(tmp_path)["why"]) == ("failed", "space")


def test_what_it_has_read_goes_to_the_disk_on_the_way(tmp_path, source, monkeypatch):
    # Measured: 1.6 GB over a fast line, and the memory limit of the container
    # was full of bytes waiting for the disk; the kernel killed it every time.
    monkeypatch.setattr(sl, "UNSYNCED", 200_000)
    monkeypatch.setattr(sl, "CHUNK", 65536)
    sizes, real = [], os.fsync

    def fsync(fd):
        sizes.append(os.fstat(fd).st_size)
        real(fd)

    monkeypatch.setattr(sl.os, "fsync", fsync)
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    steps = [s for s in sizes if 200_000 <= s <= len(MODEL)]
    assert len(steps) >= 4 and all(b - a <= 200_000 + 65536 for a, b in zip(steps, steps[1:]))


def test_anything_unexpected_still_ends_as_failed(tmp_path, source, monkeypatch):
    monkeypatch.setattr(sl, "free_bytes", lambda _: 1 / 0)
    assert sl.load(tmp_path, "small", source.files("small")) == 1
    assert (state(tmp_path)["phase"], state(tmp_path)["why"]) == ("failed", None)


# ── two at once ─────────────────────────────────────────────────────────
def test_a_second_loader_leaves_everything_to_the_first(tmp_path, source):
    source.delay = 0.05
    result = []
    first = threading.Thread(target=lambda: result.append(sl.load(tmp_path, "small", source.files("small"))))
    first.start()
    while not (tmp_path / "stt" / "model.bin.part").exists():
        time.sleep(0.01)
    assert sl.load(tmp_path, "turbo", source.files("turbo")) == sl.EXIT["busy"]
    assert state(tmp_path)["set"] == "small"
    first.join()
    assert result == [0] and content(tmp_path) == SMALL
    assert len(source.asked_for("stt/model.bin")) == 1


# ── another size ────────────────────────────────────────────────────────
@pytest.mark.parametrize("old, new, files", [("small", "turbo", TURBO), ("turbo", "small", SMALL)])
def test_another_size_replaces_the_old_one_completely(tmp_path, source, old, new, files):
    sl.load(tmp_path, old, source.files(old))
    source.asked.clear()
    assert sl.load(tmp_path, new, source.files(new)) == 0
    assert content(tmp_path) == files  # no vocabulary or mel settings of the old one
    assert all("/stt/" in path for path, _ in source.asked)


def test_there_and_back_leaves_exactly_the_first_one(tmp_path, source):
    for name in ("small", "turbo", "small"):
        assert sl.load(tmp_path, name, source.files(name)) == 0
    assert content(tmp_path) == SMALL


def test_the_old_size_keeps_working_until_the_new_one_is_whole(tmp_path, source):
    sl.load(tmp_path, "small", source.files("small"))
    source.content["/turbo/stt/model.bin"] = b"wrong"
    assert sl.load(tmp_path, "turbo", source.files("turbo")) != 0
    there = content(tmp_path)
    assert {t: there.get(t) for t in SMALL} == SMALL


def test_model_bin_is_away_while_its_neighbours_change(tmp_path, source, monkeypatch):
    sl.load(tmp_path, "small", source.files("small"))
    seen, real = [], os.replace

    def replace(a, b):
        if "/stt/" in str(b) and not str(b).endswith(".part"):
            seen.append((Path(b).name, (tmp_path / "stt" / "model.bin").exists()))
        real(a, b)

    monkeypatch.setattr(sl.os, "replace", replace)
    sl.load(tmp_path, "turbo", source.files("turbo"))
    assert seen[-1][0] == "model.bin" and len(seen) == 4
    assert not any(there for _, there in seen)


def test_a_good_model_is_not_loaded_again_because_a_neighbour_changed(tmp_path, source):
    sl.load(tmp_path, "small", source.files("small"))
    (tmp_path / "stt" / "config.json").write_bytes(b"damaged")
    source.asked.clear()
    assert sl.load(tmp_path, "small", source.files("small")) == 0
    assert [p for p, _ in source.asked] == ["/small/stt/config.json"]
    assert content(tmp_path) == SMALL


def test_a_part_of_the_other_size_is_not_continued(tmp_path, source):
    (tmp_path / "stt").mkdir()
    (tmp_path / "stt" / "model.bin.part").write_bytes(MODEL[:5000])
    (tmp_path / "state.json").write_text(json.dumps({"v": 1, "phase": "loading", "set": "small"}))
    assert sl.load(tmp_path, "turbo", source.files("turbo")) == 0
    assert source.asked_for("stt/model.bin") == [None]


# ── what it says on the way ─────────────────────────────────────────────
def test_progress_grows_and_is_written_at_most_once_a_second(tmp_path, source, monkeypatch):
    source.delay = 0.15
    written, real = [], os.replace

    def replace(a, b):
        if str(b).endswith("state.json"):
            written.append((time.monotonic(), json.loads(Path(a).read_text())))
        real(a, b)

    monkeypatch.setattr(sl.os, "replace", replace)
    sl.load(tmp_path, "small", source.files("small"))
    middle = [s for _, s in written if s["phase"] == "loading"]
    assert len(middle) >= 3
    assert [s["done"] for s in middle] == sorted(s["done"] for s in middle)
    assert all(0 <= s["done"] <= s["total"] for s in middle)
    times = [t for t, s in written if s["phase"] == "loading"]
    assert all(b - a >= 0.99 for a, b in zip(times, times[1:]))


# ── the real numbers: the tests above replace them ──────────────────────
def test_the_numbers_it_runs_with():
    service = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["speech-loader"]
    assert service["mem_limit"].endswith("m")
    memory = int(service["mem_limit"][:-1]) << 20
    assert 0 < sl.UNSYNCED <= memory // 4 and sl.CHUNK <= sl.UNSYNCED
    assert 10 <= sl.TIMEOUT <= 60
    assert len(sl.WAITS) >= 3 and all(w > 0 for w in sl.WAITS) and sum(sl.WAITS) <= 120
    assert sl.RESERVE == 1 << 30
    # A dripping line: at most half an hour until it ends.
    assert sl.SLOW_BYTES >= 1 << 20 and sl.SLOW_SECONDS * (len(sl.WAITS) + 1) <= 1800


# ── the list and the program itself ─────────────────────────────────────
LIST = json.loads((BACKEND / "app/services/speech_models.json").read_text(encoding="utf-8"))["sets"]


def test_every_model_has_a_fixed_revision_a_size_and_a_checksum():
    assert set(LIST) == {"small", "turbo"}
    for files in LIST.values():
        for f in files:
            assert set(f) == {"target", "url", "size", "sha256"}
            assert re.match(r"^https://huggingface\.co/[\w.-]+/[\w.-]+/resolve/[0-9a-f]{40}/", f["url"]), f["url"]
            assert re.fullmatch(r"[0-9a-f]{64}", f["sha256"]) and f["size"] > 0
            assert re.fullmatch(r"(stt|detect|voices)/[\w.]+", f["target"])
        targets = {f["target"] for f in files}
        assert len(targets) == len(files)
        for folder in ("stt", "detect"):
            assert {f"{folder}/{n}" for n in ("model.bin", "config.json", "tokenizer.json")} <= targets
            assert len([t for t in targets if t.startswith(f"{folder}/vocabulary.")]) == 1
        assert {f"voices/{x}.onnx{end}" for x in ("de", "en") for end in ("", ".json")} <= targets


def test_small_is_what_the_service_is_tested_with():
    theirs = REPO_ROOT / "docker/speech/models.json"
    if not theirs.exists():
        pytest.skip("docker/speech is not in this tree yet")
    by_target = lambda files: sorted(files, key=lambda f: f["target"])  # noqa: E731
    assert by_target(json.loads(theirs.read_text(encoding="utf-8"))["files"]) == by_target(LIST["small"])


def test_it_needs_nothing_but_python():
    code = ("import sys; before=set(sys.modules); import app.services.speech_loader; "
            "print(*{m.split('.')[0] for m in set(sys.modules)-before} - set(sys.stdlib_module_names) - {'app'})")
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_a_size_that_does_not_exist_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("SPEECH_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("SPEECH_MODEL_SET", "huge")
    assert sl.main() == 1 and list(tmp_path.iterdir()) == []
