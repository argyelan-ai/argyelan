#!/bin/bash
set -euo pipefail

# ============================================================
# Mission Control — backup and restore
#
# Backs up the PostgreSQL database and the ~/.mc data directory.
#
# Usage:
#   ./backup.sh                          create a backup
#   ./backup.sh preupdate                the backup the update engine takes right
#                                        before it switches versions (ADR-094):
#                                        database + pins + encrypted .env, no ~/.mc
#                                        archive; own prefix and rotation
#   ./backup.sh list [--full]            list backups (newest first) with a check;
#                                        --full also reads every data archive (slow)
#   ./backup.sh dir                      print the backup folder
#   ./backup.sh project                  print the docker compose project name
#                                        this run would use (debugging "service
#                                        db is not running")
#   ./backup.sh restore [file] [--yes]   restore the newest valid backup, or <file>
#                       [--no-safety-copy] [--keep-env]
#                                        --keep-env: never touch .env (the update
#                                        engine puts its own copy back)
#
# Settings (environment variable, or a line in .env next to this script):
#   MC_BACKUP_DIR    where backups go. Default: $HOME/mc-backups — outside the
#                    repo (a fresh clone must not delete them) and outside ~/.mc
#                    (the data archive must not contain older backups).
#   MC_BACKUP_KEEP   how many daily backups to keep. Default: 7.
#   MC_BACKUP_MIN_FREE_MB
#                    free space that must stay on the backup disk after a
#                    backup (Postgres and Docker need room too). Default: 5120.
#                    If you raised this to compensate for a missing mc_data
#                    archive, lower it again: the check now remembers the last
#                    complete database + data size from ~/.mc/backup-status and
#                    would otherwise keep refusing for ever.
#   MC_INSTALL_DIR   the install folder (compose file, .env). Default: the
#                    working directory when it holds an install, else the
#                    folder of this script.
#   COMPOSE_PROJECT_NAME
#                    the docker compose project to talk to. Default: the name
#                    a running "db" container for this install already has
#                    (see compose_project_name() below), else docker compose's
#                    own default — the install folder's name. Without this, a
#                    backup run from a differently-named checkout of the repo
#                    (a worktree, a renamed clone) cannot find its containers
#                    ("service db is not running") because `docker compose`
#                    guesses the project name from the current directory.
#   MC_BACKUP_PASSPHRASE / MC_BACKUP_PASSPHRASE_FILE
#                    passphrase (or a file holding it) that encrypts .env into
#                    the backup (openssl, AES-256, PBKDF2). Without one, a
#                    backup run in a terminal asks; an unattended run skips
#                    .env and says so. Keep the passphrase outside this machine
#                    (password manager): without it the .env copy is useless.
#
# Pre-update backups (mc_backup_preupdate_<time>.sql.gz + mc_pins_preupdate_…
# + mc_env_preupdate_… when a passphrase is set) are kept apart from the daily
# ones: the daily rotation never removes them, and they have their own — the
# newest 3, none older than 14 days (an update can be undone for 14 days).
# The ~/.mc archive is left out on purpose: an update does not change ~/.mc.
#
# Backups written before MC_BACKUP_DIR existed live in ./backups. They are still
# listed and restorable, and count towards MC_BACKUP_KEEP: once enough newer
# backups exist, the oldest ones there are rotated away like any other (so an
# upgrade never doubles the disk use). Other files in ./backups stay.
#
# Restore order — nothing is changed before the archive has been checked:
#   1. check the archive pair (gzip integrity, pg_dump header and footer, tar)
#   2. preflight (no service stopped): ask the database for its state, name
#      leftovers of earlier runs (never delete them), require 2 x the larger
#      of live database and unpacked dump + 1 GB free where data and pg_wal are
#   3. save the current state as a "pre-restore" backup
#   4. stop backend and mc-worker
#   5. create a new database beside the live one, load the dump there, swap the
#      names in one transaction; ask the database which state it is in after a
#      failure (waiting bounded for it and for a swap still running)
#   6. a failed swap is put back after the kept .env and old password are put
#      back; ~/.mc cannot be put back automatically and its safety command is
#      printed; leftovers of this or earlier runs are only named
#   7. start the services, wait for backend health, and only then drop this
#      run's old database (or keep it named when no service was started)
# ============================================================

umask 077

START_DIR="$PWD"
# The install folder. Older schedules run a backup.sh from another copy with
# the install as working directory (the old script worked relative to it), so
# a working directory that holds an install wins over the script's own folder.
if [[ -n "${MC_INSTALL_DIR:-}" ]]; then
    REPO_DIR="$(cd "$MC_INSTALL_DIR" && pwd)"
elif [[ -f "$PWD/docker-compose.yml" && -f "$PWD/backup.sh" ]]; then
    REPO_DIR="$PWD"
else
    REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
LEGACY_DIR="$REPO_DIR/backups"
DB_NAME="mission_control"
DB_USER="mc"
PRE_RESTORE_KEEP=3
PREUPDATE_KEEP=3
PREUPDATE_MAX_DAYS=14
STOP_SERVICES=(backend mc-worker)
RESTORE_ACTIVE=0
RESTORE_STEP=""
RESTORE_HANDLED=0
RESTORE_STOPPED=""
RESTORE_STAGE_DB=""
RESTORE_OLD_DB=""
RESTORE_OLD_EXISTS=0
RESTORE_SAFETY_FILE=""
RESTORE_DB_STATE="unknown"
RESTORE_SNAPSHOT=""
RESTORE_ENV_CHANGED=0
RESTORE_ENV_KEPT=""
RESTORE_ENV_PRE_EXISTED=0
RESTORE_ENV_PRE_REGULAR=0
RESTORE_PASSWORD_CHANGED=0
RESTORE_OLD_PASSWORD=""
RESTORE_MC_TOUCHED=0
DB_OLD_EXISTS=0
DB_LIVE_BYTES=0
DB_DATA_DIR=""
DB_WAL_DIR=""
ENV_FILE="$REPO_DIR/.env"
ENV_MARKER="MC-ENV-BACKUP v1"
ENC_ARGS=(-aes-256-cbc -pbkdf2 -iter 600000 -md sha256)
PASSPHRASE=""

# Read a setting: environment first, then a NAME=value line in .env.
cfg() {
    local name="$1" default="$2" value=""
    if [[ -n "${!name:-}" ]]; then
        value="${!name}"
    elif [[ -f "$REPO_DIR/.env" ]]; then
        value="$(grep -E "^${name}=" "$REPO_DIR/.env" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
        value="${value%\"}"; value="${value#\"}"
        value="${value%\'}"; value="${value#\'}"
    fi
    [[ -z "$value" ]] && value="$default"
    [[ "$value" == "~/"* ]] && value="$HOME/${value#\~/}"
    printf '%s' "$value"
}

BACKUP_DIR="$(cfg MC_BACKUP_DIR "$HOME/mc-backups")"
KEEP_LAST="$(cfg MC_BACKUP_KEEP 7)"
MIN_FREE_MB="$(cfg MC_BACKUP_MIN_FREE_MB 5120)"
MC_DATA_DIR="$HOME/.mc"

if ! [[ "$KEEP_LAST" =~ ^[1-9][0-9]*$ ]]; then
    echo "MC_BACKUP_KEEP must be a whole number of at least 1 (got '$KEEP_LAST')." >&2
    exit 2
fi
if ! [[ "$MIN_FREE_MB" =~ ^[0-9]+$ ]]; then
    echo "MC_BACKUP_MIN_FREE_MB must be a whole number of megabytes (got '$MIN_FREE_MB')." >&2
    exit 2
fi

cd "$REPO_DIR"   # docker compose needs the repo's compose file

# The compose project name docker commands below are pinned to.
# COMPOSE_PROJECT_NAME (env or .env, same precedence as any other setting
# here) wins — same as plain `docker compose` would read it. Otherwise ask
# Docker directly: a running "db" container whose compose working_dir label
# matches this install tells us the project name compose actually used to
# start it, which is what lets a backup started from a differently-named
# checkout (a worktree, a renamed clone) still find its containers. Last
# resort: docker compose's own default when nothing is running yet — the
# install folder's name, lowercased and stripped of characters compose does
# not allow in a project name.
compose_project_name() {
    local name
    name="$(cfg COMPOSE_PROJECT_NAME "")"
    if [[ -n "$name" ]]; then
        printf '%s' "$name"
        return 0
    fi
    name="$(docker ps -a \
        --filter 'label=com.docker.compose.service=db' \
        --filter "label=com.docker.compose.project.working_dir=$REPO_DIR" \
        --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null | head -n 1)" || true
    if [[ -n "$name" ]]; then
        printf '%s' "$name"
        return 0
    fi
    name="$(basename "$REPO_DIR" | tr '[:upper:]' '[:lower:]' | tr -dc 'a-z0-9_-')"
    [[ -z "$name" ]] && name="mission-control"
    printf '%s' "$name"
}

PROJECT_NAME="$(compose_project_name)"

# Every docker compose call goes through here, pinned to $PROJECT_NAME
# instead of letting compose guess again from the current directory.
dc() { docker compose -p "$PROJECT_NAME" "$@"; }

RESTORE_CAUSE=""  # what went wrong, for the last line of a failed restore
die() { RESTORE_CAUSE="$*"; echo "ERROR: $*" >&2; exit 1; }

# Half-written files are removed on any exit, so a failed run never leaves
# something that looks like a finished backup.
PARTIALS=()
cleanup_partials() { local f; for f in "${PARTIALS[@]:-}"; do [[ -n "$f" ]] && rm -f -- "$f"; done; return 0; }

# One small status file under ~/.mc, readable by the app. It holds only raw
# sizes in KB, timestamps, outcome and a short reason code — no paths, error
# text or names. A damaged or missing file is ignored.
BACKUP_STATUS="$MC_DATA_DIR/backup-status"
ST_DB_KB=0
ST_DATA_KB=0
ST_LAST_SUCCESS=""
ST_LAST_ATTEMPT=""
ST_OUTCOME=""
ST_REASON=""
DATA_RUN_ACTIVE=0
STATUS_NAMED=0
STATUS_NODATA=0

now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

write_status() {
    local db_kb="$1" data_kb="$2" last_success="$3" last_attempt="$4" outcome="$5" reason="$6"
    [[ -d "$MC_DATA_DIR" ]] || return 0
    local tmp="${BACKUP_STATUS}.tmp.$$"
    if (umask 077; printf 'db_kb=%s\ndata_kb=%s\nlast_success=%s\nlast_attempt=%s\noutcome=%s\nreason=%s\n' \
            "$db_kb" "$data_kb" "$last_success" "$last_attempt" "$outcome" "$reason" > "$tmp") 2>/dev/null; then
        chmod 600 "$tmp" 2>/dev/null || true
        mv -f -- "$tmp" "$BACKUP_STATUS" 2>/dev/null || rm -f -- "$tmp"
    else
        rm -f -- "$tmp"
    fi
    return 0
}

status_read() {
    ST_DB_KB=0; ST_DATA_KB=0; ST_LAST_SUCCESS=""; ST_LAST_ATTEMPT=""
    ST_OUTCOME=""; ST_REASON=""
    [[ -f "$BACKUP_STATUS" ]] || return 1
    local key val db="" data="" success="" attempt="" outcome="" reason=""
    local seen_db=0 seen_data=0 seen_success=0 seen_attempt=0 seen_outcome=0 seen_reason=0
    while IFS='=' read -r key val || [[ -n "${key:-}" ]]; do
        case "$key" in
            db_kb) [[ "$seen_db" == 0 ]] || return 1; db="$val"; seen_db=1 ;;
            data_kb) [[ "$seen_data" == 0 ]] || return 1; data="$val"; seen_data=1 ;;
            last_success) [[ "$seen_success" == 0 ]] || return 1; success="$val"; seen_success=1 ;;
            last_attempt) [[ "$seen_attempt" == 0 ]] || return 1; attempt="$val"; seen_attempt=1 ;;
            outcome) [[ "$seen_outcome" == 0 ]] || return 1; outcome="$val"; seen_outcome=1 ;;
            reason) [[ "$seen_reason" == 0 ]] || return 1; reason="$val"; seen_reason=1 ;;
            *) return 1 ;;
        esac
    done < "$BACKUP_STATUS" 2>/dev/null || return 1
    [[ "$seen_db$seen_data$seen_success$seen_attempt$seen_outcome$seen_reason" == "111111" ]] || return 1
    case "$db" in ''|*[!0-9]*|0[0-9]*) return 1 ;; esac
    case "$data" in ''|*[!0-9]*|0[0-9]*) return 1 ;; esac
    [[ ${#db} -le 15 && ${#data} -le 15 ]] || return 1
    case "$attempt" in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) ;;
        *) return 1 ;;
    esac
    if [[ -n "$success" ]]; then
        case "$success" in
            [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) ;;
            *) return 1 ;;
        esac
    fi
    case "$outcome" in ok|failed) ;; *) return 1 ;; esac
    case "$reason" in
        ''|no_space|db_dump|data_archive|env|unknown) ;;
        *) return 1 ;;
    esac
    if [[ "$outcome" == "ok" && -n "$reason" ]]; then return 1; fi
    if [[ "$outcome" == "failed" && -z "$reason" ]]; then return 1; fi
    ST_DB_KB="$db"; ST_DATA_KB="$data"; ST_LAST_SUCCESS="$success"
    ST_LAST_ATTEMPT="$attempt"; ST_OUTCOME="$outcome"; ST_REASON="$reason"
    return 0
}

status_load() {
    status_read && return 0
    ST_DB_KB=0; ST_DATA_KB=0; ST_LAST_SUCCESS=""; ST_LAST_ATTEMPT=""
    ST_OUTCOME=""; ST_REASON=""
    return 1
}

status_fail() {
    local reason="$1" ts
    STATUS_NAMED=1
    cleanup_partials
    if [[ "$STATUS_NODATA" == "1" ]]; then
        return 0
    fi
    status_load >/dev/null 2>&1 || true
    ts="$(now_utc)"
    write_status "$ST_DB_KB" "$ST_DATA_KB" "$ST_LAST_SUCCESS" "$ts" "failed" "$reason"
}

status_success() {
    local db_kb="$1" data_kb="$2" nodata="${3:-0}" ts
    STATUS_NAMED=1
    if [[ "$nodata" == "1" ]]; then
        if status_read >/dev/null 2>&1; then
            write_status "$db_kb" "$ST_DATA_KB" "$ST_LAST_SUCCESS" \
                "$ST_LAST_ATTEMPT" "$ST_OUTCOME" "$ST_REASON"
        fi
        return 0
    fi
    status_load >/dev/null 2>&1 || true
    ts="$(now_utc)"
    write_status "$db_kb" "$data_kb" "$ts" "$ts" "ok" ""
}

cleanup_on_exit() {
    local rc=$?
    if [[ "$RESTORE_ACTIVE" == 1 && "$rc" != 0 && "$RESTORE_HANDLED" != 1 ]]; then
        restore_fail_report || true
    fi
    cleanup_partials
    if [[ "$DATA_RUN_ACTIVE" == "1" && "$STATUS_NAMED" != "1" ]]; then
        status_fail unknown
    fi
}
trap cleanup_on_exit EXIT

# Absolute path of a (possibly not yet existing) directory, without creating it.
abs_dir() {
    local d="$1"
    [[ "$d" != /* ]] && d="$REPO_DIR/$d"
    while [[ "$d" == */ && "$d" != "/" ]]; do d="${d%/}"; done
    printf '%s' "$d"
}

BACKUP_DIR="$(abs_dir "$BACKUP_DIR")"
case "$BACKUP_DIR/" in
    "$MC_DATA_DIR/"*)
        die "MC_BACKUP_DIR ($BACKUP_DIR) is inside $MC_DATA_DIR — every data archive would contain the older ones. Choose a folder outside it."
        ;;
esac

ensure_backup_dir() {
    if [[ ! -d "$BACKUP_DIR" ]]; then
        mkdir -p "$BACKUP_DIR"
        chmod 700 "$BACKUP_DIR"
    fi
}

data_archive_for() {
    local f="${1/mc_backup_/mc_data_}"
    printf '%s' "${f%.sql.gz}.tar.gz"
}

env_archive_for() {
    local f="${1/mc_backup_/mc_env_}"
    printf '%s' "${f%.sql.gz}.env.enc"
}

pins_file_for() {
    local f="${1/mc_backup_/mc_pins_}"
    printf '%s' "${f%.sql.gz}.txt"
}

# Value of NAME in a .env text (last assignment wins, quotes stripped).
env_value() {
    local v
    v="$(grep -E "^$1=" <<<"$2" | tail -n 1 | cut -d= -f2- || true)"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
    printf '%s' "$v"
}

# Sets PASSPHRASE: environment, then a passphrase file, then — only in a
# terminal — a prompt. Stays empty when none is available.
get_passphrase() {
    local purpose="$1" pf again=""
    PASSPHRASE=""
    if [[ -n "${MC_BACKUP_PASSPHRASE:-}" ]]; then
        PASSPHRASE="$MC_BACKUP_PASSPHRASE"
        return 0
    fi
    pf="$(cfg MC_BACKUP_PASSPHRASE_FILE "")"
    if [[ -n "$pf" ]]; then
        if [[ ! -r "$pf" ]]; then
            if [[ "$purpose" == "backup" ]]; then status_fail env; fi
            die "MC_BACKUP_PASSPHRASE_FILE is set but cannot be read: $pf"
        fi
        IFS= read -r PASSPHRASE < "$pf" || true
        return 0
    fi
    [[ -t 0 ]] || return 0
    if [[ "$purpose" == "backup" ]]; then
        read -r -s -p "Passphrase to encrypt .env into this backup (Enter = leave .env out): " PASSPHRASE || true
        echo
        if [[ -n "$PASSPHRASE" ]]; then
            read -r -s -p "Same passphrase again: " again || true
            echo
            if [[ "$again" != "$PASSPHRASE" ]]; then
                die "the two passphrases differ — nothing written."
            fi
        fi
    else
        read -r -s -p "Passphrase of the .env in this backup (Enter = keep the current .env): " PASSPHRASE || true
        echo
    fi
}

# Prints the .env stored in an encrypted archive, or fails (wrong passphrase,
# damaged file). The passphrase goes to openssl on a file descriptor, never
# on the command line.
decrypt_env() {
    local out
    out="$(openssl enc -d "${ENC_ARGS[@]}" -pass fd:3 -in "$1" 3<<<"$PASSPHRASE" 2>/dev/null)" || return 1
    [[ "${out%%$'\n'*}" == "$ENV_MARKER" ]] || return 1
    printf '%s\n' "${out#*$'\n'}"
}

# A database archive is valid when gzip is intact and the content is a
# complete pg_dump: header at the top, completion marker at the end.
check_dump() {
    local f="$1" head tail
    [[ -s "$f" ]] || return 1
    gzip -t "$f" 2>/dev/null || return 1
    head="$( (gzip -dc "$f" 2>/dev/null || true) | head -n 20)"
    grep -q -- '-- PostgreSQL database dump' <<<"$head" || return 1
    tail="$(gzip -dc "$f" 2>/dev/null | tail -n 20)" || return 1
    grep -q -- '-- PostgreSQL database dump complete' <<<"$tail" || return 1
}

# A data archive is valid when gzip and the tar structure read to the end.
check_data() {
    local f="$1"
    [[ -s "$f" ]] || return 1
    tar -tzf "$f" >/dev/null 2>&1
}

# The folders backups are read from: the backup folder, plus ./backups when
# it is a different folder.
backup_dirs() {
    printf '%s\n' "$BACKUP_DIR"
    [[ "$LEGACY_DIR" != "$BACKUP_DIR" ]] && printf '%s\n' "$LEGACY_DIR"
    return 0
}

# Files matching <pattern> in all backup folders, newest first (by timestamp
# in the name, so a copied file with a fresh mtime does not jump the queue).
find_backups() {
    local d
    while IFS= read -r d; do
        [[ -d "$d" ]] || continue
        find -H "$d" -maxdepth 1 -name "$1" -type f 2>/dev/null
    done < <(backup_dirs) | awk -F/ '{print $NF "\t" $0}' | sort -r | cut -f2-
}

# All daily DB archives from both locations, newest first.
list_dumps() { find_backups 'mc_backup_[0-9]*.sql.gz'; }

rotate() {
    local pattern="$1" keep="$2" label="$3" old
    old="$(find_backups "$pattern" | tail -n +$((keep + 1)))"
    if [[ -n "$old" ]]; then
        while IFS= read -r f; do rm -f -- "$f"; done <<<"$old"
        echo "Removed old $label (keeping the last $keep)."
    fi
}

# Refuse to start when the backup folder cannot hold another backup of the
# size of the last complete one (+10 %) and still keep MC_BACKUP_MIN_FREE_MB
# free. The last complete database and data archive sizes are remembered in
# ~/.mc/backup-status, so a data archive copied off the machine still counts.
# A full disk otherwise ends in a half archive — and stalls Postgres.
check_free_space() {
    local with_data="${1:-1}"
    local newest need_db=0 need_data=0 need_kb=0 free_kb data
    local reserve_kb=$((MIN_FREE_MB * 1024))
    if ! status_load; then
        if [[ -f "$BACKUP_STATUS" ]]; then
            echo "NOTE: ignoring unreadable backup status file $BACKUP_STATUS" >&2
        fi
    fi
    newest="$(list_dumps | head -n 1)"
    if [[ -n "$newest" ]]; then
        need_db=$(du -k "$newest" | cut -f1)
        if [[ "$with_data" != "0" ]]; then
            data="$(data_archive_for "$newest")"
            if [[ -f "$data" ]]; then
                need_data=$(du -k "$data" | cut -f1)
            fi
        fi
    fi
    if (( need_db < ST_DB_KB )); then need_db=$ST_DB_KB; fi
    if [[ "$with_data" != "0" ]]; then
        if (( need_data < ST_DATA_KB )); then need_data=$ST_DATA_KB; fi
        need_kb=$((need_db + need_data))
    else
        need_kb="$need_db"
    fi
    need_kb=$((need_kb + need_kb / 10))
    free_kb="$(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}')"
    if [[ -n "$free_kb" && "$free_kb" -lt $((need_kb + reserve_kb)) ]]; then
        local free_mb need_mb missing_kb missing_mb
        free_mb=$(awk -v k="$free_kb" 'BEGIN { printf "%.1f", k/1024 }')
        need_mb=$(awk -v k="$need_kb" 'BEGIN { printf "%.1f", k/1024 }')
        missing_kb=$((need_kb + reserve_kb - free_kb))
        missing_mb=$(awk -v k="$missing_kb" 'BEGIN { printf "%.1f", k/1024 }')
        status_fail no_space
        die "not enough free space in $BACKUP_DIR: ${free_mb} MB free, ${need_mb} MB needed for the backup, ${MIN_FREE_MB} MB must stay free, ${missing_mb} MB missing. Free space (old backups in $BACKUP_DIR or $LEGACY_DIR) or lower MC_BACKUP_KEEP. If the backup became much smaller, delete $BACKUP_STATUS and run again."
    fi
}

# make_backup <prefix> [nodata]  — writes mc_backup_<prefix><ts>.sql.gz
# (+ mc_data_… unless "nodata", + mc_env_… with a passphrase) to temporary
# names, checks them, then renames. Sets LAST_BACKUP.
make_backup() {
    local prefix="$1" with_data=1 ts db tmp_db data tmp_data size
    local db_kb=0 data_kb=0
    [[ "${2:-}" == "nodata" ]] && with_data=0
    if [[ "$with_data" == "0" ]]; then
        STATUS_NODATA=1
        DATA_RUN_ACTIVE=0
    else
        STATUS_NODATA=0
        DATA_RUN_ACTIVE=1
        STATUS_NAMED=0
    fi
    ensure_backup_dir
    ts="$(date +%Y-%m-%d_%H-%M-%S)"
    db="$BACKUP_DIR/mc_backup_${prefix}${ts}.sql.gz"
    tmp_db="$db.partial"
    data="$(data_archive_for "$db")"
    tmp_data="$data.partial"
    PARTIALS+=("$tmp_db" "$tmp_data")
    check_free_space "$with_data"

    echo "Backing up the database..."
    if ! dc exec -T db pg_dump -U "$DB_USER" "$DB_NAME" | gzip > "$tmp_db"; then
        status_fail db_dump
        die "database dump failed — no backup written. Is the db container running?"
    fi
    check_dump "$tmp_db" || { status_fail db_dump; die "the new database dump failed its check — no backup written."; }
    mv -f -- "$tmp_db" "$db"
    db_kb="$(du -k "$db" | cut -f1)"
    size="$(du -h "$db" | cut -f1)"
    echo "Database backup: $db ($size)"

    # ~/.mc is the real data home (ADR-022): agent configs, vault, skills,
    # MCP servers, deliverables. Errors here are not hidden.
    if [[ "$with_data" == 0 ]]; then
        echo "MC data ($MC_DATA_DIR) is not part of this backup."
    elif [[ -d "$MC_DATA_DIR" ]]; then
        echo "Backing up MC data ($MC_DATA_DIR)..."
        local tar_err="$tmp_data.err" rc=0
        PARTIALS+=("$tar_err")
        tar -czf "$tmp_data" -C "$HOME" \
            --exclude='*/node_modules' \
            --exclude='*/.venv' \
            --exclude='*/__pycache__' \
            --exclude='*/.git' \
            --exclude='.mc/backup-status' \
            --exclude='.mc/backup-status.tmp.*' \
            .mc/ 2>"$tar_err" || rc=$?
        if [[ -s "$tar_err" ]]; then sed 's/^/  /' "$tar_err" >&2; fi
        if [[ "$rc" != 0 ]]; then
            # Agents keep writing while the backup runs. A file that changed
            # or vanished mid-read is normal (GNU tar exits 1 for it); any
            # other message — an unreadable file, a full disk — is a failure.
            # bsdtar (macOS) says "Truncated input file" for a file that shrank.
            if [[ ! -s "$tar_err" ]] || grep -v -E 'file changed as we read it|File removed before we read it|socket ignored|Truncated input file' "$tar_err" | grep -q .; then
                status_fail data_archive
                die "MC data archive failed (tar errors above) — the database backup $db is fine, the ~/.mc half is missing."
            fi
            echo "  Note: some files changed while they were read (agents were working); the archive is still valid."
        fi
        check_data "$tmp_data" || { status_fail data_archive; die "MC data archive failed its check — the ~/.mc half is missing."; }
        mv -f -- "$tmp_data" "$data"
        data_kb="$(du -k "$data" | cut -f1)"
        size="$(du -h "$data" | cut -f1)"
        echo "MC data backup: $data ($size)"
    else
        echo "No $MC_DATA_DIR directory — only the database was backed up."
    fi

    # .env holds the master keys (SECRETS_ENCRYPTION_KEY, DB_PASSWORD,
    # JWT_SECRET_KEY). It is only ever stored encrypted.
    if [[ -f "$ENV_FILE" ]]; then
        local envf tmp_env
        envf="$(env_archive_for "$db")"
        tmp_env="$envf.partial"
        PARTIALS+=("$tmp_env")
        if [[ -z "$PASSPHRASE" ]]; then
            echo "NOTE: .env was not backed up — no passphrase. Without .env a restore on another"
            echo "      machine cannot read the stored API keys. Set MC_BACKUP_PASSPHRASE or"
            echo "      MC_BACKUP_PASSPHRASE_FILE, or run ./backup.sh in a terminal to be asked."
        elif ! command -v openssl >/dev/null 2>&1; then
            echo "NOTE: .env was not backed up — openssl is not installed."
        else
            { printf '%s\n' "$ENV_MARKER"; cat "$ENV_FILE"; } \
                | openssl enc -e "${ENC_ARGS[@]}" -salt -pass fd:3 -out "$tmp_env" 3<<<"$PASSPHRASE" \
                || { status_fail env; die "encrypting .env failed."; }
            decrypt_env "$tmp_env" >/dev/null || { status_fail env; die "the encrypted .env failed its check."; }
            mv -f -- "$tmp_env" "$envf"
            echo "Encrypted .env: $envf"
        fi
    fi
    if [[ "$with_data" == "0" ]]; then
        status_success "$db_kb" 0 1
    else
        status_success "$db_kb" "$data_kb" 0
        DATA_RUN_ACTIVE=0
    fi
    LAST_BACKUP="$db"
}

# The versions the install runs right now — no secrets, plain text — so a
# pre-update backup says which code and images belong to its database.
write_pins() {
    local db="$1" pins tmp schema
    pins="$(pins_file_for "$db")"
    tmp="$pins.partial"
    PARTIALS+=("$tmp")
    schema="$(dc exec -T db psql -U "$DB_USER" -d "$DB_NAME" -tAc 'select version_num from alembic_version' 2>/dev/null | tr -d '[:space:]')" || schema=""
    {
        echo "# Mission Control pins at $(date -u +%Y-%m-%dT%H:%M:%SZ) — belongs to $(basename "$db")"
        echo "GIT_TAG=$(git -C "$REPO_DIR" describe --tags --exact-match HEAD 2>/dev/null || true)"
        echo "GIT_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || true)"
        echo "SCHEMA=$schema"
        echo "MC_CHANNEL=$(cfg MC_CHANNEL "")"
        echo "MC_IMAGE_TAG=$(cfg MC_IMAGE_TAG "")"
        echo "MC_AGENT_IMAGE_TAG=$(cfg MC_AGENT_IMAGE_TAG "")"
    } > "$tmp"
    mv -f -- "$tmp" "$pins"
    echo "Pins: $pins"
}

# Older than <days> by modification time (find -mmin works on GNU and BSD).
older_than_days() {
    [[ -n "$(find "$1" -maxdepth 0 -mmin +$(($2 * 24 * 60)) 2>/dev/null)" ]]
}

# Pre-update sets: the newest PREUPDATE_KEEP, none older than
# PREUPDATE_MAX_DAYS. The set just written (<keep>) always stays.
rotate_preupdate() {
    local keep_file="$1" f n=0 removed=0 g
    while IFS= read -r f; do
        [[ -n "$f" ]] || continue
        # Only sets that stay count towards the newest PREUPDATE_KEEP.
        if [[ "$f" == "$keep_file" ]] || { [[ "$n" -lt "$PREUPDATE_KEEP" ]] && ! older_than_days "$f" "$PREUPDATE_MAX_DAYS"; }; then
            n=$((n + 1))
            continue
        fi
        for g in "$f" "$(pins_file_for "$f")" "$(env_archive_for "$f")" "$(data_archive_for "$f")"; do
            rm -f -- "$g"
        done
        removed=$((removed + 1))
    done < <(find_backups 'mc_backup_preupdate_*.sql.gz')
    if [[ "$removed" -gt 0 ]]; then
        echo "Removed $removed old pre-update backup(s) (keeping the newest $PREUPDATE_KEEP, at most $PREUPDATE_MAX_DAYS days)."
    fi
    return 0
}

cmd_preupdate() {
    [[ -f "$ENV_FILE" ]] && get_passphrase backup
    make_backup "preupdate_" nodata
    write_pins "$LAST_BACKUP"
    rotate_preupdate "$LAST_BACKUP"
    # The update engine reads this line; keep its wording.
    echo "Pre-update backup: $LAST_BACKUP"
}

cmd_backup() {
    [[ -f "$ENV_FILE" ]] && get_passphrase backup
    make_backup ""
    rotate 'mc_backup_[0-9]*.sql.gz' "$KEEP_LAST" "database backups"
    rotate 'mc_data_[0-9]*.tar.gz' "$KEEP_LAST" "MC data backups"
    rotate 'mc_env_[0-9]*.env.enc' "$KEEP_LAST" "encrypted .env copies"
    echo "Done."
}

cmd_list() {
    local f status data full=0
    [[ "${1:-}" == "--full" ]] && full=1
    echo "Backup folder: $BACKUP_DIR"
    [[ -d "$LEGACY_DIR" && "$LEGACY_DIR" != "$BACKUP_DIR" ]] && echo "Older folder:  $LEGACY_DIR (still read)"
    local found=0
    while IFS= read -r f; do
        [[ -n "$f" ]] || continue
        found=1
        if check_dump "$f"; then status="ok"; else status="DAMAGED"; fi
        data="$(data_archive_for "$f")"
        if [[ ! -f "$data" ]]; then
            data="(no data archive)"
        elif [[ "$full" == 1 ]]; then
            if check_data "$data"; then data="+ data $(du -h "$data" | cut -f1) ok"; else data="+ data DAMAGED"; fi
        else
            data="+ data $(du -h "$data" | cut -f1)"
        fi
        printf '%-8s %s  %s %s\n' "$status" "$f" "$(du -h "$f" | cut -f1)" "$data"
    done < <(list_dumps; find_backups 'mc_backup_preupdate_*.sql.gz'; find_backups 'mc_backup_pre-restore_*.sql.gz')
    [[ "$found" == 1 ]] || echo "No backups found."
}

running_services() {
    local svc running
    running="$(dc ps --services --filter status=running 2>/dev/null || true)"
    for svc in "${STOP_SERVICES[@]}"; do
        grep -qx -- "$svc" <<<"$running" && printf '%s\n' "$svc"
    done
    return 0
}

# Shell-quote a path for a command printed to the person.
shell_quote() { printf '%q' "$1"; }

# Escape a database name for a POSIX regular expression (PostgreSQL ~).
escape_ere() {
    local s="$1" out="" ch i
    for (( i = 0; i < ${#s}; i++ )); do
        ch="${s:i:1}"
        case "$ch" in
            '.'|'^'|'$'|'*'|'+'|'?'|'('|')'|'['|']'|'{'|'}'|'|'|'_'|'\') out="${out}\\${ch}" ;;
            *) out="${out}${ch}" ;;
        esac
    done
    printf '%s' "$out"
}

bytes_to_mb() { awk -v b="${1:-0}" 'BEGIN { printf "%.1f", b / 1048576 }'; }

# Every command printed to the person is a single, working shell line.
# Identifiers are double-quoted inside single-quoted SQL; literals use $$...$$.
db_drop_command() {
    printf "docker compose -p %s exec -T db psql -U %s -d postgres -v ON_ERROR_STOP=1 -c 'DROP DATABASE IF EXISTS \"%s\" WITH (FORCE);'" \
        "$PROJECT_NAME" "$DB_USER" "$1"
}

inspect_dbs_command() {
    local list="" n
    for n in "$@"; do
        [[ -n "$list" ]] && list="$list, "
        list="${list}\$\$${n}\$\$"
    done
    printf "docker compose -p %s exec -T db psql -U %s -d postgres -c 'SELECT datname, pg_database_size(datname) FROM pg_database WHERE datname IN (%s) ORDER BY datname;'" \
        "$PROJECT_NAME" "$DB_USER" "$list"
}

swap_back_command() {
    printf "docker compose -p %s exec -T db psql -U %s -d postgres -v ON_ERROR_STOP=1 --single-transaction" \
        "$PROJECT_NAME" "$DB_USER"
    printf " -c 'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN (\$\$%s\$\$, \$\$%s\$\$, \$\$%s\$\$) AND pid <> pg_backend_pid();'" "$DB_NAME" "$RESTORE_STAGE_DB" "$RESTORE_OLD_DB"
    printf " -c 'ALTER DATABASE \"%s\" RENAME TO \"%s\";'" "$DB_NAME" "$RESTORE_STAGE_DB"
    if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
        printf " -c 'ALTER DATABASE \"%s\" RENAME TO \"%s\";'" "$RESTORE_OLD_DB" "$DB_NAME"
        printf " -c 'ALTER DATABASE \"%s\" ALLOW_CONNECTIONS true;'" "$DB_NAME"
    fi
    printf '\n'
}

mc_restore_command() {
    printf '(umask 022; tar -xpzf %s -C %s --exclude=%s --exclude=%s)' \
        "$(shell_quote "$1")" "$(shell_quote "$HOME")" \
        "$(shell_quote ".mc/backup-status")" "$(shell_quote ".mc/backup-status.tmp.*")"
}

# Ask the database whether the swap happened. Three answers: yes, no, unknown.
db_snapshot_query() {
    dc exec -T db psql -U "$DB_USER" -d postgres -tA -F '|' -v ON_ERROR_STOP=1 \
        -c "SELECT datname, pg_database_size(oid) FROM pg_database WHERE datname IN ('$DB_NAME', '$RESTORE_STAGE_DB', '$RESTORE_OLD_DB') ORDER BY datname;" 2>/dev/null
}

snapshot_size() {
    local want="$1" name size
    while IFS='|' read -r name size; do
        if [[ "$name" == "$want" ]]; then
            printf '%s' "${size:-}"
            return 0
        fi
    done <<<"$RESTORE_SNAPSHOT"
    return 1
}

snapshot_has() { snapshot_size "$1" >/dev/null; }

db_can_answer() {
    dc exec -T db psql -U "$DB_USER" -d postgres -tAc "SELECT 1" >/dev/null 2>&1
}

wait_for_db() {
    local timeout="${MC_RESTORE_DB_WAIT:-30}" i=0
    while :; do
        db_can_answer && return 0
        (( i >= timeout )) && return 1
        sleep 1
        i=$((i + 1))
    done
}

wait_for_swap_end() {
    local timeout="${MC_RESTORE_DB_WAIT:-30}" start=$SECONDS n
    while :; do
        n="$(dc exec -T db psql -U "$DB_USER" -d postgres -tAc \
            "SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND state IN ('active', 'idle in transaction', 'idle in transaction (aborted)') AND (query ILIKE '%ALTER DATABASE%' OR query ILIKE '%pg_terminate_backend%');" \
            2>/dev/null | tr -d '[:space:]')" || return 1
        [[ "$n" =~ ^[0-9]+$ ]] || return 1
        (( n == 0 )) && return 0
        (( SECONDS - start >= timeout )) && return 1
        sleep 1
    done
}

ask_swap_state() {
    local out name rest has_db=0 has_stage=0 has_old=0
    RESTORE_DB_STATE="unknown"
    wait_for_db || return 1
    wait_for_swap_end || return 1
    out="$(db_snapshot_query)" || return 1
    RESTORE_SNAPSHOT="$out"
    while IFS='|' read -r name rest; do
        [[ -n "$name" ]] || continue
        if [[ "$name" == "$DB_NAME" ]]; then has_db=1
        elif [[ "$name" == "$RESTORE_STAGE_DB" ]]; then has_stage=1
        elif [[ "$name" == "$RESTORE_OLD_DB" ]]; then has_old=1
        fi
    done <<<"$out"
    if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
        if (( has_old == 1 && has_db == 1 && has_stage == 0 )); then
            RESTORE_DB_STATE="yes"
        elif (( has_db == 1 && has_old == 0 )); then
            RESTORE_DB_STATE="no"
        fi
    else
        if (( has_db == 1 && has_stage == 0 )); then
            RESTORE_DB_STATE="yes"
        elif (( has_db == 0 )); then
            RESTORE_DB_STATE="no"
        fi
    fi
    return 0
}

# Put the swapped names back (old live again, new back under its staging name).
restore_swap_back() {
    local args=(-U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 --single-transaction)
    args+=(-c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$DB_NAME', '$RESTORE_STAGE_DB', '$RESTORE_OLD_DB') AND pid <> pg_backend_pid();")
    args+=(-c "ALTER DATABASE \"$DB_NAME\" RENAME TO \"$RESTORE_STAGE_DB\";")
    if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
        args+=(-c "ALTER DATABASE \"$RESTORE_OLD_DB\" RENAME TO \"$DB_NAME\";")
        args+=(-c "ALTER DATABASE \"$DB_NAME\" ALLOW_CONNECTIONS true;")
    fi
    dc exec -T db psql "${args[@]}" >/dev/null 2>&1
}

restore_env_rollback() {
    [[ "$RESTORE_ENV_CHANGED" == 1 ]] || return 0
    if [[ "$RESTORE_ENV_PRE_REGULAR" == 1 && -n "$RESTORE_ENV_KEPT" && -f "$RESTORE_ENV_KEPT" ]]; then
        if [[ -f "$ENV_FILE" ]]; then
            cat -- "$RESTORE_ENV_KEPT" > "$ENV_FILE" || return 1
        else
            cp -p -- "$RESTORE_ENV_KEPT" "$ENV_FILE" || return 1
        fi
        chmod 600 "$ENV_FILE" 2>/dev/null || true
    elif [[ "$RESTORE_ENV_PRE_EXISTED" == 0 ]]; then
        rm -f -- "$ENV_FILE" || return 1
    fi
    return 0
}

restore_password_rollback() {
    [[ "$RESTORE_PASSWORD_CHANGED" == 1 && -n "$RESTORE_OLD_PASSWORD" ]] || return 0
    printf "ALTER ROLE %s PASSWORD '%s';\n" "$DB_USER" "${RESTORE_OLD_PASSWORD//\'/\'\'}" \
        | dc exec -T db psql -U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 >/dev/null
}

restore_start_advice() {
    if [[ "${MC_RESTORE_FROM_UPDATE:-}" == 1 ]]; then
        return 0  # the update engine says itself what comes next
    elif [[ -n "$RESTORE_STOPPED" ]]; then
        printf ' — start them again with: docker compose -p %s start %s' \
            "$PROJECT_NAME" "$(tr '\n' ' ' <<<"$RESTORE_STOPPED" | sed 's/ $//')"
    else
        printf ' — start the stack with: docker compose -p %s up -d' "$PROJECT_NAME"
    fi
}

restore_keep_old_note() {
    [[ "$RESTORE_OLD_EXISTS" == 1 && -n "$RESTORE_OLD_DB" ]] || return 0
    echo "The previous database is kept as $RESTORE_OLD_DB; once the services are up, remove it with: $(db_drop_command "$RESTORE_OLD_DB")"
}

restore_old_leftovers_note() {
    local escaped pattern out name size
    escaped="$(escape_ere "$DB_NAME")"
    pattern="^${escaped}_(restore|old)_[0-9]{8}_[0-9]{6}_[0-9]+\$"
    out="$(dc exec -T db psql -U "$DB_USER" -d postgres -tA -F '|' -v ON_ERROR_STOP=1 \
        -c "SELECT datname, pg_database_size(oid) FROM pg_database WHERE datname ~ '$pattern' ORDER BY datname;" 2>/dev/null)" || return 1
    while IFS='|' read -r name size; do
        [[ -n "$name" ]] || continue
        if [[ "$name" == "${DB_NAME}_old_"* ]]; then
            echo "Leftover database from an earlier run: $name ($(bytes_to_mb "$size") MB); it may hold the only copy of the old data. It is NOT removed."
        else
            echo "Leftover database from an earlier run: $name ($(bytes_to_mb "$size") MB); it is NOT removed."
        fi
        echo "  Remove it with: $(db_drop_command "$name")"
    done <<<"$out"
    return 0
}

restore_mc_note() {
    local sdata
    [[ "$RESTORE_MC_TOUCHED" == 1 ]] || return 0
    if [[ -n "$RESTORE_SAFETY_FILE" ]]; then
        sdata="$(data_archive_for "$RESTORE_SAFETY_FILE")"
        if [[ -f "$sdata" ]]; then
            echo "~/.mc was already overwritten and cannot be put back by this script; restore it from the safety copy with: $(mc_restore_command "$sdata")" >&2
        else
            echo "~/.mc was already overwritten and cannot be put back by this script; the safety copy has no ~/.mc archive." >&2
        fi
    else
        echo "~/.mc was already overwritten and cannot be put back by this script; there is no safety copy (--no-safety-copy)." >&2
    fi
    return 0
}

read_db_state() {
    local out
    DB_OLD_EXISTS=0; DB_LIVE_BYTES=0; DB_DATA_DIR=""; DB_WAL_DIR=""
    out="$(dc exec -T db psql -U "$DB_USER" -d postgres -tA -F '|' -v ON_ERROR_STOP=1 \
        -c "SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_database WHERE datname = '$DB_NAME') THEN 1 ELSE 0 END, CASE WHEN EXISTS (SELECT 1 FROM pg_database WHERE datname = '$DB_NAME') THEN pg_database_size('$DB_NAME') ELSE 0 END, current_setting('data_directory'), current_setting('data_directory') || '/pg_wal';" 2>/dev/null)" || return 1
    IFS='|' read -r DB_OLD_EXISTS DB_LIVE_BYTES DB_DATA_DIR DB_WAL_DIR <<<"$out" || true
    [[ "$DB_OLD_EXISTS" == 0 || "$DB_OLD_EXISTS" == 1 ]] || return 1
    [[ "$DB_LIVE_BYTES" =~ ^[0-9]+$ ]] || return 1
    [[ -n "$DB_DATA_DIR" && -n "$DB_WAL_DIR" ]] || return 1
    return 0
}

# Report a failed restore. The last stderr line is always the reason/state.
restore_fail_report() {
    local state="" reason="" rolled_back=0 size="" inspect_cmd="" env_rb=0 pw_rb=0
    local failed="RESTORE FAILED: ${RESTORE_CAUSE:-it stopped while $RESTORE_STEP}"
    set +e
    trap '' INT TERM HUP
    [[ "$RESTORE_HANDLED" == 1 ]] && return 0
    RESTORE_HANDLED=1
    # Stop what this restore stopped before asking or swapping names back.
    if [[ -n "$RESTORE_STOPPED" ]]; then
        # shellcheck disable=SC2086
        dc stop $RESTORE_STOPPED >/dev/null 2>&1
    fi
    if ask_swap_state; then state="$RESTORE_DB_STATE"; else state="unknown"; fi
    if [[ "$state" == "yes" ]]; then
        if ! restore_env_rollback; then env_rb=1; fi
        if ! restore_password_rollback; then pw_rb=1; fi
        if restore_swap_back; then
            if ask_swap_state; then state="$RESTORE_DB_STATE"; else state="unknown"; fi
            [[ "$state" == "no" ]] && rolled_back=1
        else
            if ask_swap_state; then state="$RESTORE_DB_STATE"; else state="unknown"; fi
        fi
    fi
    if [[ "$env_rb" == 1 ]]; then
        echo "The kept .env could not be put back; .env may still be the restored one." >&2
    fi
    if [[ "$pw_rb" == 1 ]]; then
        echo "The old database password could not be put back." >&2
    fi
    restore_mc_note
    # The failed copy of this run, if the snapshot just asked says it exists.
    if snapshot_has "$RESTORE_STAGE_DB" && [[ "$RESTORE_STAGE_DB" != "$DB_NAME" ]]; then
        size="$(snapshot_size "$RESTORE_STAGE_DB" || true)"
        echo "The failed restore copy is kept as database $RESTORE_STAGE_DB ($(bytes_to_mb "$size") MB); remove it later with: $(db_drop_command "$RESTORE_STAGE_DB")" >&2
    fi
    if [[ "$state" == "yes" ]]; then
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            size="$(snapshot_size "$RESTORE_OLD_DB" || true)"
            if [[ -n "$size" ]]; then
                echo "The old database $RESTORE_OLD_DB is kept ($(bytes_to_mb "$size") MB); the new data is live in $DB_NAME." >&2
            fi
            echo "Put the old database back with: $(swap_back_command)" >&2
            reason="$failed; the swap is still in place; swap it back with the command above, where $DB_NAME is new and $RESTORE_OLD_DB is the old database."
        else
            echo "Remove the new database with: $(db_drop_command "$DB_NAME")" >&2
            reason="$failed; the swap is still in place; $DB_NAME is the new database and no old database existed."
        fi
    elif [[ "$state" == "unknown" ]]; then
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            inspect_cmd="$(inspect_dbs_command "$DB_NAME" "$RESTORE_OLD_DB" "$RESTORE_STAGE_DB")"
            echo "The database could not be asked whether the swap happened; check $DB_NAME, $RESTORE_OLD_DB and $RESTORE_STAGE_DB." >&2
        else
            inspect_cmd="$(inspect_dbs_command "$DB_NAME" "$RESTORE_STAGE_DB")"
            echo "The database could not be asked whether the swap happened; check $DB_NAME and $RESTORE_STAGE_DB." >&2
        fi
        echo "See which is which with: $inspect_cmd" >&2
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            echo "If $RESTORE_OLD_DB exists, the swap happened and it holds your old data." >&2
        fi
        if [[ "$RESTORE_ENV_CHANGED" == 1 ]]; then
            echo ".env is already the one from the backup, and the database may have its password.${RESTORE_ENV_KEPT:+ The previous .env is $RESTORE_ENV_KEPT.}" >&2
        fi
        reason="$failed; it is unknown whether the swap happened; run the command above to see which database holds which data before starting anything."
    elif [[ "$rolled_back" == 1 ]]; then
        reason="$failed; the swap was put back; database $DB_NAME is the old database again and the services are stopped$(restore_start_advice)"
    else
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            reason="$failed; the swap did not happen; database $DB_NAME is still the old database and the services are stopped$(restore_start_advice)"
        else
            reason="$failed; the swap did not happen; there is no database named $DB_NAME and the services are stopped$(restore_start_advice)"
        fi
    fi
    echo "$reason" >&2
    return 0
}

backend_health_state() {
    local id status
    id="$(dc ps -q backend 2>/dev/null | head -n 1)"
    [[ -n "$id" ]] || { printf 'missing'; return 0; }
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id" 2>/dev/null)" || { printf ''; return 0; }
    status="${status%%$'\n'*}"
    status="${status%%|*}"
    printf '%s' "$status" | tr -d '[:space:]'
}

wait_for_backend_healthy() {
    local timeout="${MC_RESTORE_HEALTH_TIMEOUT:-300}" start=$SECONDS state
    while :; do
        state="$(backend_health_state)"
        case "$state" in
            healthy) return 0 ;;
            unhealthy|exited|dead|created|missing) return 1 ;;
            running)
                while (( SECONDS - start < 10 )); do sleep 1; done
                state="$(backend_health_state)"
                [[ "$state" == "running" || "$state" == "healthy" ]] && return 0
                return 1 ;;
            *)
                (( SECONDS - start >= timeout )) && return 1
                sleep 1 ;;
        esac
    done
}

# The services started but the backend did not become healthy: keep the old
# database, do not swap back (the backend may be migrating).
restore_healthy_fail_report() {
    local state="" reason="" inspect_cmd="" size=""
    set +e
    trap '' INT TERM HUP
    if ask_swap_state; then state="$RESTORE_DB_STATE"; else state="unknown"; fi
    if [[ "$state" == "yes" ]]; then
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            size="$(snapshot_size "$RESTORE_OLD_DB" || true)"
            if [[ -n "$size" ]]; then
                echo "The previous database is kept as $RESTORE_OLD_DB ($(bytes_to_mb "$size") MB); remove it later with: $(db_drop_command "$RESTORE_OLD_DB")" >&2
            fi
            echo "A long migration may still be running: look at the backend first. Put the old database back with: $(swap_back_command)" >&2
            reason="RESTORE FAILED: the backend was not seen healthy; the new database is live in $DB_NAME and the old one is kept as $RESTORE_OLD_DB — check the backend before removing it."
        else
            reason="RESTORE FAILED: the backend was not seen healthy; the new database is live in $DB_NAME and there was no old database."
        fi
    elif [[ "$state" == "unknown" ]]; then
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            inspect_cmd="$(inspect_dbs_command "$DB_NAME" "$RESTORE_OLD_DB" "$RESTORE_STAGE_DB")"
            echo "The database could not be asked whether the swap happened; check $DB_NAME, $RESTORE_OLD_DB and $RESTORE_STAGE_DB." >&2
        else
            inspect_cmd="$(inspect_dbs_command "$DB_NAME" "$RESTORE_STAGE_DB")"
            echo "The database could not be asked whether the swap happened; check $DB_NAME and $RESTORE_STAGE_DB." >&2
        fi
        echo "See which is which with: $inspect_cmd" >&2
        reason="RESTORE FAILED: the backend was not seen healthy and it is unknown whether the swap happened; run the command above before starting anything."
    else
        if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
            reason="RESTORE FAILED: the backend was not seen healthy and the swap did not happen; database $DB_NAME is still the old database."
        else
            reason="RESTORE FAILED: the backend was not seen healthy and the swap did not happen; there is no database named $DB_NAME."
        fi
    fi
    echo "$reason" >&2
    return 0
}

cmd_restore() {
    local file="" yes=0 safety=1 keep_env=0 arg
    for arg in "$@"; do
        case "$arg" in
            --yes|-y) yes=1 ;;
            --no-safety-copy) safety=0 ;;
            --keep-env) keep_env=1 ;;
            -*) die "unknown option: $arg" ;;
            *) file="$arg" ;;
        esac
    done

    # 1. Pick and check the archive pair. Nothing has been changed yet.
    local explicit="$file"
    if [[ -n "$file" ]]; then
        [[ "$file" != /* ]] && file="$START_DIR/$file"   # relative to where you stand
        [[ -f "$file" ]] || die "no such file: $file"
        file="$(cd "$(dirname "$file")" && pwd)/$(basename "$file")"
        echo "Checking $file ..."
        check_dump "$file" || die "archive damaged or not a complete pg_dump: $file — nothing changed."
    else
        local f
        while IFS= read -r f; do
            [[ -n "$f" ]] || continue
            echo "Checking $f ..."
            if ! check_dump "$f"; then echo "  damaged, skipped."; continue; fi
            if [[ -f "$(data_archive_for "$f")" ]] && ! check_data "$(data_archive_for "$f")"; then
                echo "  its MC data archive is damaged, skipped."
                continue
            fi
            file="$f"
            break
        done < <(list_dumps)
        [[ -n "$file" ]] || die "no valid backup found in $BACKUP_DIR or $LEGACY_DIR — nothing changed."
    fi
    local data
    data="$(data_archive_for "$file")"
    if [[ -n "$explicit" && -f "$data" ]]; then
        echo "Checking $data ..."
        check_data "$data" || die "MC data archive damaged: $data — nothing changed."
    fi

    local envf new_env="" restore_env=0
    envf="$(env_archive_for "$file")"
    if [[ -f "$envf" && "$keep_env" == 0 ]]; then
        get_passphrase restore
        if [[ -n "$PASSPHRASE" ]]; then
            command -v openssl >/dev/null 2>&1 || die "this backup holds an encrypted .env, but openssl is not installed — nothing changed."
            new_env="$(decrypt_env "$envf")" \
                || die "wrong passphrase or damaged .env archive: $envf — nothing changed."
            restore_env=1
        fi
    fi

    echo
    echo "WARNING: this replaces the current database."
    echo "  Database: $file"
    if [[ -f "$data" ]]; then
        echo "  MC data:  $data  (extracted over ~/.mc)"
    else
        echo "  MC data:  no matching mc_data archive — ~/.mc is NOT restored."
    fi
    if [[ "$restore_env" == 1 ]]; then
        echo "  .env:     $envf  (the current .env is kept as .env.backup-pre-restore-<time>)"
    elif [[ "$keep_env" == 1 ]]; then
        echo "  .env:     --keep-env — the current .env stays."
    elif [[ -f "$envf" ]]; then
        echo "  .env:     not restored (no passphrase) — the current .env stays."
    else
        echo "  .env:     not in this backup — the current .env stays."
    fi
    if [[ "$safety" == 1 ]]; then
        echo "  The current state is saved first as a pre-restore backup in $BACKUP_DIR."
    else
        echo "  --no-safety-copy: the current state is NOT saved."
    fi
    if [[ "$yes" != 1 ]]; then
        local confirm=""
        read -r -p "Continue? (y/n): " confirm || true
        if [[ "$confirm" != "y" && "$confirm" != "j" ]]; then
            echo "Aborted. Nothing changed."
            exit 0
        fi
    fi

    # 2. Preflight database: state, old leftovers, free space (no service stopped).
    if ! read_db_state; then
        die "could not read the database state (is the db container running?) — nothing changed."
    fi
    RESTORE_OLD_EXISTS="$DB_OLD_EXISTS"
    if ! restore_old_leftovers_note; then
        die "could not list earlier restore databases — nothing changed."
    fi
    local dump_bytes free_data_kb free_wal_kb free_kb need_bytes max_bytes free_mb need_mb
    if ! dump_bytes="$(gzip -dc "$file" | wc -c | tr -d '[:space:]')" || ! [[ "$dump_bytes" =~ ^[0-9]+$ ]]; then
        die "could not read the unpacked dump size — nothing changed."
    fi
    max_bytes="$DB_LIVE_BYTES"
    (( dump_bytes > max_bytes )) && max_bytes="$dump_bytes"
    need_bytes=$(( 2 * max_bytes + 1073741824 ))
    free_data_kb="$(dc exec -T db df -Pk "$DB_DATA_DIR" 2>/dev/null | awk 'NR==2 {print $4}')" || free_data_kb=""
    free_wal_kb="$(dc exec -T db df -Pk "$DB_WAL_DIR" 2>/dev/null | awk 'NR==2 {print $4}')" || free_wal_kb=""
    if ! [[ "$free_data_kb" =~ ^[0-9]+$ && "$free_wal_kb" =~ ^[0-9]+$ ]]; then
        die "could not read free space at $DB_DATA_DIR and $DB_WAL_DIR — nothing changed."
    fi
    free_kb="$free_data_kb"
    (( free_wal_kb < free_kb )) && free_kb="$free_wal_kb"
    if (( free_kb * 1024 < need_bytes )); then
        free_mb="$(awk -v k="$free_kb" 'BEGIN { printf "%.1f", k/1024 }')"
        need_mb="$(awk -v b="$need_bytes" 'BEGIN { printf "%.1f", b/1048576 }')"
        die "not enough free space in the database volume (data directory and pg_wal): ${free_mb} MB free, ${need_mb} MB needed (2 x the larger of live database and unpacked dump, plus 1 GB) — nothing changed."
    fi

    # 3. Safety copy of the current state.
    local safety_file=""
    if [[ "$safety" == 1 ]]; then
        echo "Saving the current state..."
        make_backup "pre-restore_"
        safety_file="$LAST_BACKUP"
        rotate 'mc_backup_pre-restore_*.sql.gz' "$PRE_RESTORE_KEEP" "pre-restore copies"
        rotate 'mc_data_pre-restore_*.tar.gz' "$PRE_RESTORE_KEEP" "pre-restore data copies"
        rotate 'mc_env_pre-restore_*.env.enc' "$PRE_RESTORE_KEEP" "pre-restore .env copies"
    fi
    RESTORE_SAFETY_FILE="$safety_file"

    # 4. Stop everything that writes to the database.
    local stopped stage_db old_db stamp
    stopped="$(running_services)"
    stamp="$(date +%Y%m%d_%H%M%S)_$$"
    stage_db="${DB_NAME}_restore_${stamp}"
    old_db="${DB_NAME}_old_${stamp}"
    RESTORE_STAGE_DB="$stage_db"
    RESTORE_OLD_DB="$old_db"
    RESTORE_STOPPED="$stopped"
    RESTORE_ACTIVE=1
    RESTORE_HANDLED=0
    RESTORE_DB_STATE="unknown"
    RESTORE_SNAPSHOT=""
    RESTORE_ENV_CHANGED=0
    RESTORE_ENV_KEPT=""
    RESTORE_ENV_PRE_EXISTED=0
    RESTORE_ENV_PRE_REGULAR=0
    RESTORE_PASSWORD_CHANGED=0
    RESTORE_OLD_PASSWORD=""
    RESTORE_MC_TOUCHED=0
    RESTORE_CAUSE=""
    RESTORE_STEP="stopping the services"
    trap 'RESTORE_CAUSE="interrupted while $RESTORE_STEP"; exit 130' INT
    trap 'RESTORE_CAUSE="ended while $RESTORE_STEP"; exit 143' TERM
    trap 'RESTORE_CAUSE="the terminal was closed while $RESTORE_STEP"; exit 129' HUP
    if [[ -n "$stopped" ]]; then
        echo "Stopping $(tr '\n' ' ' <<<"$stopped")..."
        # shellcheck disable=SC2086
        dc stop $stopped >/dev/null
    fi

    # 5. Load into a new database beside the live one, then swap the names.
    echo "Creating restore database $stage_db ..."
    if ! dc exec -T db psql -U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 \
            -c "CREATE DATABASE \"$stage_db\" OWNER \"$DB_USER\";" >/dev/null; then
        die "could not create the restore database $stage_db"
    fi

    RESTORE_STEP="loading the dump"
    echo "Loading the dump into $stage_db ..."
    if ! gzip -dc "$file" | dc exec -T db psql -U "$DB_USER" -d "$stage_db" \
            --quiet -v ON_ERROR_STOP=1 --single-transaction >/dev/null; then
        die "loading the dump failed"
    fi

    RESTORE_STEP="closing device visits and commands"
    echo "Closing device visits and commands in $stage_db ..."
    local close_sql="
DO \$device_reset\$
BEGIN
    IF to_regclass('device_visits') IS NOT NULL THEN
        EXECUTE 'UPDATE device_visits SET state = ''ended'', ended_why = ''restored'', ended_at = now() WHERE state IN (''asked'', ''open'')';
    END IF;
    IF to_regclass('device_runs') IS NOT NULL THEN
        EXECUTE 'UPDATE device_runs SET state = ''unknown'', reason = ''restarted'' WHERE state = ''running''';
    END IF;
END
\$device_reset\$;"
    if ! dc exec -T db psql -U "$DB_USER" -d "$stage_db" \
            --quiet -v ON_ERROR_STOP=1 --single-transaction -c "$close_sql" >/dev/null; then
        die "closing device visits and commands failed"
    fi

    RESTORE_STEP="swapping the databases"
    echo "Swapping the databases..."
    local swap_args=(-U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 --single-transaction)
    if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
        swap_args+=(-c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$DB_NAME' AND pid <> pg_backend_pid();")
        swap_args+=(-c "ALTER DATABASE \"$DB_NAME\" ALLOW_CONNECTIONS false;")
        swap_args+=(-c "ALTER DATABASE \"$DB_NAME\" RENAME TO \"$old_db\";")
    fi
    swap_args+=(-c "ALTER DATABASE \"$stage_db\" RENAME TO \"$DB_NAME\";")
    if [[ "$RESTORE_OLD_EXISTS" == 1 ]]; then
        swap_args+=(-c "ALTER DATABASE \"$old_db\" ALLOW_CONNECTIONS true;")
    fi
    if ! dc exec -T db psql "${swap_args[@]}" >/dev/null; then
        die "swapping the database names failed"
    fi
    echo "Database restored from: $file"

    # 6. ~/.mc.
    if [[ -f "$data" ]]; then
        echo "Restoring MC data to ~/.mc ..."
        RESTORE_MC_TOUCHED=1
        RESTORE_STEP="unpacking ~/.mc"
        # Modes come from the archive, not from this script's umask 077:
        # agents and other containers read shared files in ~/.mc.
        (umask 022; tar -xpzf "$data" -C "$HOME" \
            --exclude='.mc/backup-status' \
            --exclude='.mc/backup-status.tmp.*')
        echo "MC data restored from: $data"
    fi
    local env_changed=0 current_env=""
    if [[ "$restore_env" == 1 ]]; then
        [[ -f "$ENV_FILE" ]] && current_env="$(cat "$ENV_FILE")"
        if [[ "$new_env" != "$current_env" ]]; then
            local kept old_pw new_pw
            kept="$REPO_DIR/.env.backup-pre-restore-$(date +%Y-%m-%d_%H-%M-%S)"
            RESTORE_ENV_PRE_EXISTED=0; [[ -e "$ENV_FILE" ]] && RESTORE_ENV_PRE_EXISTED=1
            RESTORE_ENV_PRE_REGULAR=0; [[ -f "$ENV_FILE" ]] && RESTORE_ENV_PRE_REGULAR=1
            if [[ "$RESTORE_ENV_PRE_REGULAR" == 1 ]]; then
                cp -p -- "$ENV_FILE" "$kept"
                chmod 600 "$kept"
                RESTORE_ENV_KEPT="$kept"
            fi
            RESTORE_ENV_CHANGED=1
            RESTORE_STEP="putting .env and its password back"
            # Rewrite in place (same inode): containers bind-mount .env.
            printf '%s\n' "$new_env" > "$ENV_FILE"
            chmod 600 "$ENV_FILE"
            echo ".env restored from: $envf"
            [[ -f "$kept" ]] && echo "Previous .env kept in: $kept"
            # The database role keeps the password it was created with; make
            # it match the restored DB_PASSWORD so the backend can log in.
            old_pw="$(env_value DB_PASSWORD "$current_env")"
            new_pw="$(env_value DB_PASSWORD "$new_env")"
            if [[ -n "$new_pw" && "$new_pw" != "$old_pw" ]]; then
                RESTORE_OLD_PASSWORD="$old_pw"
                RESTORE_PASSWORD_CHANGED=1
                printf "ALTER ROLE %s PASSWORD '%s';\n" "$DB_USER" "${new_pw//\'/\'\'}" \
                    | dc exec -T db psql -U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 >/dev/null
                echo "Database password updated to the restored DB_PASSWORD."
            fi
            env_changed=1
        else
            echo ".env in the backup is the same as the current one — unchanged."
        fi
    fi
    if [[ "$env_changed" == 1 ]]; then
        RESTORE_ACTIVE=0
        trap - INT TERM HUP
        [[ -n "$safety_file" ]] && echo "Previous state kept in: $safety_file"
        restore_keep_old_note
        echo
        if [[ "${MC_RESTORE_FROM_UPDATE:-}" != 1 ]]; then
            echo "The running containers still carry the old .env values."
            echo "Start everything with the restored .env:  docker compose up -d"
        fi
        exit 0
    fi
    local services_started=0
    if [[ -n "$stopped" ]]; then
        echo "Starting $(tr '\n' ' ' <<<"$stopped")..."
        RESTORE_STEP="starting the services"
        # shellcheck disable=SC2086
        dc start $stopped >/dev/null
        services_started=1
    fi
    if [[ "$services_started" == 1 ]] && grep -qx -- backend <<<"$stopped"; then
        # From here on the new data is in use: whoever stops waiting gets the
        # same words as a backend that is not healthy, and nothing is undone.
        RESTORE_ACTIVE=0
        trap 'restore_healthy_fail_report; exit 130' INT
        trap 'restore_healthy_fail_report; exit 143' TERM
        trap 'restore_healthy_fail_report; exit 129' HUP
        if ! wait_for_backend_healthy; then
            trap - INT TERM HUP
            restore_healthy_fail_report
            exit 1
        fi
    fi
    RESTORE_ACTIVE=0
    trap - INT TERM HUP
    if [[ "$RESTORE_OLD_EXISTS" == 1 && -n "$old_db" ]]; then
        if [[ "$services_started" == 1 ]]; then
            echo "Removing the previous database $old_db (the services are healthy)..."
            if ! dc exec -T db psql -U "$DB_USER" -d postgres --quiet -v ON_ERROR_STOP=1 \
                    -c "DROP DATABASE IF EXISTS \"$old_db\" WITH (FORCE);" >/dev/null; then
                echo "NOTE: the previous database is still kept as $old_db; remove it with: $(db_drop_command "$old_db")" >&2
            fi
        else
            restore_keep_old_note
        fi
    fi
    [[ -n "$safety_file" ]] && echo "Previous state kept in: $safety_file"
    echo "Done."
}

case "${1:-}" in
    ""|backup) cmd_backup ;;
    preupdate) cmd_preupdate ;;
    list) shift; cmd_list "$@" ;;
    dir) printf '%s\n' "$BACKUP_DIR" ;;
    project) printf '%s\n' "$PROJECT_NAME" ;;
    restore) shift; cmd_restore "$@" ;;
    -h|--help|help) awk 'NR > 3 && /^#/ { sub(/^# ?/, ""); print; next } NR > 3 { exit }' "$0" ;;
    *) die "unknown command: $1 (use: backup, preupdate, list, dir, project, restore)" ;;
esac
