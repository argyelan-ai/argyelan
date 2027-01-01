"""The command's own oom_score_adj: the kernel kills the command before the agent.

The preload library is built into the image (Dockerfile) and raises the
score of a child whose parent process is ``omp`` (``MC_OOM_PARENT_COMM``).
Tests never create memory pressure: the score file is replaced by a path in
tmp_path through ``MC_OOM_SCORE_FILE``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _compile(tmp_path: Path) -> Path:
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("no C compiler for the preload library test")
    out = tmp_path / "oomscore.so"
    subprocess.run(
        [compiler, "-shared", "-fPIC", "-O2", "-Wall", "-Wextra",
         "-o", str(out), str(ROOT / "oomscore.c")],
        check=True,
    )
    return out


def _run_under(tmp_path: Path, so: Path, parent_comm: str) -> str:
    score = tmp_path / "oom_score_adj"
    score.write_text("0")
    child = (
        "import os, subprocess, sys\n"
        "open('/proc/self/comm', 'w').write(sys.argv[1])\n"
        "env = dict(os.environ)\n"
        "env['LD_PRELOAD'] = sys.argv[2]\n"
        "env['MC_OOM_PARENT_COMM'] = 'omp'\n"
        "env['MC_OOM_SCORE_FILE'] = sys.argv[3]\n"
        "subprocess.run([sys.executable, '-c', 'pass'], env=env, check=True)\n"
    )
    subprocess.run([sys.executable, "-c", child, parent_comm, str(so), str(score)], check=True)
    return score.read_text().strip()


def test_a_child_of_omp_raises_its_own_score(tmp_path):
    so = _compile(tmp_path)
    assert _run_under(tmp_path, so, "omp") == "1000"


def test_a_child_of_another_process_keeps_its_score(tmp_path):
    so = _compile(tmp_path)
    assert _run_under(tmp_path, so, "not-omp") == "0"


def test_the_image_ships_the_preload_and_names_the_parent_comm():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "oomscore.c" in text
    assert "COPY --from=oomscore /oomscore.so /opt/omp-bridge/oomscore.so" in text
    assert "LD_PRELOAD=/opt/omp-bridge/oomscore.so" in text
    assert "MC_OOM_PARENT_COMM=omp" in text
