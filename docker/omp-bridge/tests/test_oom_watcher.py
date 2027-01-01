"""The chat daemon raises its omp children's descendants for the OOM killer.

The ``/proc`` tree is replaced by a folder in tmp_path; one test uses real
processes of its own where ``/proc`` exists. No memory pressure is created.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import acp_chat


def _stat(pid: int, comm: str, ppid: int, state: str = "S", start: str = "1") -> str:
    # /proc/<pid>/stat tail: state, ppid, ..., starttime at index 19 after ')'.
    tail = [state, str(ppid)] + ["0"] * 17 + [start]
    return f"{pid} ({comm}) " + " ".join(tail) + "\n"


def _fake(root: Path, pid: int, ppid: int, score: str = "0",
          comm: str = "proc", state: str = "S", start: str = "1",
          score_file: bool = True) -> Path:
    folder = root / str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stat").write_text(_stat(pid, comm, ppid, state, start))
    if score_file:
        (folder / "oom_score_adj").write_text(score)
    return folder


def _score(root: Path, pid: int) -> str:
    return (root / str(pid) / "oom_score_adj").read_text()


def test_descendants_yes_omp_no_daemon_no_others_no(tmp_path):
    _fake(tmp_path, 100, 1)          # omp (the root)
    _fake(tmp_path, 101, 100)        # direct command
    _fake(tmp_path, 102, 101)        # test worker under it
    _fake(tmp_path, 103, 102)        # deep descendant
    _fake(tmp_path, os.getpid(), 100)  # the daemon, even if listed under omp
    _fake(tmp_path, 200, 1)          # unrelated process
    _fake(tmp_path, 201, 200)        # its child

    marked = acp_chat.raise_descendant_oom_scores([100], proc_root=str(tmp_path))

    assert sorted(marked) == [101, 102, 103]
    assert _score(tmp_path, 100) == "0", "omp itself stays at 0"
    assert _score(tmp_path, os.getpid()) == "0", "the daemon stays at 0"
    assert _score(tmp_path, 200) == "0" and _score(tmp_path, 201) == "0"


def test_odd_process_names_are_parsed(tmp_path):
    _fake(tmp_path, 100, 1)
    _fake(tmp_path, 101, 100, comm="odd ) name with spaces (x")

    assert acp_chat.raise_descendant_oom_scores([100], proc_root=str(tmp_path)) == [101]
    assert _score(tmp_path, 101) == "1000"


def test_a_value_already_higher_is_not_lowered(tmp_path):
    _fake(tmp_path, 100, 1)
    _fake(tmp_path, 101, 100, score="1500")
    _fake(tmp_path, 102, 100, score="1000")
    _fake(tmp_path, 103, 100, score="999")

    assert sorted(acp_chat.raise_descendant_oom_scores([100], proc_root=str(tmp_path))) == [103]
    assert _score(tmp_path, 101) == "1500"
    assert _score(tmp_path, 102) == "1000"
    assert _score(tmp_path, 103) == "1000"


def test_a_vanished_process_is_normal(tmp_path):
    _fake(tmp_path, 100, 1)
    _fake(tmp_path, 101, 100, score_file=False)  # stat seen, oom_score_adj gone
    _fake(tmp_path, 102, 100)
    folder = _fake(tmp_path, 103, 100, score_file=False)
    (folder / "stat").unlink()  # gone before the round reads it

    assert acp_chat.raise_descendant_oom_scores([100], proc_root=str(tmp_path)) == [102]
    assert _score(tmp_path, 100) == "0"


def test_nothing_happens_without_proc(tmp_path):
    missing = tmp_path / "no-proc"
    assert acp_chat.raise_descendant_oom_scores([1], proc_root=str(missing)) == []
    watcher = acp_chat.OomScoreWatcher(lambda: [1], interval=0.01, proc_root=str(missing))
    try:
        assert watcher.start() is False
        assert watcher._thread is None
    finally:
        watcher.stop()


def test_real_processes_of_its_own(tmp_path):
    if not os.path.isdir("/proc"):
        pytest.skip("/proc not available")
    child_code = (
        "import os, subprocess, sys, time\n"
        "grand = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        "print(os.getpid(), grand.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    root_code = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', sys.argv[1]], "
        "stdout=subprocess.PIPE, text=True)\n"
        "line = child.stdout.readline().strip()\n"
        "print(os.getpid(), child.pid, line, flush=True)\n"
        "time.sleep(30)\n"
    )
    root = subprocess.Popen(
        [sys.executable, "-c", root_code, child_code],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        start_new_session=True,
    )
    try:
        line = root.stdout.readline().strip()
        assert line, "root did not report its children"
        parts = [int(p) for p in line.split()]
        root_pid, child_pid, grand_pid = parts[0], parts[1], parts[2]
        assert root_pid == root.pid
        root_before = Path(f"/proc/{root_pid}/oom_score_adj").read_text().strip()

        marked = acp_chat.raise_descendant_oom_scores([root_pid], proc_root="/proc")

        assert child_pid in marked and grand_pid in marked
        assert Path(f"/proc/{child_pid}/oom_score_adj").read_text().strip() == "1000"
        assert Path(f"/proc/{grand_pid}/oom_score_adj").read_text().strip() == "1000"
        assert Path(f"/proc/{root_pid}/oom_score_adj").read_text().strip() == root_before
    finally:
        try:
            os.killpg(root.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            root.wait(timeout=5)
        except Exception:  # noqa: BLE001 — test cleanup
            pass
        if root.stdout is not None:
            root.stdout.close()


class _FlakyWatcher(acp_chat.OomScoreWatcher):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.calls = 0
        self.again = threading.Event()

    def round(self):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("round failed")
        self.again.set()
        return []


def test_a_round_error_does_not_end_the_thread(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    watcher = _FlakyWatcher(lambda: [], interval=0.01, proc_root=str(proc))
    try:
        assert watcher.start() is True
        assert watcher.again.wait(2.0), "the thread stopped after an exception"
        assert watcher._thread is not None and watcher._thread.is_alive()
        assert watcher.calls >= 2
    finally:
        watcher.stop()
    assert watcher._thread is not None and not watcher._thread.is_alive()
