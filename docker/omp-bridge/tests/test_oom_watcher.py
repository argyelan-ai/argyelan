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
import acp_chat_pool
import acp_chat_title
from test_acp_chat import FakeClient, SESSION_RESULT, make_session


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


class _LiveProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self):
        return None


class _PidClient(FakeClient):
    def __init__(self, pid: int) -> None:
        super().__init__(session_result=SESSION_RESULT)
        self._proc = _LiveProc(pid)


def _real_session_and_pool(tmp_path: Path):
    default = make_session(tmp_path, _PidClient(100))
    default._client = _PidClient(100)
    pool = acp_chat_pool.build_pool(default, mc=object())
    chat = pool._factory("aaaaaaaa-0000-4000-8000-000000000001")
    chat._client = _PidClient(200)
    pool._chats[chat.chat_id] = chat
    return default, pool


def test_watch_oom_scores_gets_a_callable_with_real_roots(tmp_path, monkeypatch):
    default, pool = _real_session_and_pool(tmp_path)
    monkeypatch.setattr(acp_chat_title.MAKER, "omp_child_pids", lambda: [300])
    assert 100 in default.omp_child_pids()
    assert 200 in pool.omp_child_pids()
    proc = tmp_path / "proc"
    proc.mkdir()
    for pid in (100, 200, 300):
        _fake(proc, pid, 1)
    watch = acp_chat.watch_oom_scores(default, pool, interval=0.01, proc_root=str(proc))
    try:
        assert callable(watch._roots)
        assert set(watch._roots()) == {100, 200, 300}
        assert watch.round() == []
    finally:
        watch.stop()


def test_five_rounds_a_second_and_the_kernels_own_counter():
    assert acp_chat.OOM_SCORE_ROUND_S == 0.2
    assert acp_chat.OomScoreWatcher(lambda: [])._interval == 0.2
    assert acp_chat.MEMORY_EVENTS == "/sys/fs/cgroup/memory.events"


def test_the_started_watcher_protects_from_detached_commands_of_every_chat(tmp_path, monkeypatch):
    """Through `watch_oom_scores`, as the daemon starts it: a command whose
    parent is gone is found only over the family, in the second chat too."""
    default, pool = _real_session_and_pool(tmp_path)
    monkeypatch.setattr(acp_chat_title.MAKER, "omp_child_pids", lambda: [])
    default._client = _FamilyClient(100, 101)
    next(iter(pool._chats.values()))._client = _FamilyClient(200, 201)
    proc = tmp_path / "proc"
    proc.mkdir()
    for pid in (100, 101, 200, 201, 900):
        _fake(proc, pid, 1)
    watch = acp_chat.watch_oom_scores(default, pool, interval=60, proc_root=str(proc))
    try:
        watch.round()
    finally:
        watch.stop()
    assert {pid: _score(proc, pid) for pid in (100, 101, 200, 201, 900)} == {
        100: "0", 101: "1000", 200: "0", 201: "1000", 900: "0"}


class _FamilyClient(_PidClient):
    def __init__(self, root: int, detached: int) -> None:
        super().__init__(root)
        self._family = {root: "1", detached: "2"}

    def family(self, *, glance=False):
        return dict(self._family)


def test_detached_tagged_process_is_raised_through_the_client_family(tmp_path):
    default, pool = _real_session_and_pool(tmp_path)
    default._client = _FamilyClient(100, 101)
    assert acp_chat._daemon_omp_families(default, pool) == [(100, {100: "1", 101: "2"})]
    _fake(tmp_path, 100, 1)
    _fake(tmp_path, 101, 1)  # parent is PID 1: no parent chain to omp
    _fake(tmp_path, 200, 1)  # unrelated
    watch = acp_chat.OomScoreWatcher(
        lambda: [100],
        families=lambda: [(100, {100: "1", 101: "2"})],
        interval=0.01,
        proc_root=str(tmp_path),
    )
    assert watch.round() == [101]
    assert _score(tmp_path, 100) == "0"
    assert _score(tmp_path, 101) == "1000"
    assert _score(tmp_path, 200) == "0"


def test_main_starts_the_watcher_with_real_roots(tmp_path, monkeypatch):
    default, pool = _real_session_and_pool(tmp_path)
    monkeypatch.setattr(acp_chat, "build_session", lambda: default)
    monkeypatch.setattr(acp_chat_pool, "build_pool", lambda session: pool)
    monkeypatch.setattr(acp_chat_title.MAKER, "omp_child_pids", lambda: [300])
    proc = tmp_path / "proc"
    proc.mkdir()
    for pid in (100, 200, 300):
        _fake(proc, pid, 1)
    real_watch = acp_chat.watch_oom_scores
    seen = {}

    def spy(session, watched_pool, **how):
        seen["session"], seen["pool"] = session, watched_pool
        watch = real_watch(session, watched_pool, interval=0.01, proc_root=str(proc))
        seen["roots"] = watch._roots()
        return watch

    class FakeServer:
        def __init__(self, session, path, pool=None):
            self.path = path
            self.chat_session = session
            self.chat_pool = pool

        def serve_forever(self):
            return

        def shutdown(self):
            pass

    monkeypatch.setattr(acp_chat, "watch_oom_scores", spy)
    monkeypatch.setattr(acp_chat, "ChatSocketServer", FakeServer)
    out = []
    thread = threading.Thread(
        target=lambda: out.append(acp_chat.main(["--serve", "--socket", str(tmp_path / "s")])),
        daemon=True,
    )
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    assert out == [0], out
    assert seen["session"] is default and seen["pool"] is pool
    assert set(seen["roots"]) == {100, 200, 300}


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


def test_a_no_is_asked_again_and_ending_reads_afresh(monkeypatch):
    """Between fork and exec a process does not show its mark yet."""
    import builtins
    import io

    import acp_client

    said = [b"OTHER=1"]
    real = builtins.open

    def fake(path, *a, **k):
        return io.BytesIO(said[0]) if str(path) == "/proc/4242/environ" else real(path, *a, **k)

    now = [100.0]
    monkeypatch.setattr(builtins, "open", fake)
    monkeypatch.setattr(acp_client.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(acp_client, "_processes", lambda: {4242: (1, "77")})
    acp_client._ENV_CACHE.clear()
    assert not acp_client._tagged(4242, "t", "77")
    said[0] = f"{acp_client.CHILD_TAG}=t".encode()
    assert not acp_client._tagged(4242, "t", "77"), "a glance a moment later still remembers"
    assert acp_client._tagged(4242, "t"), "whoever ends processes reads afresh"
    assert acp_client._family(None, "t") == {4242: "77"}, "and so does the family it is given"
    assert acp_client._family(None, "t", glance=True) == {}
    now[0] += 2.5
    assert acp_client._tagged(4242, "t", "77")
    said[0] = b""
    now[0] += 60
    assert acp_client._tagged(4242, "t", "77"), "a yes stays"
    acp_client._ENV_CACHE.clear()
