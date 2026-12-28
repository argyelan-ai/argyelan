#!/usr/bin/env python3
"""After a person gives the browser of a place back, the model hears of it once
(ADR-122 §5): the extension, where it is loaded, and that the image has it.
The keeper's half is in backend/tests/test_place_screen_hand.py.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

import acp_client

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_extension():
    r = subprocess.run(["node", str(HERE / "test_mc_hand_note.mjs")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "ALL PASS" in r.stdout, r.stdout + r.stderr


def test_the_extension_asks_at_the_keepers_door():
    port = re.search(r"^DOOR_PORT = (\d+)", (ROOT / "place_screen_keeper.py").read_text(), re.M)[1]
    assert f"127.0.0.1:{port}/mc/hand-back" in (ROOT / "mc-hand-note.mjs").read_text()


def test_the_image_has_it():
    assert re.search(r"^COPY\s+mc-hand-note\.mjs\s+/opt/omp-bridge/mc-hand-note\.mjs$",
                     (ROOT / "Dockerfile").read_text(), re.M)


def command_of(tmp_path, monkeypatch, env: dict, **kw) -> list[str]:
    """What the client starts, with `env`; without `kw` the journal is off."""
    started = []

    def popen(command, **_kw):
        started.append(command)
        raise OSError("not started in a test")

    monkeypatch.setattr(acp_client.subprocess, "Popen", popen)
    client = acp_client.ACPClient(cwd=str(tmp_path), command=["omp", "acp"], env=env, **kw)
    if kw:
        client.on_report(lambda _line: None)
    with pytest.raises(OSError):
        client._ensure_process()
    return started[0]


def test_loaded_in_a_place_only_and_without_the_journal(tmp_path, monkeypatch):
    hook = str(ROOT / "mc-hand-note.mjs")
    env = {"MC_PLACE": "1", "OMP_HAND_NOTE_FILE": hook}
    assert command_of(tmp_path, monkeypatch, env) == ["omp", "acp", "--hook", hook]
    assert command_of(tmp_path, monkeypatch, {**env, "MC_PLACE": ""}) == ["omp", "acp"]
    assert command_of(tmp_path, monkeypatch, {**env, "MC_SEAL_PROFILE": "x"}) == ["omp", "acp"]
    assert command_of(tmp_path, monkeypatch, {**env, "OMP_HAND_NOTE_FILE": hook + ".gone"}) == ["omp", "acp"]


def test_loaded_after_the_report_extension(tmp_path, monkeypatch):
    """Both change what the model reads: the Stop's words are put in order
    first, the note goes into what came out of that."""
    hook = str(ROOT / "mc-hand-note.mjs")
    command = command_of(tmp_path, monkeypatch, {"MC_PLACE": "1", "OMP_HAND_NOTE_FILE": hook},
                         report_hook="/x/mc-chat-ext.mjs")
    assert command == ["omp", "acp", "--hook", "/x/mc-chat-ext.mjs", "--hook", hook]
