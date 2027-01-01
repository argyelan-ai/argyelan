"""The omp checksum path through scripts/cli-bridge.py and build-agent-images.sh.

Every checksum must stay attached to its asset and reach the docker build under
its architecture's name; a manifest without the amd64 key must not break the
other images.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BRIDGE = REPO / "scripts" / "cli-bridge.py"
BUILD = REPO / "scripts" / "build-agent-images.sh"


class _Resp:
    def __init__(self, data: bytes, length: int | None = None):
        self._data = data
        self.headers = {"Content-Length": str(len(data) if length is None else length)}
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if n is None or n < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
        else:
            chunk = self._data[self._pos:self._pos + n]
            self._pos += len(chunk)
        return chunk


@pytest.fixture(scope="module")
def bridge(tmp_path_factory):
    logdir = tmp_path_factory.mktemp("bridge-logs")
    old = os.environ.get("CLI_BRIDGE_LOG_DIR")
    os.environ["CLI_BRIDGE_LOG_DIR"] = str(logdir)
    try:
        spec = importlib.util.spec_from_file_location("cli_bridge_omp_checksums", BRIDGE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CLI_BRIDGE_LOG_DIR", None)
        else:
            os.environ["CLI_BRIDGE_LOG_DIR"] = old
    return mod


def test_bridge_hashes_each_omp_asset_under_its_own_key(bridge, monkeypatch):
    contents = {
        "omp-linux-arm64": b"\x7fELF arm64-file-content",
        "omp-linux-x64": b"\x7fELF x64-file-content",
    }
    seen: list[tuple[str, float | None]] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append((url, timeout))
        for name, data in contents.items():
            if url.endswith("/" + name):
                return _Resp(data)
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    result = bridge._fetch_omp_sha256("18.14.2")

    assert result["ok"] is True
    assert result["sha256"] == hashlib.sha256(contents["omp-linux-arm64"]).hexdigest()
    assert result["sha256_amd64"] == hashlib.sha256(contents["omp-linux-x64"]).hexdigest()
    urls = [url for url, _timeout in seen]
    assert len(urls) == 2, urls
    assert sum("/omp-linux-arm64" in url for url in urls) == 1
    assert sum("/omp-linux-x64" in url for url in urls) == 1
    assert all(timeout is not None and timeout >= 300 for _url, timeout in seen)


def test_bridge_downloads_only_the_missing_asset(bridge, monkeypatch):
    seen: list[str] = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        return _Resp(b"\x7fELF x64-only")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    result = bridge._fetch_omp_sha256("18.14.2", {"sha256": "known-arm"})

    assert result["ok"] is True
    assert result["sha256"] == "known-arm"
    assert result["sha256_amd64"] == hashlib.sha256(b"\x7fELF x64-only").hexdigest()
    assert len(seen) == 1 and seen[0].endswith("/omp-linux-x64")


@pytest.mark.parametrize("answer, why", [
    (lambda: _Resp(b"\x7fELF half", length=1000), "incomplete"),
    (lambda: _Resp(b"<html>sign in</html>"), "not a Linux program"),
    (lambda: _Resp(b""), "not a Linux program"),
], ids=["broken-off", "error-page", "empty"])
def test_bridge_gives_no_sum_for_a_download_that_is_not_the_release(answer, why, bridge, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: answer())
    result = bridge._fetch_omp_sha256("18.14.2")
    assert result["ok"] is False and why in result["error"], result
    assert "sha256" not in result and "sign in" not in result["error"]


def _manifest(*, omp_amd64: bool = True) -> dict:
    omp = {"version": "18.14.2", "sha256": "arm64-checksum"}
    if omp_amd64:
        omp["sha256_amd64"] = "amd64-checksum"
    return {
        "openclaude": {"version": "0.30.0"},
        "claude": {"version": "2.1.308"},
        "omp": omp,
        "kimi": {"version": "0.29.1", "sha256": "kimi-checksum"},
        "grok": {"version": "0.2.93"},
    }


def _fake_root(tmp_path: Path, manifest: dict) -> tuple[Path, Path, Path]:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(BUILD, root / "scripts" / "build-agent-images.sh")
    (root / "scripts" / "mc-cli").mkdir()
    (root / "scripts" / "mc-cli" / "mc").write_text("#!/bin/sh\n")
    (root / "docker" / "shared").mkdir(parents=True)
    (root / "docker" / "shared" / "disk-preflight.sh").write_text(
        "mc_disk_preflight() { :; }\nmc_build_cache_cleanup() { :; }\n"
    )
    for name in ("poll.sh", "recycler-lib.sh", "sigforward.sh"):
        (root / "docker" / "shared" / name).write_text("")
    (root / "docker" / "mc-claude-agent").mkdir()
    (root / "docker" / "omp-bridge").mkdir()
    (root / "tools" / "guards").mkdir(parents=True)
    (root / "tools" / "guards" / "a.sh").write_text("")
    (root / "tools" / "guards" / "a.py").write_text("")
    (root / "docker" / "cli-versions.json").write_text(json.dumps(manifest))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.log"
    docker = bindir / "docker"
    docker.write_text("#!/bin/bash\necho \"$*\" >> \"$LOG\"\n")
    docker.chmod(0o755)
    return root, bindir, log


def _run_build(root: Path, bindir: Path, log: Path, *args: str, **extra: str):
    env = dict(os.environ)
    env.update({
        "PATH": f"{bindir}:{env['PATH']}",
        "LOG": str(log),
        "MC_ENV_FILE": str(root.parent / "missing.env"),
        "BUILD_MIN_FREE_GB": "0",
    })
    env.update(extra)
    return subprocess.run(
        ["bash", str(root / "scripts" / "build-agent-images.sh"), *args],
        env=env, capture_output=True, text=True, timeout=60,
    )


def test_build_script_passes_both_omp_checksums_to_docker(tmp_path):
    root, bindir, log = _fake_root(tmp_path, _manifest())
    res = _run_build(root, bindir, log, "omp")

    assert res.returncode == 0, res.stdout + res.stderr
    build_lines = [
        line for line in log.read_text().splitlines() if line.startswith("build ")
    ]
    assert len(build_lines) == 1, build_lines
    line = build_lines[0]
    assert "--build-arg OMP_VERSION=18.14.2" in line
    assert "--build-arg OMP_SHA256_ARM64=arm64-checksum" in line
    assert "--build-arg OMP_SHA256_AMD64=amd64-checksum" in line
    assert "--build-arg OMP_SHA256=" not in line


def test_build_script_passes_the_generic_omp_sha256_override(tmp_path):
    root, bindir, log = _fake_root(tmp_path, _manifest())
    res = _run_build(root, bindir, log, "omp", OMP_SHA256="generic-check")

    assert res.returncode == 0, res.stdout + res.stderr
    line = next(
        line for line in log.read_text().splitlines() if line.startswith("build ")
    )
    assert "--build-arg OMP_SHA256=generic-check" in line


def test_manifest_without_amd64_key_does_not_stop_another_image_build(tmp_path):
    root, bindir, log = _fake_root(tmp_path, _manifest(omp_amd64=False))
    res = _run_build(root, bindir, log, "claude")

    assert res.returncode == 0, res.stdout + res.stderr
    line = next(
        line for line in log.read_text().splitlines() if line.startswith("build ")
    )
    assert "--build-arg CLAUDE_VERSION=2.1.308" in line
