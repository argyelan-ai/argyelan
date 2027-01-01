"""backup.sh free-space memory and status file.

Runs the real script in throwaway folders with fake docker/df/tar/openssl
shims; no real container, backup folder or home is touched.
"""
from __future__ import annotations

import gzip
import os
import pty
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKUP_SH = ROOT / "backup.sh"
STATUS_NAME = "backup-status"

FAKE_DOCKER = r"""#!/bin/bash
if [[ "${1:-}" == "compose" ]]; then
    shift
    while [[ "${1:-}" == "-p" ]]; do shift 2; done
    echo "compose $*" >> "${FAKE_LOG:-/dev/null}"
    case "${1:-}" in
        exec)
            shift
            [[ "${1:-}" == "-T" ]] && shift
            shift
            case "${1:-}" in
                pg_dump)
                    if [[ -n "${FAKE_DUMP_FAIL:-}" ]]; then
                        echo "dump failed" >&2
                        exit 1
                    fi
                    if [[ -n "${FAKE_DUMP_MARKER:-}" ]]; then
                        : > "$FAKE_DUMP_MARKER"
                        sleep "${FAKE_DUMP_SLEEP:-30}"
                    fi
                    printf '%s\n' '-- PostgreSQL database dump' '' 'CREATE TABLE notes (id int);' '' '-- PostgreSQL database dump complete'
                    exit 0
                    ;;
                psql)
                    args="$*"
                    case "$args" in
                        *"--single-transaction"*)
                            cat > /dev/null
                            printf '\n'
                            exit 0
                            ;;
                        *"current_setting('data_directory')"*)
                            echo "1|4096|/var/lib/postgresql/data|/var/lib/postgresql/data/pg_wal"
                            exit 0
                            ;;
                        *"datname ~"*)
                            exit 0
                            ;;
                        *"datname IN ("*)
                            echo "mission_control|4096"
                            exit 0
                            ;;
                    esac
                    # Like the real one: read the whole dump, or gzip dies of a closed pipe.
                    cat > /dev/null
                    printf '\n'
                    exit 0
                    ;;
                df)
                    echo 'Filesystem 1024-blocks Used Available Capacity Mounted'
                    echo "/dev/fake 999999999 1 ${FAKE_FREE_KB:-999999999} 99% /"
                    exit 0
                    ;;
            esac
            exit 0
            ;;
        ps) printf 'db\n'; exit 0 ;;
        *) exit 0 ;;
    esac
fi
if [[ "${1:-}" == "ps" ]]; then exit 0; fi
exit 0
"""

FAKE_DF = r"""#!/bin/bash
echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'
echo "/dev/fake 999999999 1 ${FAKE_FREE_KB:-999999999} 99% /"
"""

_REAL_TAR = shlex.quote(shutil.which("tar") or "/usr/bin/tar")
_REAL_OPENSSL = shlex.quote(shutil.which("openssl") or "/usr/bin/openssl")
_REAL_MV = shlex.quote(shutil.which("mv") or "/usr/bin/mv")

FAKE_TAR = f"""#!/bin/bash
if [[ -n "${{FAKE_TAR_FAIL:-}}" ]]; then
    echo "tar failed" >&2
    exit 1
fi
exec {_REAL_TAR} "$@"
"""

FAKE_OPENSSL = f"""#!/bin/bash
if [[ -n "${{FAKE_OPENSSL_FAIL:-}}" ]]; then
    echo "openssl failed" >&2
    exit 1
fi
exec {_REAL_OPENSSL} "$@"
"""

FAKE_MV = f"""#!/bin/bash
if [[ -n "${{FAKE_MV_FAIL_WHILE_PARTIAL:-}}" ]]; then
    _found=0
    for _f in "$FAKE_MV_FAIL_WHILE_PARTIAL"/*.partial*; do
        [[ -e "$_f" ]] && _found=1
    done
    if [[ "$_found" == 1 ]]; then
        echo "mv: no space left on device" >&2
        exit 1
    fi
fi
if [[ -n "${{FAKE_MV_FAIL:-}}" && "$*" == *".partial"* ]]; then
    echo "mv failed" >&2
    exit 1
fi
exec {_REAL_MV} "$@"
"""


class Env:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        shutil.copy(BACKUP_SH, self.repo / "backup.sh")
        self.home = tmp_path / "home"
        self.mc = self.home / ".mc"
        (self.mc / "agents" / "a1").mkdir(parents=True)
        (self.mc / "agents" / "a1" / "note.md").write_text("data\n")
        self.backups = tmp_path / "mc-backups"
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("df", FAKE_DF),
                           ("tar", FAKE_TAR), ("openssl", FAKE_OPENSSL),
                           ("mv", FAKE_MV)):
            p = self.bindir / name
            p.write_text(body)
            p.chmod(0o755)
        self.log = tmp_path / "compose.log"
        self.status = self.mc / STATUS_NAME
        self.env = {
            **os.environ,
            "PATH": f"{self.bindir}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "MC_BACKUP_DIR": str(self.backups),
            "MC_BACKUP_MIN_FREE_MB": "1",
            "FAKE_LOG": str(self.log),
            "FAKE_FREE_KB": str(1024 * 1024 * 1024),
        }
        for key in ("MC_BACKUP_KEEP", "MC_BACKUP_PASSPHRASE",
                    "MC_BACKUP_PASSPHRASE_FILE", "COMPOSE_PROJECT_NAME",
                    "MC_INSTALL_DIR", "FAKE_DUMP_FAIL", "FAKE_TAR_FAIL",
                    "FAKE_OPENSSL_FAIL", "FAKE_DUMP_MARKER", "FAKE_DUMP_SLEEP",
                    "FAKE_MV_FAIL", "FAKE_MV_FAIL_WHILE_PARTIAL"):
            self.env.pop(key, None)

    def run(self, *args: str, extra: dict | None = None, stdin: str = "", timeout: int = 60):
        return subprocess.run(
            ["bash", str(self.repo / "backup.sh"), *args],
            cwd=self.repo, env={**self.env, **(extra or {})},
            input=stdin, capture_output=True, text=True, timeout=timeout,
        )


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def read_status(path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        assert sep, f"bad status line: {line!r}"
        assert key not in fields, f"duplicate status key: {key}"
        fields[key] = value
    assert set(fields) == {
        "db_kb", "data_kb", "last_success", "last_attempt", "outcome", "reason"
    }, f"unexpected status fields: {fields}"
    assert fields["db_kb"].isdigit() and fields["data_kb"].isdigit()
    assert fields["outcome"] in ("ok", "failed")
    if fields["outcome"] == "ok":
        assert fields["reason"] == ""
    else:
        assert re.fullmatch(r"[a-z_]+", fields["reason"]), fields
    return fields


def status_text(db_kb="0", data_kb="0", last_success="",
                last_attempt="2026-01-01T00:00:00Z",
                outcome="failed", reason="") -> str:
    return (
        f"db_kb={db_kb}\n"
        f"data_kb={data_kb}\n"
        f"last_success={last_success}\n"
        f"last_attempt={last_attempt}\n"
        f"outcome={outcome}\n"
        f"reason={reason}\n"
    )


def _latest_dump(env: Env) -> Path:
    dumps = sorted(env.backups.glob("mc_backup_2*.sql.gz"))
    assert dumps, list(env.backups.iterdir())
    return dumps[-1]


def _data_for(dump: Path) -> Path:
    return Path(str(dump).replace("mc_backup_", "mc_data_").replace(".sql.gz", ".tar.gz"))


def test_newest_data_archive_moved_away_counts_remembered_archive(env):
    payload = env.mc / "agents" / "a1" / "payload.bin"
    payload.write_bytes(os.urandom(250_000))
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    db_kb = int(before["db_kb"])
    data_kb = int(before["data_kb"])
    assert db_kb > 0 and data_kb > 100
    assert before["outcome"] == "ok" and before["last_success"]

    dump = _latest_dump(env)
    data = _data_for(dump)
    moved = env.tmp / "moved-away.tar.gz"
    shutil.move(str(data), moved)
    assert not data.exists()

    # Enough for the dump alone (old wrong estimate), not for dump + remembered data.
    reserve_kb = 1024  # MC_BACKUP_MIN_FREE_MB=1
    free_kb = reserve_kb + int(db_kb * 1.1) + 64
    r = env.run(extra={"FAKE_FREE_KB": str(free_kb)})
    assert r.returncode != 0, r.stdout + r.stderr
    assert "not enough free space" in r.stderr

    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == "no_space"
    assert after["last_attempt"] >= before["last_success"]

    # The refusal says free, needed (remembered data included), reserve and missing.
    m = re.search(
        r"([0-9.]+) MB free, ([0-9.]+) MB needed for the backup, "
        r"(\d+) MB must stay free, ([0-9.]+) MB missing", r.stderr)
    assert m, r.stderr
    free_mb, need_mb, stay_mb, missing_mb = map(float, m.groups())
    assert stay_mb == 1.0
    assert abs((free_mb + missing_mb) - (need_mb + stay_mb)) <= 0.3, m.groups()
    assert need_mb > data_kb / 1024.0
    assert "backup-status" in r.stderr


def test_first_run_creates_status_with_sizes_and_times(env):
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    st = env.status
    assert st.exists()
    assert stat.S_IMODE(st.stat().st_mode) == 0o600
    fields = read_status(st)
    assert int(fields["db_kb"]) > 0
    assert int(fields["data_kb"]) > 0
    assert fields["last_success"]
    assert fields["last_attempt"] == fields["last_success"]
    assert fields["outcome"] == "ok"
    assert fields["reason"] == ""


def test_missing_mc_home_still_backs_up(env):
    shutil.rmtree(env.mc)
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert _latest_dump(env).exists()
    assert not env.mc.exists()


def test_damaged_status_file_is_ignored(env):
    env.status.write_text("db_kb=not-a-number\nthis is broken\n")
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    fields = read_status(env.status)
    assert fields["outcome"] == "ok"
    assert int(fields["db_kb"]) > 0
    assert int(fields["data_kb"]) > 0


@pytest.mark.parametrize("db_value,data_value", [
    ("-5", "-2"),
    ("999999999999999999999999", "1"),
])
def test_bad_numbers_in_status_file_are_ignored(env, db_value, data_value):
    env.status.write_text(status_text(db_kb=db_value, data_kb=data_value,
                                      last_success="2026-01-01T00:00:00Z"))
    r = env.run(extra={"FAKE_FREE_KB": str(2048)})
    assert r.returncode == 0, r.stdout + r.stderr
    fields = read_status(env.status)
    assert fields["outcome"] == "ok"
    assert int(fields["db_kb"]) > 0


def test_nodata_preupdate_checks_db_only_and_keeps_data_size(env):
    payload = env.mc / "agents" / "a1" / "payload.bin"
    payload.write_bytes(os.urandom(250_000))
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    db_kb = int(before["db_kb"])
    data_kb = int(before["data_kb"])
    assert data_kb > 100
    env.status.write_text(status_text(
        db_kb=str(db_kb), data_kb=str(data_kb),
        last_success="2026-01-01T00:00:00Z", last_attempt="2026-01-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    before = read_status(env.status)

    reserve_kb = 1024
    free_kb = reserve_kb + int(db_kb * 1.1) + 64  # not enough for db+data
    r = env.run("preupdate", extra={"FAKE_FREE_KB": str(free_kb)})
    assert r.returncode == 0, r.stdout + r.stderr
    after = read_status(env.status)
    assert after["outcome"] == before["outcome"]
    assert after["reason"] == before["reason"]
    assert after["last_success"] == before["last_success"]
    assert after["last_attempt"] == before["last_attempt"]
    assert after["data_kb"] == before["data_kb"], "nodata must keep remembered data size"
    assert int(after["db_kb"]) > 0
    assert not list(env.backups.glob("mc_data_preupdate_*"))


def test_nodata_refusal_leaves_status_unchanged(env):
    env.status.write_text(status_text(
        db_kb="123", data_kb="456",
        last_success="2026-01-01T00:00:00Z", last_attempt="2026-01-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    before = env.status.read_text()
    r = env.run("preupdate", extra={"FAKE_FREE_KB": "100"})
    assert r.returncode != 0, r.stdout + r.stderr
    assert env.status.read_text() == before


def test_backup_without_passphrase_is_complete_not_failure(env):
    (env.repo / ".env").write_text("SECRETS_ENCRYPTION_KEY=x\n")
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "not backed up" in r.stdout
    fields = read_status(env.status)
    assert fields["outcome"] == "ok"
    assert fields["reason"] == ""
    assert fields["last_success"]


@pytest.mark.parametrize("extra,reason", [
    ({"FAKE_DUMP_FAIL": "1"}, "db_dump"),
    ({"FAKE_TAR_FAIL": "1"}, "data_archive"),
    ({"FAKE_OPENSSL_FAIL": "1", "MC_BACKUP_PASSPHRASE": "pw"}, "env"),
])
def test_failure_records_reason_code_and_keeps_last_success(env, extra, reason):
    (env.repo / ".env").write_text("SECRETS_ENCRYPTION_KEY=x\n")
    first = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"} if reason != "env" else {})
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    if reason == "env":
        # Make the .env present and give it a passphrase, then fail openssl.
        extra = {**extra}
    r = env.run(extra=extra)
    assert r.returncode != 0, r.stdout + r.stderr
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == reason


def test_status_written_when_disk_full_until_partial_removed(env):
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)

    r = env.run(extra={
        "FAKE_DUMP_FAIL": "1",
        "FAKE_MV_FAIL_WHILE_PARTIAL": str(env.backups),
    })
    assert r.returncode != 0, r.stdout + r.stderr
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == "db_dump"
    assert not list(env.backups.glob("*.partial*"))


def test_data_archive_excludes_backup_status_and_tmp(env):
    env.status.write_text(status_text(
        db_kb="11", data_kb="22",
        last_success="2026-01-01T00:00:00Z", last_attempt="2026-01-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    (env.mc / (STATUS_NAME + ".tmp.999")).write_text("temp\n")
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    data = _data_for(_latest_dump(env))
    with tarfile.open(data, "r:gz") as tf:
        names = tf.getnames()
    assert not any("backup-status" in name for name in names), names


def test_restore_keeps_machine_status_against_old_archive(env):
    env.status.write_text(status_text(
        db_kb="111", data_kb="222",
        last_success="2026-02-01T00:00:00Z", last_attempt="2026-02-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    before = env.status.read_text()
    env.backups.mkdir(parents=True)
    dump = env.backups / "mc_backup_2026-01-01_00-00-00.sql.gz"
    with gzip.open(dump, "wt") as fh:
        fh.write("-- PostgreSQL database dump\n\n-- PostgreSQL database dump complete\n")
    old_root = env.tmp / "oldroot"
    old_mc = old_root / ".mc"
    old_mc.mkdir(parents=True)
    (old_mc / STATUS_NAME).write_text(status_text(
        db_kb="1", data_kb="2",
        last_success="", last_attempt="2025-01-01T00:00:00Z",
        outcome="failed", reason="no_space",
    ))
    (old_mc / (STATUS_NAME + ".tmp.999")).write_text("old temp\n")
    data = env.backups / "mc_data_2026-01-01_00-00-00.tar.gz"
    with tarfile.open(data, "w:gz") as tf:
        tf.add(old_mc, arcname=".mc")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert env.status.read_text() == before
    assert not (env.mc / (STATUS_NAME + ".tmp.999")).exists()


def test_unplanned_set_e_exit_records_unknown_and_cleans_partials(env):
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)

    r = env.run(extra={"FAKE_MV_FAIL": "1"})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "mv failed" in r.stderr
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == "unknown"
    assert not list(env.backups.glob("*.partial*"))


def test_term_to_script_records_unknown_and_cleans_partials(env):
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    marker = env.tmp / "signal-started-term"
    proc = subprocess.Popen(
        ["bash", str(env.repo / "backup.sh")],
        cwd=env.repo,
        env={**env.env, "FAKE_DUMP_MARKER": str(marker), "FAKE_DUMP_SLEEP": "30"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "fake pg_dump never started"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert proc.returncode == -15, proc.returncode
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == "unknown"
    assert not list(env.backups.glob("*.partial*"))


def test_ctrl_c_in_terminal_records_and_cleans_partials(env):
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    marker = env.tmp / "ctrl-c-started"
    pid, master = pty.fork()
    if pid == 0:
        os.chdir(env.repo)
        os.execve(
            "/bin/bash",
            ["bash", str(env.repo / "backup.sh")],
            {**env.env, "FAKE_DUMP_MARKER": str(marker), "FAKE_DUMP_SLEEP": "30"},
        )
    status = None
    try:
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "fake pg_dump never started"
        os.write(master, b"\x03")
        deadline = time.time() + 10
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    os.read(master, 4096)
                except OSError:
                    pass
            wpid, st = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                status = st
                break
        assert status is not None, "Ctrl-C did not stop backup"
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.close(master)
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    # bash 3.2 (macOS) goes on after the interrupted dump and names it; newer ones end at once.
    assert after["reason"] in ("unknown", "db_dump")
    assert not list(env.backups.glob("*.partial*"))


def test_leading_zero_sizes_are_ignored(env):
    env.status.write_text(status_text(
        db_kb="08", data_kb="0012",
        last_success="2026-01-01T00:00:00Z", last_attempt="2026-01-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    r = env.run(extra={"FAKE_FREE_KB": "2048"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "value too great for base" not in r.stderr
    fields = read_status(env.status)
    assert fields["outcome"] == "ok"
    for key in ("db_kb", "data_kb"):
        assert fields[key] == "0" or not fields[key].startswith("0"), fields


def test_interactive_passphrase_mismatch_is_not_recorded(env):
    (env.repo / ".env").write_text("SECRETS_ENCRYPTION_KEY=x\n")
    first = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"})
    assert first.returncode == 0, first.stdout + first.stderr
    env.status.write_text(status_text(
        db_kb="1", data_kb="2",
        last_success="2026-01-01T00:00:00Z", last_attempt="2026-01-02T00:00:00Z",
        outcome="ok", reason="",
    ))
    before = env.status.read_text()

    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["bash", str(env.repo / "backup.sh")],
        cwd=env.repo, env=env.env, stdin=slave, stdout=slave, stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    os.write(master, b"first-pass\n")
    time.sleep(0.2)
    os.write(master, b"second-pass\n")
    out = bytearray()
    deadline = time.time() + 10
    while time.time() < deadline:
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if proc.poll() is not None:
            break
    proc.wait(timeout=10)
    os.close(master)
    assert proc.returncode != 0, out.decode(errors="replace")
    assert "passphrases differ" in out.decode(errors="replace")
    assert env.status.read_text() == before


def test_unreadable_passphrase_file_records_env(env):
    (env.repo / ".env").write_text("SECRETS_ENCRYPTION_KEY=x\n")
    first = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"})
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)
    missing = env.tmp / "no-such-passphrase-file"
    r = env.run(extra={"MC_BACKUP_PASSPHRASE_FILE": str(missing)})
    assert r.returncode != 0, r.stdout + r.stderr
    after = read_status(env.status)
    assert after["db_kb"] == before["db_kb"]
    assert after["data_kb"] == before["data_kb"]
    assert after["last_success"] == before["last_success"]
    assert after["outcome"] == "failed"
    assert after["reason"] == "env"


def test_killed_half_way_leaves_old_status(env):
    first = env.run()
    assert first.returncode == 0, first.stdout + first.stderr
    before = read_status(env.status)

    marker = env.tmp / "dump-started"
    proc = subprocess.Popen(
        ["bash", str(env.repo / "backup.sh")],
        cwd=env.repo,
        env={**env.env, "FAKE_DUMP_MARKER": str(marker), "FAKE_DUMP_SLEEP": "30"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "fake pg_dump never started"
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)

    after = read_status(env.status)
    assert after == before


def test_keep_one_rotation_unchanged_and_status_outside_backups(env):
    (env.repo / ".env").write_text("SECRETS_ENCRYPTION_KEY=x\n")
    env.backups.mkdir(parents=True)
    old_names = [
        "mc_backup_2000-01-01_00-00-00.sql.gz",
        "mc_data_2000-01-01_00-00-00.tar.gz",
        "mc_env_2000-01-01_00-00-00.env.enc",
        "mc_backup_2000-01-02_00-00-00.sql.gz",
        "mc_data_2000-01-02_00-00-00.tar.gz",
    ]
    for name in old_names:
        (env.backups / name).write_bytes(b"old")
    (env.backups / "keep.txt").write_text("mine\n")

    r = env.run(extra={"MC_BACKUP_KEEP": "1", "MC_BACKUP_PASSPHRASE": "pw"})
    assert r.returncode == 0, r.stdout + r.stderr
    left = {p.name for p in env.backups.iterdir()}
    old_left = {n for n in old_names if n in left}
    assert not old_left, old_left
    assert "keep.txt" in left
    assert env.status.exists()
    assert env.status.parent == env.mc
    assert STATUS_NAME not in left
