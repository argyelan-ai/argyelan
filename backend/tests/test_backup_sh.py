"""backup.sh never destroys data it cannot replace.

The old restore dropped the database *before* it looked at the archive: a
truncated ``.sql.gz`` left an empty database behind. These tests drive the
real ``backup.sh`` against a throwaway ``postgres:16-alpine`` container.

``docker compose`` is replaced by a small shim on ``PATH``: ``exec -T db …``
is forwarded to the throwaway container, every other compose call (stop,
start, ps, config) is only recorded in a log, so the tests can assert the
order "check archive → safety copy → stop services → drop". Nothing here
touches a running Mission Control stack.
"""

from __future__ import annotations

import gzip
import os
import shlex
import signal
import shutil
import stat
import subprocess
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKUP_SH = ROOT / "backup.sh"
REAL_DOCKER = shutil.which("docker")


def _docker_ok() -> bool:
    if REAL_DOCKER is None or shutil.which("bash") is None:
        return False
    try:
        return subprocess.run([REAL_DOCKER, "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = [
    pytest.mark.skipif(not _docker_ok(), reason="needs bash and a docker daemon"),
    # Only ever touches the container this module starts (mc-test-backup-<random>).
    pytest.mark.throwaway_docker,
]

SHIM = r"""#!/bin/bash
# Test shim for `docker`.
#   docker compose [-p PROJECT] ...   db exec goes to the throwaway
#                                     container; every call — with any -p it
#                                     carried — is logged to $FAKE_LOG so
#                                     tests can assert which project name
#                                     backup.sh picked.
#   docker ps --filter ... --format   answers from $FAKE_CONTAINERS ("project
#                                     <TAB> working_dir <TAB> service" per
#                                     line), filtered the same way backup.sh's
#                                     real compose-project lookup filters —
#                                     so that lookup is exercised for real,
#                                     not just stubbed.
# Any other docker call is refused, so the script under test can never reach
# a real container.
if [[ "${1:-}" == "compose" ]]; then
    shift
    project=""
    while [[ "${1:-}" == "-p" ]]; do project="$2"; shift 2; done
    echo "compose ${project:+-p $project }$*" >> "$FAKE_LOG"
    case "${1:-}" in
        exec)
            shift
            [[ "${1:-}" == "-T" ]] && shift
            shift   # service name (db)
            if [[ "${1:-}" == "df" && -n "${FAKE_PG_FREE_KB:-}" ]]; then
                printf 'Filesystem 1024-blocks Used Available Capacity Mounted\n'
                free="$FAKE_PG_FREE_KB"
                [[ "$*" == *pg_wal* && -n "${FAKE_PG_WAL_FREE_KB:-}" ]] && free="$FAKE_PG_WAL_FREE_KB"
                printf '/dev/fake 999999999 1 %s 1%% /var/lib/postgresql/data\n' "$free"
                exit 0
            fi
            if [[ "${1:-}" == "psql" ]]; then
                if [[ -n "${FAKE_DB_DOWN_MARKER:-}" && -f "$FAKE_DB_DOWN_MARKER" ]]; then
                    echo "connection to server failed" >&2
                    exit 1
                fi
                if [[ -n "${FAKE_FAIL_ALTER_ROLE:-}" && "$*" != *" -c "* && "$*" != *"--single-transaction"* && "$*" != *"-tAc"* ]]; then
                    echo "alter role failed" >&2
                    exit 1
                fi
                if [[ -n "${FAKE_INT_AFTER_ALTER_ROLE:-}" && ! -f "$FAKE_INT_AFTER_ALTER_ROLE" && "$*" != *" -c "* && "$*" != *"--single-transaction"* && "$*" != *"-tAc"* ]]; then
                    : > "$FAKE_INT_AFTER_ALTER_ROLE"
                    "$REAL_DOCKER" exec -i "$PG_CONTAINER" "$@"
                    trap '' INT
                    kill -INT 0  # Ctrl-C the moment the new password is set; the test gives the run a group of its own
                    exit 0
                fi
                if [[ -n "${FAKE_FAIL_ROLLBACK:-}" && "$*" == *"ALLOW_CONNECTIONS true"* && "$*" != *"ALLOW_CONNECTIONS false"* ]]; then
                    echo "rollback failed" >&2
                    exit 1
                fi
                if [[ -n "${FAKE_DB_DOWN_AFTER_SWAP:-}" && "$*" == *"ALTER DATABASE"* && "$*" == *"RENAME TO"* && "$*" == *"ALLOW_CONNECTIONS false"* ]]; then
                    "$REAL_DOCKER" exec -i "$PG_CONTAINER" "$@"
                    rc=$?
                    : > "$FAKE_DB_DOWN_MARKER"
                    exit $rc
                fi
            fi
            exec "$REAL_DOCKER" exec -i "$PG_CONTAINER" "$@"
            ;;
        start)
            if [[ -n "${FAKE_FAIL_START:-}" ]]; then
                echo "start failed" >&2
                exit 1
            fi
            exit 0
            ;;
        ps)
            if [[ "$*" == *"--services"* ]]; then
                printf 'db\nbackend\nmc-worker\n'
                exit 0
            fi
            if [[ "$*" == *" -q "* || "$*" == *"--quiet"* ]]; then
                printf 'cid-backend\n'
                exit 0
            fi
            exit 0
            ;;
        config)
            printf 'db\nbackend\nmc-worker\nfrontend\n'
            exit 0
            ;;
        *)
            exit 0
            ;;
    esac
fi
if [[ "${1:-}" == "inspect" ]]; then
    printf '%s\n' "${FAKE_BACKEND_HEALTH:-healthy}"
    exit 0
fi
if [[ "${1:-}" == "ps" ]]; then
    shift
    service="" wd=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --filter)
                case "$2" in
                    label=com.docker.compose.service=*)
                        service="${2#label=com.docker.compose.service=}" ;;
                    label=com.docker.compose.project.working_dir=*)
                        wd="${2#label=com.docker.compose.project.working_dir=}" ;;
                esac
                shift 2 ;;
            --format) shift 2 ;;
            -a) shift ;;
            *) shift ;;
        esac
    done
    while IFS=$'\t' read -r proj proj_wd svc; do
        [[ -z "$proj" ]] && continue
        [[ -n "$service" && "$svc" != "$service" ]] && continue
        [[ -n "$wd" && "$proj_wd" != "$wd" ]] && continue
        printf '%s\n' "$proj"
    done <<< "${FAKE_CONTAINERS:-}"
    exit 0
fi
echo "test shim: refusing 'docker $*'" >&2
exit 97
"""


@pytest.fixture(scope="module")
def pg_container():
    name = f"mc-test-backup-{uuid.uuid4().hex[:10]}"
    subprocess.run(
        [REAL_DOCKER, "run", "--rm", "-d", "--name", name,
         "-e", "POSTGRES_USER=mc", "-e", "POSTGRES_DB=mission_control",
         "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:16-alpine"],
        check=True, capture_output=True, timeout=180,
    )
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            ok = subprocess.run(
                [REAL_DOCKER, "exec", name, "psql", "-U", "mc", "-d", "mission_control",
                 "-tAc", "select 1"], capture_output=True, text=True,
            )
            if ok.returncode == 0 and ok.stdout.strip() == "1":
                break
            time.sleep(0.5)
        else:
            pytest.fail("throwaway postgres did not come up")
        yield name
    finally:
        subprocess.run([REAL_DOCKER, "rm", "-f", name], capture_output=True)


def _psql(container: str, sql: str, db: str = "mission_control") -> subprocess.CompletedProcess:
    return subprocess.run(
        [REAL_DOCKER, "exec", "-i", container, "psql", "-U", "mc", "-d", db, "-v", "ON_ERROR_STOP=1",
         "-tAc", sql], capture_output=True, text=True,
    )


def _rows(container: str) -> int | None:
    r = _psql(container, "select count(*) from notes")
    return int(r.stdout.strip()) if r.returncode == 0 else None


@pytest.fixture
def env(tmp_path: Path, pg_container: str):
    """A fake repo dir (holding a copy of backup.sh), HOME, backup dir and shim."""
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(BACKUP_SH, repo / "backup.sh")
    home = tmp_path / "home"
    (home / ".mc" / "agents" / "a1").mkdir(parents=True)
    (home / ".mc" / "agents" / "a1" / "agent.env").write_text("TOKEN=original\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(SHIM)
    (bindir / "docker").chmod(0o755)
    log = tmp_path / "compose.log"
    log.write_text("")

    # fresh database with known content, and no leftovers from an earlier test
    left = _psql(pg_container, "select datname from pg_database where datname like 'mission_control\\_restore\\_%' "
                               "or datname like 'mission_control\\_old\\_%'", db="postgres")
    for db in left.stdout.split():
        _psql(pg_container, f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)', db="postgres")
    _psql(pg_container, "DROP DATABASE IF EXISTS mission_control WITH (FORCE)", db="postgres")
    _psql(pg_container, "CREATE DATABASE mission_control OWNER mc", db="postgres")
    r = _psql(pg_container, "create table notes(id int primary key, body text);"
                            "insert into notes select g, 'n'||g from generate_series(1,5) g")
    assert r.returncode == 0, r.stderr

    run_env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(home),
        "REAL_DOCKER": REAL_DOCKER,
        "PG_CONTAINER": pg_container,
        "FAKE_LOG": str(log),
        "MC_BACKUP_DIR": str(tmp_path / "mc-backups"),
    }
    run_env.pop("MC_BACKUP_KEEP", None)
    run_env.pop("MC_BACKUP_PASSPHRASE", None)
    run_env.pop("COMPOSE_PROJECT_NAME", None)
    run_env.pop("FAKE_CONTAINERS", None)
    for key in ("FAKE_FAIL_START", "FAKE_FAIL_ROLLBACK", "FAKE_FAIL_ALTER_ROLE",
                "FAKE_DB_DOWN_AFTER_SWAP", "FAKE_DB_DOWN_MARKER", "FAKE_BACKEND_HEALTH",
                "FAKE_PG_FREE_KB", "MC_RESTORE_FROM_UPDATE", "MC_RESTORE_DB_WAIT",
                "MC_RESTORE_HEALTH_TIMEOUT"):
        run_env.pop(key, None)

    class E:
        pass

    e = E()
    e.repo, e.home, e.log, e.env, e.pg = repo, home, log, run_env, pg_container
    e.backups = tmp_path / "mc-backups"

    def run(*args: str, stdin: str = "y\n", extra: dict | None = None):
        return subprocess.run(
            ["bash", str(repo / "backup.sh"), *args], cwd=repo, env={**run_env, **(extra or {})},
            input=stdin, capture_output=True, text=True, timeout=180,
        )

    e.run = run
    return e


def _make_backup(e) -> Path:
    r = e.run()
    assert r.returncode == 0, r.stdout + r.stderr
    dumps = sorted(e.backups.glob("mc_backup_2*.sql.gz"))
    assert dumps, f"no dump written: {r.stdout}{r.stderr}"
    return dumps[-1]


# ── restore: check first, change later ──────────────────────────────────────

def _pg_dump_gz(e) -> bytes:
    """A real dump of the throwaway DB, made without backup.sh."""
    out = subprocess.run(
        [REAL_DOCKER, "exec", e.pg, "pg_dump", "-U", "mc", "mission_control"],
        check=True, capture_output=True,
    ).stdout
    return gzip.compress(out)


def test_truncated_archive_aborts_and_leaves_db_unchanged(env):
    data = _pg_dump_gz(env)
    broken = env.repo / "broken.sql.gz"
    broken.write_bytes(data[: len(data) // 2])

    r = env.run("restore", str(broken))

    assert _rows(env.pg) == 5, "database must be untouched"
    assert r.returncode != 0
    assert "damaged" in (r.stdout + r.stderr).lower()
    log = env.log.read_text()
    assert "stop" not in log and "DROP" not in log


def test_dump_without_completion_footer_aborts(env):
    """A pg_dump that died mid-way but whose gzip stream closed cleanly."""
    partial = env.repo / "partial.sql.gz"
    with gzip.open(partial, "wt") as fh:
        fh.write("--\n-- PostgreSQL database dump\n--\n\nCREATE TABLE half (id int);\n")

    r = env.run("restore", str(partial))

    assert r.returncode != 0
    assert _rows(env.pg) == 5


def test_restore_makes_safety_copy_then_stops_backend_and_worker(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'new' from generate_series(6,9) g")
    (env.home / ".mc" / "agents" / "a1" / "agent.env").write_text("TOKEN=changed\n")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    assert (env.home / ".mc" / "agents" / "a1" / "agent.env").read_text() == "TOKEN=original\n"

    safety = list(env.backups.glob("mc_backup_pre-restore_*.sql.gz"))
    assert len(safety) == 1, "the current state must be saved before anything is dropped"
    with gzip.open(safety[0], "rt") as fh:
        body = fh.read()
    assert "\tnew\n" in body, "safety copy holds the state from before the restore"
    assert list(env.backups.glob("mc_data_pre-restore_*.tar.gz"))

    lines = env.log.read_text().splitlines()
    # Every logged call carries -p repo (see test_backup_passes_the_detected_
    # project_name_to_every_compose_call) — match on the subcommand, not the
    # start of the line.
    idx_stop_backend = next(i for i, ln in enumerate(lines) if " stop " in ln and "backend" in ln)
    idx_stop_worker = next(i for i, ln in enumerate(lines) if " stop " in ln and "mc-worker" in ln)
    idx_drop = next(i for i, ln in enumerate(lines) if "DROP DATABASE" in ln)
    idx_dump = next(i for i, ln in enumerate(lines) if "pg_dump" in ln)
    idx_start = next(i for i, ln in enumerate(lines) if " start " in ln and "mc-worker" in ln)
    assert idx_dump < idx_stop_backend < idx_drop
    assert idx_stop_worker < idx_drop
    assert idx_start < idx_drop, "the old database is dropped only after the services are back up"


def test_newest_damaged_archive_is_never_picked(env):
    good = _make_backup(env)
    time.sleep(1.1)
    newer = env.backups / "mc_backup_2099-01-01_00-00-00.sql.gz"
    newer.write_bytes(good.read_bytes()[:100])
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", "--yes", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert good.name in r.stdout
    assert _rows(env.pg) == 5


def test_damaged_data_archive_aborts_before_any_change(env):
    dump = _make_backup(env)
    data_archive = Path(str(dump).replace("mc_backup_", "mc_data_").replace(".sql.gz", ".tar.gz"))
    data_archive.write_bytes(data_archive.read_bytes()[:50])
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", stdin="")

    assert r.returncode != 0
    assert _rows(env.pg) == 6
    assert "DROP" not in env.log.read_text()


def test_legacy_backups_dir_is_still_read(env):
    """Installations from before MC_BACKUP_DIR keep their ./backups."""
    legacy = env.repo / "backups"
    legacy.mkdir()
    dump = _make_backup(env)
    moved = legacy / dump.name
    shutil.move(dump, moved)
    data_archive = Path(str(dump).replace("mc_backup_", "mc_data_").replace(".sql.gz", ".tar.gz"))
    shutil.move(data_archive, legacy / data_archive.name)

    listing = env.run("list", stdin="")
    assert listing.returncode == 0, listing.stderr
    assert moved.name in listing.stdout

    _psql(env.pg, "insert into notes values (42, 'later')")
    r = env.run("restore", "--yes", stdin="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5


# ── backup: honest and private ──────────────────────────────────────────────

def test_backup_files_are_private(env):
    dump = _make_backup(env)
    data_archive = Path(str(dump).replace("mc_backup_", "mc_data_").replace(".sql.gz", ".tar.gz"))
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
    assert stat.S_IMODE(data_archive.stat().st_mode) == 0o600
    assert stat.S_IMODE(env.backups.stat().st_mode) == 0o700


def test_keep_is_configurable_and_only_counts_daily_backups(env):
    env.backups.mkdir(mode=0o700)
    keepsake = env.backups / "mc_backup_pre-restore_2000-01-01_00-00-00.sql.gz"
    keepsake.write_bytes(b"x")
    for _ in range(3):
        r = env.run(extra={"MC_BACKUP_KEEP": "2"})
        assert r.returncode == 0, r.stdout + r.stderr
        time.sleep(1.1)
    assert len(list(env.backups.glob("mc_backup_2*.sql.gz"))) == 2
    assert len(list(env.backups.glob("mc_data_2*.tar.gz"))) == 2
    assert keepsake.exists(), "rotation must not touch safety copies"


def test_default_keep_is_seven(env):
    env.backups.mkdir(mode=0o700)
    for day in range(1, 8):
        (env.backups / f"mc_backup_2000-01-0{day}_00-00-00.sql.gz").write_bytes(b"x")
    _make_backup(env)
    left = sorted(p.name for p in env.backups.glob("mc_backup_2*.sql.gz"))
    assert len(left) == 7
    assert "mc_backup_2000-01-01_00-00-00.sql.gz" not in left, "the oldest one goes"


def test_failing_mc_data_archive_is_loud(env):
    secret = env.home / ".mc" / "unreadable"
    secret.write_text("x")
    secret.chmod(0)
    try:
        if os.access(secret, os.R_OK):
            pytest.skip("running as root: cannot make a file unreadable")
        r = env.run()
    finally:
        secret.chmod(0o600)
    assert r.returncode != 0
    assert "mc data" in (r.stdout + r.stderr).lower()
    assert not list(env.backups.glob("mc_data_2*.tar.gz")), "no half archive that looks complete"


def test_backup_dir_inside_mc_home_is_refused(env):
    r = env.run(extra={"MC_BACKUP_DIR": str(env.home / ".mc" / "backups")})
    assert r.returncode != 0
    assert not (env.home / ".mc" / "backups").exists() or not list((env.home / ".mc" / "backups").iterdir())


def test_backup_refuses_when_disk_cannot_hold_another_one(env, tmp_path):
    _make_backup(env)
    before = sorted(p.name for p in env.backups.iterdir())
    fake = tmp_path / "fakedf"
    fake.mkdir()
    (fake / "df").write_text(
        "#!/bin/bash\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
        "echo '/dev/fake 100 99 1 99% /'\n"
    )
    (fake / "df").chmod(0o755)
    time.sleep(1.1)

    r = env.run(extra={"PATH": f"{fake}:{env.env['PATH']}"})

    assert r.returncode != 0
    assert "not enough free space" in r.stderr
    assert sorted(p.name for p in env.backups.iterdir()) == before


def test_dir_prints_the_configured_folder_and_reads_env_file(env):
    (env.repo / ".env").write_text("MC_BACKUP_DIR=~/elsewhere\n")
    env_no_var = {k: v for k, v in env.env.items() if k != "MC_BACKUP_DIR"}
    r = subprocess.run(["bash", str(env.repo / "backup.sh"), "dir"], cwd=env.repo, env=env_no_var,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(env.home / "elsewhere")


def test_auto_pick_skips_a_pair_whose_data_archive_is_damaged(env):
    older = _make_backup(env)
    time.sleep(1.1)
    newer = _make_backup(env)
    assert newer != older
    newer_data = Path(str(newer).replace("mc_backup_", "mc_data_").replace(".sql.gz", ".tar.gz"))
    newer_data.write_bytes(newer_data.read_bytes()[:50])
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", "--yes", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert f"Database restored from: {older}" in r.stdout
    assert _rows(env.pg) == 5


# ── review fixes: modes, disk, old installs, transaction ────────────────────

def test_restore_keeps_the_file_modes_from_the_archive(env):
    """backup.sh runs under umask 077; extraction must not make ~/.mc private.

    Containers with another uid read shared files (e.g. screenshots) after a
    restore — a 0644 file must come back 0644, a 0755 folder 0755.
    """
    shared = env.home / ".mc" / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    (shared / "new.txt").write_text("a")
    (shared / "new.txt").chmod(0o644)
    kept = env.home / ".mc" / "kept.txt"
    kept.write_text("b")
    kept.chmod(0o644)
    dump = _make_backup(env)
    shutil.rmtree(shared)
    kept.write_text("changed")
    kept.chmod(0o644)

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE((shared / "new.txt").stat().st_mode) == 0o644
    assert kept.read_text() == "b"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o644


def _fake_df(tmp_path: Path, free_kb: int) -> Path:
    fake = tmp_path / "fakedf"
    fake.mkdir(exist_ok=True)
    (fake / "df").write_text(
        "#!/bin/bash\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
        f"echo '/dev/fake 999999999 1 {free_kb} 99% /'\n"
    )
    (fake / "df").chmod(0o755)
    return fake


def test_first_backup_still_keeps_a_free_space_reserve(env, tmp_path):
    """No earlier backup to measure: the reserve alone must still be checked."""
    fake = _fake_df(tmp_path, 1024 * 1024)  # 1 GB free, default reserve is larger

    r = env.run(extra={"PATH": f"{fake}:{env.env['PATH']}"})

    assert r.returncode != 0
    assert "not enough free space" in r.stderr
    assert not env.backups.exists() or not list(env.backups.glob("mc_*"))


def test_reserve_is_added_to_the_size_of_the_last_backup(env, tmp_path):
    _make_backup(env)
    before = sorted(p.name for p in env.backups.iterdir())
    fake = _fake_df(tmp_path, 3 * 1024 * 1024)  # room for the tiny backup, not for the reserve
    time.sleep(1.1)

    r = env.run(extra={"PATH": f"{fake}:{env.env['PATH']}", "MC_BACKUP_MIN_FREE_MB": "4096"})
    assert r.returncode != 0
    assert "not enough free space" in r.stderr
    assert sorted(p.name for p in env.backups.iterdir()) == before

    r = env.run(extra={"PATH": f"{fake}:{env.env['PATH']}", "MC_BACKUP_MIN_FREE_MB": "1024"})
    assert r.returncode == 0, r.stdout + r.stderr


def test_rotation_counts_the_old_backups_folder(env):
    """Old ./backups plus a new folder must not double the disk use."""
    legacy = env.repo / "backups"
    legacy.mkdir()
    for day in (1, 2, 3):
        (legacy / f"mc_backup_2000-01-0{day}_00-00-00.sql.gz").write_bytes(b"x")
        (legacy / f"mc_data_2000-01-0{day}_00-00-00.tar.gz").write_bytes(b"x")
    (legacy / "backup.log").write_text("log\n")
    (legacy / "mc_backup_pre-restore_2000-01-01_00-00-00.sql.gz").write_bytes(b"x")

    r = env.run(extra={"MC_BACKUP_KEEP": "2"})

    assert r.returncode == 0, r.stdout + r.stderr
    left = sorted(p.name for p in legacy.glob("mc_backup_2*.sql.gz"))
    assert left == ["mc_backup_2000-01-03_00-00-00.sql.gz"], left
    assert sorted(p.name for p in legacy.glob("mc_data_2*.tar.gz")) == ["mc_data_2000-01-03_00-00-00.tar.gz"]
    assert len(list(env.backups.glob("mc_backup_2*.sql.gz"))) == 1
    assert (legacy / "backup.log").exists()
    assert (legacy / "mc_backup_pre-restore_2000-01-01_00-00-00.sql.gz").exists()


def test_scheduler_that_runs_another_copy_uses_the_install_in_its_working_dir(env, tmp_path):
    """Old schedules run a backup.sh from elsewhere with the install as cwd.

    The old script worked relative to the working directory; settings in that
    install's .env (and its ./backups) must still be found.
    """
    elsewhere = tmp_path / "checkout"
    elsewhere.mkdir()
    shutil.copy(BACKUP_SH, elsewhere / "backup.sh")
    (env.repo / "docker-compose.yml").write_text("services: {}\n")
    (env.repo / ".env").write_text("MC_BACKUP_DIR=~/from-install-env\n")
    env_no_var = {k: v for k, v in env.env.items() if k != "MC_BACKUP_DIR"}

    r = subprocess.run(["bash", str(elsewhere / "backup.sh"), "dir"], cwd=env.repo, env=env_no_var,
                       capture_output=True, text=True)

    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(env.home / "from-install-env")


def test_relative_restore_path_is_taken_from_where_you_stand(env, tmp_path):
    dump = _make_backup(env)
    here = tmp_path / "here"
    (here / "sub").mkdir(parents=True)
    shutil.copy(dump, here / "sub" / "copy.sql.gz")
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = subprocess.run(["bash", str(env.repo / "backup.sh"), "restore", "sub/copy.sql.gz", "--yes",
                        "--no-safety-copy"], cwd=here, env=env.env, input="",
                       capture_output=True, text=True, timeout=180)

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5


def test_a_dump_that_fails_while_loading_leaves_no_half_database(env):
    """--single-transaction: a load error must not leave half the tables."""
    bad = env.repo / "fails_late.sql.gz"
    with gzip.open(bad, "wt") as fh:
        fh.write("--\n-- PostgreSQL database dump\n--\n\n"
                 "CREATE TABLE early (id int);\n"
                 "INSERT INTO early VALUES (1);\n"
                 "SELECT * FROM table_that_does_not_exist;\n"
                 "\n--\n-- PostgreSQL database dump complete\n--\n")

    r = env.run("restore", str(bad), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode != 0
    assert "RESTORE FAILED" in r.stderr
    assert _rows(env.pg) == 5, "the live database must still be the old one"
    exists = _psql(env.pg, "select count(*) from pg_tables where tablename = 'early'")
    assert exists.returncode == 0, exists.stderr
    assert exists.stdout.strip() == "0", "the part before the error must be rolled back"


def test_backup_dir_equal_to_old_folder_lists_each_backup_once(env):
    dump = _make_backup(env)
    legacy = env.repo / "backups"
    legacy.mkdir()
    shutil.move(dump, legacy / dump.name)

    r = env.run("list", stdin="", extra={"MC_BACKUP_DIR": str(legacy)})

    assert r.returncode == 0, r.stderr
    assert r.stdout.count(dump.name) == 1, r.stdout
# ── restore: new database beside the old one, swap, keep old until up ──────

def _mission_control_dbs(env) -> list[str]:
    r = _psql(env.pg, "select datname from pg_database "
                       "where datname like 'mission_control%' order by datname", db="postgres")
    assert r.returncode == 0, r.stderr
    return [ln for ln in r.stdout.splitlines() if ln]


def _command_after(text: str, marker: str) -> str:
    for line in text.splitlines():
        idx = line.find(marker)
        if idx >= 0:
            return line[idx + len(marker):].strip()
    raise AssertionError(f"no command after {marker!r} in:\n{text}")


def _run_printed(env, cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", cmd], cwd=env.repo, env=env.env,
                          capture_output=True, text=True, timeout=180)


def _last_line(text: str) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert lines, text
    return lines[-1]


def test_restore_loads_staging_swaps_then_drops_old_after_start(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    lines = env.log.read_text().splitlines()
    idx_create = next(i for i, ln in enumerate(lines) if "CREATE DATABASE" in ln)
    idx_load = next(i for i, ln in enumerate(lines)
                    if "--single-transaction" in ln and "ALTER DATABASE" not in ln)
    idx_start = next(i for i, ln in enumerate(lines) if " start " in ln and "mc-worker" in ln)
    swap_lines = [ln for ln in lines[:idx_start]
                  if "ALTER DATABASE" in ln and "RENAME TO" in ln]
    assert len(swap_lines) == 1, "both renames must be in one swap call"
    swap_line = swap_lines[0]
    idx_swap = lines.index(swap_line)
    idx_drop = next(i for i, ln in enumerate(lines) if "DROP DATABASE" in ln and "_old_" in ln)
    assert idx_create < idx_load < idx_swap < idx_start < idx_drop
    assert "--single-transaction" in swap_line, "the swap must be one transaction"
    assert "_old_" in swap_line and "_restore_" in swap_line
    assert _mission_control_dbs(env) == ["mission_control"]


def _dump_after_sql(env, sql: str) -> Path:
    r = _psql(env.pg, sql)
    assert r.returncode == 0, r.stderr
    dump = env.repo / f"devices-{uuid.uuid4().hex[:8]}.sql.gz"
    dump.write_bytes(_pg_dump_gz(env))
    return dump


def test_restore_ends_open_and_asked_visits(env):
    dump = _dump_after_sql(env, """
        CREATE TABLE device_visits (
            id uuid PRIMARY KEY,
            state text NOT NULL,
            ended_at timestamptz,
            ended_why text,
            CHECK (state IN ('asked', 'open', 'declined', 'ended', 'lapsed')),
            CHECK (ended_why IS NULL OR ended_why IN ('time', 'person', 'locked', 'removed',
                  'key_changed', 'chat_deleted', 'restored', 'unanswered', 'switched_off', 'lengthened')),
            CHECK ((state IN ('asked', 'open')) = (ended_at IS NULL)),
            CHECK (state <> 'ended' OR ended_why IS NOT NULL)
        );
        INSERT INTO device_visits VALUES
            ('00000000-0000-0000-0000-000000000001', 'open', NULL, NULL),
            ('00000000-0000-0000-0000-000000000002', 'asked', NULL, NULL),
            ('00000000-0000-0000-0000-000000000003', 'declined', now(), NULL),
            ('00000000-0000-0000-0000-000000000004', 'lapsed', now(), NULL),
            ('00000000-0000-0000-0000-000000000005', 'ended', now(), 'person');
    """)
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    restored = _psql(env.pg,
                     "select count(*) from device_visits "
                     "where state = 'ended' and ended_why = 'restored' and ended_at is not null")
    assert restored.stdout.strip() == "2", restored.stderr
    unchanged = _psql(env.pg,
                      "select count(*) from device_visits "
                      "where (state = 'declined' or state = 'lapsed') and ended_why is null")
    assert unchanged.stdout.strip() == "2", unchanged.stderr
    old_end = _psql(env.pg,
                    "select count(*) from device_visits "
                    "where id = '00000000-0000-0000-0000-000000000005' and ended_why = 'person'")
    assert old_end.stdout.strip() == "1", old_end.stderr


def test_restore_marks_running_command_unknown_and_keeps_holds(env):
    holds_until = "2030-01-01 00:00:00+00"
    dump = _dump_after_sql(env, f"""
        CREATE TABLE device_runs (
            id uuid PRIMARY KEY,
            state text NOT NULL,
            holds boolean NOT NULL,
            holds_until timestamptz NOT NULL,
            reason text,
            CHECK (state IN ('running', 'ok', 'failed', 'stopped', 'unknown')),
            CHECK (state <> 'running' OR holds),
            CHECK (state IN ('running', 'unknown') OR NOT holds)
        );
        INSERT INTO device_runs VALUES
            ('00000000-0000-0000-0000-000000000001', 'running', true, '{holds_until}', NULL),
            ('00000000-0000-0000-0000-000000000002', 'ok', false, '{holds_until}', NULL),
            ('00000000-0000-0000-0000-000000000003', 'failed', false, '{holds_until}', NULL),
            ('00000000-0000-0000-0000-000000000004', 'stopped', false, '{holds_until}', NULL),
            ('00000000-0000-0000-0000-000000000005', 'unknown', true, '{holds_until}', NULL);
    """)
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    row = _psql(env.pg,
                "select state, reason, holds, holds_until = timestamptz '2030-01-01 00:00:00+00' "
                "from device_runs where id = '00000000-0000-0000-0000-000000000001'")
    assert row.stdout.strip() == "unknown|restarted|t|t", row.stdout + row.stderr
    others = _psql(env.pg,
                   "select count(*) from device_runs "
                   "where id <> '00000000-0000-0000-0000-000000000001' "
                   "and ((state = 'ok' and not holds) or (state = 'failed' and not holds) "
                   "or (state = 'stopped' and not holds) or (state = 'unknown' and holds))")
    assert others.stdout.strip() == "4", others.stderr


def test_restore_of_dump_without_device_tables_goes_on(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    absent = _psql(env.pg,
                   "select to_regclass('device_visits') is null "
                   "and to_regclass('device_runs') is null")
    assert absent.stdout.strip() == "t", absent.stderr


def test_error_while_ending_visits_stops_restore_with_live_database_untouched(env):
    dump = _dump_after_sql(env, """
        CREATE TABLE device_visits (
            id uuid PRIMARY KEY,
            state text NOT NULL,
            ended_at timestamptz,
            ended_why text
        );
        INSERT INTO device_visits VALUES
            ('00000000-0000-0000-0000-000000000001', 'open', NULL, NULL);
        CREATE FUNCTION refuse_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'refuse_update';
        END;
        $$;
        CREATE TRIGGER refuse_update BEFORE UPDATE ON device_visits
            FOR EACH ROW EXECUTE FUNCTION refuse_update();
    """)
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode != 0
    assert "RESTORE FAILED" in r.stderr
    assert "swap did not happen" in r.stderr
    assert _rows(env.pg) == 6
    live = _psql(env.pg, "select state from device_visits "
                         "where id = '00000000-0000-0000-0000-000000000001'")
    assert live.stdout.strip() == "open", live.stdout + live.stderr


def test_broken_gzip_stream_during_load_keeps_old_data_and_names_leftover(env, tmp_path):
    """The measured bug: gunzip dies while loading; psql commits a partial
    copy at EOF. That copy must be a side database, never the live one."""
    _psql(env.pg, "insert into notes select g, 'n'||g from generate_series(6,1000) g")
    dump = _make_backup(env)  # 1000 rows
    _psql(env.pg, "insert into notes values (2000, 'live')")
    gzbin = tmp_path / "gzbin"
    gzbin.mkdir()
    gz = gzbin / "gzip"
    real_gzip = shlex.quote(shutil.which("gzip") or "/bin/gzip")
    gz.write_text(
        "#!/bin/bash\n"
        "count_file=\"${GZIP_COUNT_FILE:?}\"\n"
        "if [[ \"${1:-}\" == \"-dc\" ]]; then\n"
        "  n=0; [[ -f \"$count_file\" ]] && read -r n < \"$count_file\"\n"
        "  n=$((n+1)); echo \"$n\" > \"$count_file\"\n"
        "  if (( n >= 4 )); then\n"
        f"    {real_gzip} -dc \"$2\" | head -c \"${{GZIP_CUT_BYTES:-2000}}\"\n"
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        f"exec {real_gzip} \"$@\"\n"
    )
    gz.chmod(0o755)

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"PATH": f"{gzbin}:{env.env['PATH']}",
                       "GZIP_COUNT_FILE": str(tmp_path / "gzip.count"),
                       "GZIP_CUT_BYTES": "4000"})

    assert r.returncode != 0
    assert _rows(env.pg) == 1001, "live database is exactly as before"
    assert "RESTORE FAILED" in r.stderr
    assert "swap did not happen" in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED: loading the dump failed; the swap did not happen")
    dbs = _mission_control_dbs(env)
    leftovers = [d for d in dbs if d != "mission_control"]
    assert len(leftovers) == 1, dbs
    leftover = leftovers[0]
    assert "_restore_" in leftover
    assert leftover in r.stderr
    drop_cmd = _command_after(r.stderr, "remove it later with: ")
    assert f'DROP DATABASE IF EXISTS "{leftover}"' in drop_cmd
    # Every printed command must work exactly as printed.
    drop = _run_printed(env, drop_cmd)
    assert drop.returncode == 0, drop.stderr
    assert _mission_control_dbs(env) == ["mission_control"]


def test_start_failure_rolls_the_swap_back_and_keeps_the_leftover(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_FAIL_START": "1"})

    assert r.returncode != 0
    assert _rows(env.pg) == 9, "old database must be live again"
    assert "RESTORE FAILED" in r.stderr
    assert "swap was put back" in r.stderr
    assert "exactly as it was before" not in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    assert "no safety copy" in r.stderr
    dbs = _mission_control_dbs(env)
    assert "mission_control" in dbs
    assert not any("_old_" in d for d in dbs), dbs
    leftovers = [d for d in dbs if "_restore_" in d]
    assert len(leftovers) == 1, dbs
    assert "DROP DATABASE" not in env.log.read_text(), "old database must not be dropped"
    assert leftovers[0] in r.stderr and "DROP DATABASE" in r.stderr
    lines = env.log.read_text().splitlines()
    idx_start = next(i for i, ln in enumerate(lines) if " start " in ln and "mc-worker" in ln)
    idx_stop = next(i for i, ln in enumerate(lines) if i > idx_start and " stop " in ln)
    idx_back = next(i for i, ln in enumerate(lines)
                    if i > idx_stop and "ALTER DATABASE" in ln and "ALLOW_CONNECTIONS true" in ln)
    assert idx_start < idx_stop < idx_back, "services must be stopped before the swap back"
    start_cmd = _command_after(r.stderr, "start them again with: ")
    started = _run_printed(env, start_cmd)
    assert started.returncode == 0, started.stderr


def test_printed_swap_back_command_runs_and_restores_old(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_FAIL_START": "1", "FAKE_FAIL_ROLLBACK": "1"})

    assert r.returncode != 0
    assert "Put the old database back with: " in r.stderr
    cmd = _command_after(r.stderr, "Put the old database back with: ")
    run = _run_printed(env, cmd)
    assert run.returncode == 0, run.stderr
    assert "column" not in run.stderr.lower()
    assert _rows(env.pg) == 9, "running the printed command puts the old database back"


def test_database_gone_after_swap_reports_unknown_and_prints_working_inspect(env, tmp_path):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")
    marker = tmp_path / "dbdown"

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_FAIL_START": "1", "FAKE_DB_DOWN_AFTER_SWAP": "1",
                       "FAKE_DB_DOWN_MARKER": str(marker), "MC_RESTORE_DB_WAIT": "0"})

    assert r.returncode != 0
    assert "unknown whether the swap happened" in r.stderr
    assert "as it was before" not in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    dbs = _mission_control_dbs(env)
    old = next(d for d in dbs if "_old_" in d)
    assert old in r.stderr and "mission_control" in r.stderr
    cmd = _command_after(r.stderr, "See which is which with: ")
    run = _run_printed(env, cmd)
    assert run.returncode == 0, run.stderr
    assert "mission_control" in run.stdout and old in run.stdout


def test_unhealthy_backend_keeps_old_database_and_does_not_swap_back(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_BACKEND_HEALTH": "unhealthy"})

    assert r.returncode != 0
    assert "backend was not seen healthy" in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    assert _rows(env.pg) == 5
    dbs = _mission_control_dbs(env)
    old = [d for d in dbs if "_old_" in d]
    assert len(old) == 1, dbs
    assert int(_psql(env.pg, "select count(*) from notes", db=old[0]).stdout.strip()) == 9
    assert old[0] in r.stderr and "DROP DATABASE" in r.stderr
    log = env.log.read_text()
    assert 'RENAME TO "mission_control_restore_' not in log, "no swap back while the backend may be migrating"
    assert "DROP DATABASE" not in log, "old database must be kept"


def test_low_free_space_aborts_before_creating_a_copy(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_PG_FREE_KB": "1"})

    assert r.returncode != 0
    assert "not enough free space" in r.stderr.lower()
    assert _rows(env.pg) == 6
    assert "CREATE DATABASE" not in env.log.read_text()
    assert " stop " not in env.log.read_text(), "checked before any service is stopped"
    assert _mission_control_dbs(env) == ["mission_control"]


def test_free_space_needs_twice_the_larger_plus_one_gb(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")
    live = int(_psql(env.pg, "select pg_database_size('mission_control')", db="postgres").stdout.strip())
    dump_bytes = len(gzip.decompress(dump.read_bytes()))
    need = 2 * max(live, dump_bytes) + 1073741824
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_PG_FREE_KB": str((need * 3 // 4) // 1024)})

    assert r.returncode != 0
    assert "not enough free space" in r.stderr.lower()
    assert _rows(env.pg) == 6
    assert " stop " not in env.log.read_text() and "CREATE DATABASE" not in env.log.read_text()


def test_next_successful_restore_names_failed_copy_and_keeps_it(env):
    dump = _make_backup(env)
    bad = env.repo / "fails_noisily.sql.gz"
    with gzip.open(bad, "wt") as fh:
        fh.write("--\n-- PostgreSQL database dump\n--\n\n"
                 "CREATE TABLE early (id int);\n"
                 "SELECT * FROM table_that_does_not_exist;\n"
                 "\n--\n-- PostgreSQL database dump complete\n--\n")
    _psql(env.pg, "insert into notes values (42, 'later')")
    r = env.run("restore", str(bad), "--yes", "--no-safety-copy", stdin="")
    assert r.returncode != 0
    dbs = _mission_control_dbs(env)
    leftovers = [d for d in dbs if "_restore_" in d]
    assert len(leftovers) == 1, dbs
    leftover = leftovers[0]

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    assert leftover in r.stdout and "NOT removed" in r.stdout
    assert f'DROP DATABASE IF EXISTS "{leftover}"' in r.stdout
    assert leftover in _mission_control_dbs(env), "an earlier failed copy is only named, not deleted"


def test_foreign_and_exact_leftovers_stay_and_only_exact_are_named(env):
    dump = _make_backup(env)
    exact_old = "mission_control_old_20200101_000000_12345"
    exact_restore = "mission_control_restore_20200101_000000_12345"
    _psql(env.pg, "CREATE DATABASE mission_control_old_mine", db="postgres")
    _psql(env.pg, f"CREATE DATABASE {exact_old}", db="postgres")
    _psql(env.pg, f"CREATE DATABASE {exact_restore}", db="postgres")
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    dbs = _mission_control_dbs(env)
    assert "mission_control_old_mine" in dbs, "foreign names are never deleted"
    assert exact_old in dbs and exact_restore in dbs, "earlier leftovers are kept"
    assert exact_old in r.stdout and exact_restore in r.stdout
    assert "may hold the only copy" in r.stdout
    assert "NOT removed" in r.stdout
    assert "mission_control_old_mine" not in r.stdout
    assert f'DROP DATABASE IF EXISTS "{exact_old}"' in r.stdout


def test_restore_without_old_database_creates_it(env):
    dump = _make_backup(env)
    assert _psql(env.pg, "DROP DATABASE mission_control WITH (FORCE)", db="postgres").returncode == 0

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="")

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5
    assert _mission_control_dbs(env) == ["mission_control"]


@pytest.mark.parametrize("sig, code, why", [
    (signal.SIGHUP, 129, "the terminal was closed while loading the dump"),
    (signal.SIGINT, 130, "interrupted while loading the dump"),
    (signal.SIGTERM, 143, "ended while loading the dump"),
], ids=["hup", "int", "term"])
def test_a_signal_during_load_reports_and_keeps_old_data(sig, code, why, env, tmp_path):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")
    gzbin = tmp_path / "gzbin"
    gzbin.mkdir()
    real_gzip = shlex.quote(shutil.which("gzip") or "/bin/gzip")
    marker = tmp_path / "loading"
    gz = gzbin / "gzip"
    gz.write_text(
        "#!/bin/bash\n"
        "count_file=\"${GZIP_COUNT_FILE:?}\"\n"
        "if [[ \"${1:-}\" == \"-dc\" ]]; then\n"
        "  n=0; [[ -f \"$count_file\" ]] && read -r n < \"$count_file\"\n"
        "  n=$((n+1)); echo \"$n\" > \"$count_file\"\n"
        "  if (( n >= 4 )); then\n"
        f"    {real_gzip} -dc \"$2\" | head -c 200\n"
        f"    : > \"${{GZIP_MARKER:?}}\"\n"
        "    sleep 30\n"
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        f"exec {real_gzip} \"$@\"\n"
    )
    gz.chmod(0o755)
    run_env = {**env.env, "PATH": f"{gzbin}:{env.env['PATH']}",
               "GZIP_COUNT_FILE": str(tmp_path / "gzip.count"),
               "GZIP_MARKER": str(marker)}
    proc = subprocess.Popen(
        ["bash", str(env.repo / "backup.sh"), "restore", str(dump), "--yes", "--no-safety-copy"],
        cwd=env.repo, env=run_env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        deadline = time.time() + 15
        while not marker.exists() and time.time() < deadline and proc.poll() is None:
            time.sleep(0.05)
        assert marker.exists(), "load did not start"
        os.killpg(proc.pid, sig)
        for _ in range(8):  # an impatient second, third, … time must not cut the way back
            time.sleep(0.15)
            if proc.poll() is None:
                os.kill(proc.pid, sig)
        out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert proc.returncode == code, f"exit={proc.returncode}"
    assert _rows(env.pg) == 6
    assert "RESTORE FAILED" in err
    assert "swap did not happen" in err
    assert _last_line(err).startswith(f"RESTORE FAILED: {why}; the swap did not happen")
    assert any("_restore_" in d for d in _mission_control_dbs(env))


def test_tar_extract_error_rolls_back_and_prints_mc_safety_command(env, tmp_path):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes select g, 'live' from generate_series(6,9) g")
    tarbin = tmp_path / "tarbin"
    tarbin.mkdir()
    real_tar = shlex.quote(shutil.which("tar") or "/usr/bin/tar")
    tar = tarbin / "tar"
    tar.write_text(
        "#!/bin/bash\n"
        "case \"$*\" in\n"
        "  *-xpzf*) echo 'tar failed' >&2; exit 1 ;;\n"
        "esac\n"
        f"exec {real_tar} \"$@\"\n"
    )
    tar.chmod(0o755)
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", stdin="",
                extra={"PATH": f"{tarbin}:{env.env['PATH']}"})

    assert r.returncode != 0
    assert _rows(env.pg) == 9, "old database is live again"
    assert "~/.mc was already overwritten" in r.stderr
    assert "restore it from the safety copy with: " in r.stderr
    assert "no safety copy" not in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    cmd = _command_after(r.stderr, "restore it from the safety copy with: ")
    run = _run_printed(env, cmd)
    assert run.returncode == 0, run.stderr


def test_env_write_failure_rolls_back_without_losing_old_database(env):
    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    r = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"})
    assert r.returncode == 0, r.stdout + r.stderr
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    envfile.unlink()
    envfile.mkdir()
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"MC_BACKUP_PASSPHRASE": "pw"})

    assert r.returncode != 0
    assert _rows(env.pg) == 6
    assert "RESTORE FAILED" in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    assert not any("_old_" in d for d in _mission_control_dbs(env))


def test_env_failure_after_rewrite_puts_the_kept_env_back(env):
    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    r = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"})
    assert r.returncode == 0, r.stdout + r.stderr
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    changed = "SECRETS_ENCRYPTION_KEY=k3y-original-value\nDB_PASSWORD=db-other\nJWT_SECRET_KEY=jwt\n"
    envfile.write_text(changed)
    inode = envfile.stat().st_ino
    _psql(env.pg, "ALTER ROLE mc PASSWORD 'db-other'")
    _psql(env.pg, "insert into notes values (42, 'later')")

    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"MC_BACKUP_PASSPHRASE": "pw", "FAKE_FAIL_ALTER_ROLE": "1"})

    assert r.returncode != 0
    assert _rows(env.pg) == 6
    assert envfile.read_text() == changed, "the kept .env is put back before the swap back"
    assert envfile.stat().st_ino == inode
    assert "RESTORE FAILED" in r.stderr
    assert _last_line(r.stderr).startswith("RESTORE FAILED:")
    assert not any("_old_" in d for d in _mission_control_dbs(env))


def _start_restore(env, dump: Path, **extra) -> subprocess.Popen:
    return subprocess.Popen(
        ["bash", str(env.repo / "backup.sh"), "restore", str(dump), "--yes", "--no-safety-copy"],
        cwd=env.repo, env={**env.env, **extra}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)


def _until(what, seconds: float = 30) -> None:
    deadline = time.time() + seconds
    while not what():
        assert time.time() < deadline, "did not happen in time"
        time.sleep(0.05)


def test_ctrl_c_on_a_swap_that_waits_in_the_server(env):
    """The server goes on with a command whose client is gone: it must have
    ended before anybody is told whose data is live."""
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")
    hold = subprocess.Popen(
        [shutil.which("docker") or "docker", "exec", env.pg, "psql", "-U", "mc", "-d", "postgres", "-c",
         "BEGIN; COMMENT ON DATABASE mission_control IS 'x'; ALTER DATABASE mission_control CONNECTION LIMIT 99; "
         "SELECT pg_sleep(6); ROLLBACK"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    waiting = ("select count(*) from pg_stat_activity where wait_event_type = 'Lock' "
               "and query ilike '%alter database%'")
    proc = _start_restore(env, dump)
    try:
        _until(lambda: _psql(env.pg, waiting, db="postgres").stdout.strip() not in ("", "0"))
        os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=90)
        hold.wait(timeout=30)
    finally:
        for p in (proc, hold):
            if p.poll() is None:
                p.kill()
    time.sleep(1.5)
    assert _rows(env.pg) == 6, err
    last = _last_line(err)
    assert "the swap was put back" in last or "the swap did not happen" in last, err
    assert not any("_old_" in d for d in _mission_control_dbs(env))


def test_ctrl_c_while_waiting_for_the_backend_undoes_nothing(env):
    dump = _make_backup(env)
    _psql(env.pg, "insert into notes values (42, 'later')")
    proc = _start_restore(env, dump, FAKE_BACKEND_HEALTH="starting")
    try:
        _until(lambda: " start " in env.log.read_text())
        time.sleep(1)
        env.log.write_text("")
        os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130
    assert _rows(env.pg) == 5, "the restored data stays live"
    assert " stop " not in env.log.read_text()
    assert "the backend was not seen healthy" in _last_line(err)
    assert any("_old_" in d for d in _mission_control_dbs(env))
    back = _run_printed(env, _command_after(err, "Put the old database back with: "))
    assert back.returncode == 0, back.stderr
    assert _rows(env.pg) == 6


def test_the_old_password_comes_back_with_the_old_database(env, tmp_path):
    def stored() -> str:
        return _psql(env.pg, "select rolpassword from pg_authid where rolname = 'mc'", db="postgres").stdout.strip()

    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    assert env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"}).returncode == 0
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    changed = ENV_BODY.replace("db-original", "db-other")
    envfile.write_text(changed)
    _psql(env.pg, "insert into notes values (42, 'later')")
    # md5 without a random salt: the same password is stored the same way.
    _psql(env.pg, "ALTER ROLE mc SET password_encryption = 'md5'", db="postgres")
    try:
        _psql(env.pg, "ALTER ROLE mc PASSWORD 'db-other'", db="postgres")
        before = stored()
        assert before.startswith("md5")
        proc = _start_restore(env, dump, MC_BACKUP_PASSPHRASE="pw",
                              FAKE_INT_AFTER_ALTER_ROLE=str(tmp_path / "once"))
        out, err = proc.communicate(timeout=90)
        assert proc.returncode == 130, out + err
        assert (tmp_path / "once").exists()
        assert stored() == before
    finally:
        _psql(env.pg, "ALTER ROLE mc RESET password_encryption", db="postgres")
    assert envfile.read_text() == changed
    assert _rows(env.pg) == 6


def test_too_little_room_for_the_log_of_the_database_stops_it_too(env):
    dump = _make_backup(env)
    env.log.write_text("")
    r = env.run("restore", str(dump), "--yes", "--no-safety-copy", stdin="",
                extra={"FAKE_PG_FREE_KB": "99999999", "FAKE_PG_WAL_FREE_KB": "1000"})
    assert r.returncode != 0 and "not enough free space" in r.stderr
    assert " stop " not in env.log.read_text()


# ── .env: only encrypted, only with the user's passphrase ───────────────────

ENV_BODY = "SECRETS_ENCRYPTION_KEY=k3y-original-value\nDB_PASSWORD=db-original\nJWT_SECRET_KEY=jwt\n"


def _env_archive_for(dump: Path) -> Path:
    return Path(str(dump).replace("mc_backup_", "mc_env_").replace(".sql.gz", ".env.enc"))


def _decrypt(path: Path, passphrase: str) -> subprocess.CompletedProcess:
    """Decrypts with plain openssl — proves the archive needs no MC tooling."""
    r = subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256",
         "-pass", "env:PW", "-in", str(path)],
        env={**os.environ, "PW": passphrase}, capture_output=True,
    )
    r.stdout = r.stdout.decode("utf-8", "replace")
    return r


def test_env_is_backed_up_encrypted_with_the_passphrase(env):
    (env.repo / ".env").write_text(ENV_BODY)
    r = env.run(extra={"MC_BACKUP_PASSPHRASE": "correct horse"})
    assert r.returncode == 0, r.stdout + r.stderr
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    enc = _env_archive_for(dump)

    assert enc.exists(), r.stdout
    assert stat.S_IMODE(enc.stat().st_mode) == 0o600
    assert b"k3y-original-value" not in enc.read_bytes()
    plain = _decrypt(enc, "correct horse")
    assert plain.returncode == 0
    assert "SECRETS_ENCRYPTION_KEY=k3y-original-value" in plain.stdout
    assert _decrypt(enc, "wrong").stdout.find("k3y-original-value") == -1


def test_passphrase_can_come_from_a_file(env, tmp_path):
    (env.repo / ".env").write_text(ENV_BODY)
    pwfile = tmp_path / "pw"
    pwfile.write_text("from file\n")
    r = env.run(extra={"MC_BACKUP_PASSPHRASE_FILE": str(pwfile)})
    assert r.returncode == 0, r.stdout + r.stderr
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    assert "k3y-original-value" in _decrypt(_env_archive_for(dump), "from file").stdout


def test_without_passphrase_env_is_skipped_with_a_clear_notice(env):
    (env.repo / ".env").write_text(ENV_BODY)
    r = env.run(stdin="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not list(env.backups.glob("mc_env_*"))
    assert ".env was not backed up" in (r.stdout + r.stderr).lower()
    assert "MC_BACKUP_PASSPHRASE" in r.stdout + r.stderr


def test_restore_puts_env_back_in_place_and_keeps_the_current_one(env):
    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    r = env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"})
    assert r.returncode == 0, r.stdout + r.stderr
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    changed = "SECRETS_ENCRYPTION_KEY=other-machine\nDB_PASSWORD=db-other\n"
    envfile.write_text(changed)
    inode = envfile.stat().st_ino
    time.sleep(1.1)

    r = env.run("restore", str(dump), "--yes", stdin="", extra={"MC_BACKUP_PASSPHRASE": "pw"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert envfile.read_text() == ENV_BODY
    assert envfile.stat().st_ino == inode, "rewritten in place: bind mounts keep seeing it"
    kept = list(env.repo.glob(".env.backup-pre-restore-*"))
    assert len(kept) == 1 and kept[0].read_text() == changed
    assert stat.S_IMODE(kept[0].stat().st_mode) == 0o600
    assert "docker compose up -d" in r.stdout


def test_restore_aligns_the_db_role_password_with_the_restored_env(env):
    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    assert env.run(extra={"MC_BACKUP_PASSPHRASE": "pw"}).returncode == 0
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    envfile.write_text("SECRETS_ENCRYPTION_KEY=x\nDB_PASSWORD=db-other\n")
    _psql(env.pg, "ALTER ROLE mc PASSWORD 'db-other'")
    before = _psql(env.pg, "select rolpassword from pg_authid where rolname='mc'").stdout

    r = env.run("restore", str(dump), "--yes", stdin="", extra={"MC_BACKUP_PASSPHRASE": "pw"})

    assert r.returncode == 0, r.stdout + r.stderr
    after = _psql(env.pg, "select rolpassword from pg_authid where rolname='mc'").stdout
    assert after.strip() and after != before


def test_wrong_passphrase_aborts_before_anything_changes(env):
    (env.repo / ".env").write_text(ENV_BODY)
    assert env.run(extra={"MC_BACKUP_PASSPHRASE": "right"}).returncode == 0
    dump = sorted(env.backups.glob("mc_backup_2*.sql.gz"))[-1]
    _psql(env.pg, "insert into notes values (42, 'later')")
    env.log.write_text("")

    r = env.run("restore", str(dump), "--yes", stdin="", extra={"MC_BACKUP_PASSPHRASE": "wrong"})

    assert r.returncode != 0
    assert "passphrase" in (r.stdout + r.stderr).lower()
    assert _rows(env.pg) == 6
    assert "DROP" not in env.log.read_text()
    assert (env.repo / ".env").read_text() == ENV_BODY


# ── compose project name: find the real containers, not just the folder ────
#
# A scheduled backup started from a differently-named checkout (a worktree
# like "deploy-main") must still find the containers "docker compose" itself
# started under the install's real project name. These exercise only
# compose_project_name() via `./backup.sh project` — no throwaway Postgres
# writes needed, but the module fixtures still require a docker daemon
# (see pytestmark above), so they live in this file rather than a separate
# fake-docker-only module.

def test_project_defaults_to_install_folder_name(env):
    r = env.run("project", stdin="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "repo"


def test_compose_project_name_env_var_wins(env):
    r = env.run("project", stdin="", extra={"COMPOSE_PROJECT_NAME": "mission-control"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "mission-control"


def test_compose_project_name_from_env_file(env):
    (env.repo / ".env").write_text("COMPOSE_PROJECT_NAME=mission-control\n")
    r = env.run("project", stdin="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "mission-control"


def test_running_container_label_overrides_folder_guess(env):
    """The actual bug: folder is named differently (a worktree, "deploy-main"),
    but a "db" container is already running for this install under its real
    project name — found via the compose working_dir label, not the folder."""
    r = env.run(
        "project", stdin="",
        extra={"FAKE_CONTAINERS": f"mission-control\t{env.repo}\tdb"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "mission-control"


def test_running_container_for_a_different_working_dir_is_ignored(env):
    r = env.run(
        "project", stdin="",
        extra={"FAKE_CONTAINERS": "other-install\t/some/other/path\tdb"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "repo"


def test_running_container_for_a_different_service_is_ignored(env):
    r = env.run(
        "project", stdin="",
        extra={"FAKE_CONTAINERS": f"other-install\t{env.repo}\tbackend"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "repo"


def test_backup_passes_the_detected_project_name_to_every_compose_call(env):
    """The actual fix: `docker compose exec ...` must carry `-p <project>` so
    it finds the install's containers regardless of the current folder name —
    this is what -p lets backup.sh survive a run from the wrong directory."""
    _make_backup(env)
    log = env.log.read_text()
    assert log, "no compose calls were logged"
    for line in log.splitlines():
        assert line.startswith("compose -p repo "), line


# ── pre-update backups (ADR-094 decision 4, update plan PR 2b) ─────────────
#
# The update engine (scripts/mc_update.py) runs `./backup.sh preupdate` right
# before it switches versions, and `./backup.sh restore <that file> --yes
# --no-safety-copy --keep-env` when the way back must bring the database back.


def _preupdate(e, **extra):
    r = e.run("preupdate", stdin="", extra=extra or None)
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def _preupdate_file(r) -> Path:
    last = [ln for ln in r.stdout.splitlines() if ln.startswith("Pre-update backup: ")]
    assert last, r.stdout
    return Path(last[-1].split(": ", 1)[1])


def _fake_set(folder: Path, stamp: str) -> Path:
    db = folder / f"mc_backup_preupdate_{stamp}.sql.gz"
    db.write_bytes(b"x")
    (folder / f"mc_pins_preupdate_{stamp}.txt").write_text("GIT_TAG=v0.0.1\n")
    (folder / f"mc_env_preupdate_{stamp}.env.enc").write_bytes(b"x")
    return db


def test_preupdate_backup_has_its_own_prefix_pins_and_no_data_archive(env):
    _psql(env.pg, "create table if not exists alembic_version(version_num text); "
                  "delete from alembic_version; insert into alembic_version values ('0218_config_checks')")
    (env.repo / ".env").write_text("MC_IMAGE_TAG=0.9.2\nMC_AGENT_IMAGE_TAG=0.9.2\nMC_CHANNEL=stable\n")
    r = _preupdate(env)
    db = _preupdate_file(r)
    assert db.name.startswith("mc_backup_preupdate_") and db.exists()
    with gzip.open(db, "rt") as fh:
        assert "-- PostgreSQL database dump complete" in fh.read()
    # The ~/.mc archive is not part of it — an update does not change ~/.mc.
    assert not list(env.backups.glob("mc_data_*")), "no ~/.mc archive in a pre-update backup"
    pins = env.backups / db.name.replace("mc_backup_", "mc_pins_").replace(".sql.gz", ".txt")
    body = pins.read_text()
    assert "SCHEMA=0218_config_checks" in body
    assert "MC_IMAGE_TAG=0.9.2" in body and "MC_AGENT_IMAGE_TAG=0.9.2" in body
    assert stat.S_IMODE(pins.stat().st_mode) == 0o600
    # Not a daily backup: the daily auto-pick of `restore` never takes it.
    assert not list(env.backups.glob("mc_backup_2*.sql.gz"))


def test_preupdate_keeps_the_newest_three_and_nothing_older_than_14_days(env):
    env.backups.mkdir(mode=0o700)
    sets = [_fake_set(env.backups, f"2026-01-0{d}_00-00-00") for d in (1, 2, 3, 4)]
    # The newest of the old ones is fresh by name but 15 days old on disk.
    old = time.time() - 15 * 24 * 3600
    os.utime(sets[3], (old, old))
    r = _preupdate(env)
    new = _preupdate_file(r)
    left = sorted(p.name for p in env.backups.glob("mc_backup_preupdate_*.sql.gz"))
    # new (kept always) + 2026-01-03 + 2026-01-02 would be the newest three,
    # but 01-04 is older than 14 days and goes first → new, 01-03, 01-02.
    assert left == sorted([new.name, sets[2].name, sets[1].name]), left
    # A set goes as a whole: pins and the encrypted .env with it.
    assert not (env.backups / "mc_pins_preupdate_2026-01-04_00-00-00.txt").exists()
    assert not (env.backups / "mc_env_preupdate_2026-01-01_00-00-00.env.enc").exists()
    assert (env.backups / "mc_pins_preupdate_2026-01-03_00-00-00.txt").exists()


def test_daily_rotation_never_removes_preupdate_backups_and_vice_versa(env):
    env.backups.mkdir(mode=0o700)
    keep = _fake_set(env.backups, "2026-01-01_00-00-00")
    for _ in range(2):
        r = env.run(extra={"MC_BACKUP_KEEP": "1"})
        assert r.returncode == 0, r.stdout + r.stderr
        time.sleep(1.1)
    assert keep.exists(), "the daily rotation must not touch pre-update backups"
    daily = list(env.backups.glob("mc_backup_2*.sql.gz"))
    assert len(daily) == 1
    for _ in range(4):
        _preupdate(env)
        time.sleep(1.1)
    assert daily[0].exists(), "the pre-update rotation must not touch daily backups"
    assert len(list(env.backups.glob("mc_backup_preupdate_*.sql.gz"))) == 3


def test_list_shows_preupdate_backups(env):
    db = _preupdate_file(_preupdate(env))
    r = env.run("list")
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(db) in r.stdout


def test_restore_of_a_preupdate_backup_with_keep_env_leaves_env_alone(env):
    envfile = env.repo / ".env"
    envfile.write_text(ENV_BODY)
    db = _preupdate_file(_preupdate(env, MC_BACKUP_PASSPHRASE="pw"))
    assert (env.backups / db.name.replace("mc_backup_", "mc_env_").replace(".sql.gz", ".env.enc")).exists()
    _psql(env.pg, "insert into notes select g, 'after' from generate_series(6,9) g")
    changed = "SECRETS_ENCRYPTION_KEY=pinned-by-the-update\nMC_IMAGE_TAG=0.9.3\n"
    envfile.write_text(changed)
    inode = envfile.stat().st_ino
    env.log.write_text("")

    r = env.run("restore", str(db), "--yes", "--no-safety-copy", "--keep-env", stdin="",
                extra={"MC_BACKUP_PASSPHRASE": "pw"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert _rows(env.pg) == 5, "database is back on the pre-update state"
    assert envfile.read_text() == changed and envfile.stat().st_ino == inode
    assert not list(env.repo.glob(".env.backup-pre-restore-*"))
    assert "~/.mc is NOT restored" in r.stdout
    assert not list(env.backups.glob("mc_backup_pre-restore_*")), "--no-safety-copy"
    lines = env.log.read_text().splitlines()
    idx_drop = next(i for i, ln in enumerate(lines) if "DROP DATABASE" in ln)
    assert any(" stop " in ln and "mc-worker" in ln for ln in lines[:idx_drop])
