# Backup & restore

Argyelan ships one backup script, `backup.sh`. It saves the things
that hold your state: the PostgreSQL database, the `~/.mc` data directory and
— encrypted, if you give it a passphrase — the `.env` file with the master
keys. It is a plain Bash script on purpose: it works when the app does not.

Read [what a backup does NOT contain](#what-a-backup-does-not-contain) before
you rely on it.

## Run one now

```bash
./backup.sh          # or: make backup
./backup.sh list     # what is there, newest first, each one checked
```

Each run writes up to **three** files into the backup folder:

| File | Contains |
|---|---|
| `mc_backup_<time>.sql.gz` | Full dump of the `mission_control` database (`pg_dump`, gzip) |
| `mc_data_<time>.tar.gz` | The `~/.mc` directory, without `node_modules`, `.venv`, `__pycache__`, `.git` |
| `mc_env_<time>.env.enc` | `.env`, encrypted with your passphrase (only when one is given) |

Every file is checked before it gets its final name: the dump must be a
complete `pg_dump` (header and completion marker), the archive must read to
the end. A run that fails leaves no file that looks like a finished backup,
and it ends with an error instead of "Done". Files are readable by you only
(`600`, folder `700`) — they contain agent tokens.

If the disk cannot hold another backup of the size of the last complete one
**and** still keep `MC_BACKUP_MIN_FREE_MB` free afterwards, the run stops
before it starts writing — also on the very first run, when there is no
earlier backup to measure. The database and data archive sizes of the last
complete backup are remembered in `~/.mc/backup-status`, so moving the large
data archive to another machine does not make the check forget it. A full
disk would stall Postgres and Docker, not only the backup.

**If you raised `MC_BACKUP_MIN_FREE_MB` because the check counted only the
small database dump after the data archive was moved away, lower it again.**
The check now remembers the full last complete backup size and would
otherwise refuse for ever. The default stays `5120`. If `~/.mc` became much
smaller and the remembered size blocks the backup, delete
`~/.mc/backup-status` and run again; the next successful backup remembers the
new size.

### Where backups go, and how many

| Setting | Default | Meaning |
|---|---|---|
| `MC_BACKUP_DIR` | `$HOME/mc-backups` | The backup folder. Outside the repo (a fresh clone must not delete your backups) and outside `~/.mc` (the data archive would contain the older backups — the script refuses such a folder). |
| `MC_BACKUP_KEEP` | `7` | How many daily backups are kept. Older ones are deleted after a successful run. |
| `MC_BACKUP_MIN_FREE_MB` | `5120` | Free space (MB) that must stay on the backup disk after a backup. The check remembers the last complete database + data archive size in `~/.mc/backup-status`; lower this again if you raised it while the data archive was missing. |
| `MC_INSTALL_DIR` | see below | The install folder (`docker-compose.yml`, `.env`). Rarely needed. |

Set them in `.env` or in the environment. `./backup.sh dir` prints the folder
in use. Each daily backup is roughly *database dump + compressed `~/.mc`* —
agent workspaces make `~/.mc` the big part. Check `./backup.sh list` once and
multiply by `MC_BACKUP_KEEP` before you pick a disk.

**Installed before this change?** Your older backups stay in `./backups` in
the repo. `list` and `restore` still read them. New backups go to
`MC_BACKUP_DIR`, and the old daily backups **count towards `MC_BACKUP_KEEP`**:
after each successful run, the oldest daily backups across both folders go
first, so the upgrade never doubles the disk use. Other files in `./backups`
(a log, `pre-restore` copies) are left alone. If you had a schedule, run
`make backup-schedule` once more so the log moves to the new folder too. Any
job of your own that copies backups elsewhere should read the folder from
`./backup.sh dir` instead of a fixed path.

If your disk is already tight, free space **before** the first new run (move
older `./backups` files elsewhere): the free-space check counts the reserve on
top of the size of the last backup.

**Which install is used.** The script works on the install in the working
directory when that folder holds `docker-compose.yml` and `backup.sh` (the
old behaviour — a schedule that runs a `backup.sh` from another copy keeps
working), otherwise on the folder the script lives in. `MC_INSTALL_DIR`
overrides both.

### Pre-update backups

Before an update switches versions, the update engine (`scripts/mc_update.py`,
[ADR-094](../../decisions/094-self-update-from-settings.md)) runs
`./backup.sh preupdate`. It writes a smaller set under its own prefix into the
same backup folder:

| File | Contains |
|---|---|
| `mc_backup_preupdate_<time>.sql.gz` | Full database dump |
| `mc_pins_preupdate_<time>.txt` | Plain text, no secrets: git tag and commit, schema version, `MC_CHANNEL`, `MC_IMAGE_TAG`, `MC_AGENT_IMAGE_TAG` — which code belongs to this database |
| `mc_env_preupdate_<time>.env.enc` | `.env`, encrypted — only with a passphrase (see below) |

There is no `~/.mc` archive in it: an update does not change `~/.mc`. These
sets are kept apart from the daily ones — `MC_BACKUP_KEEP` never removes them,
and they have their own rule: the newest **3**, none older than **14 days**
(an update can be undone for 14 days). `./backup.sh list` shows them; a plain
`./backup.sh restore` never picks one by itself.

If an update fails after the database was migrated, the engine restores its
own pre-update backup (`./backup.sh restore <file> --yes --no-safety-copy
--keep-env`) and then starts the previous version. `--keep-env` leaves `.env`
alone; the engine writes its own copy back. The engine stops the services
first, so the restore leaves its old-database copy in place: the engine
prints that kept-database line, shows the last error line on failure, and does
not print `up -d` advice (it starts the services itself).

### The `.env` and your passphrase

`.env` holds `SECRETS_ENCRYPTION_KEY`, `DB_PASSWORD` and `JWT_SECRET_KEY`.
Without it, a restore on another machine cannot read the stored API keys and
tokens. It is never stored in plain text — only encrypted with a passphrase
you choose:

| Where the passphrase comes from | When |
|---|---|
| `MC_BACKUP_PASSPHRASE` (environment) | first choice |
| `MC_BACKUP_PASSPHRASE_FILE` (environment or `.env`) — the first line of that file | for the daily schedule; make the file `chmod 600` |
| a prompt (asked twice) | when you run `./backup.sh` in a terminal; Enter = leave `.env` out |

With no passphrase the backup still runs, leaves `.env` out and says so.

**Keep the passphrase outside this machine** (a password manager). If the
machine is lost, the passphrase file is lost with it — and without the
passphrase the `.env` copy cannot be opened by anyone, including you.

The format is standard `openssl enc` (AES-256-CBC, PBKDF2 with 600 000
rounds, SHA-256). `openssl` ships with macOS, Linux distributions and
Raspberry Pi OS; nothing extra to install. To open a copy by hand:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -in mc_env_<time>.env.enc
```

The first line of the output is `MC-ENV-BACKUP v1`; the rest is the `.env`.

## What a backup does NOT contain

| Not covered | Why it matters | What to do |
|---|---|---|
| **`.env` without a passphrase** | See above — the stored secrets cannot be decrypted without `SECRETS_ENCRYPTION_KEY`. | Give a passphrase, or keep `.env` in a password manager yourself. |
| **Unpushed agent work** | `.git` folders inside `~/.mc` are left out. Agent workspaces come back as plain files: commits that were never pushed, branches and history are gone. | Treat GitHub (or your remote) as the home of agent work; push before a restore or a move. |
| **Qdrant** (`mc_qdrant_data` volume) | The vector index for semantic search is not in the dump. | Treat the index as lost after a restore or a move, or snapshot the volume yourself. |
| **Redis, Caddy, shared deliverables volumes** (`mc_redis_data`, `caddy_data`, `caddy_config`, `mc_shared_deliverables`) | Cache, queues, issued certificates. The database itself *is* covered via `pg_dump`; the `mc_postgres_data` volume is not copied as such. | Usually nothing; Caddy fetches certificates again. |
| **Files in the repo checkout** — `docker/docker-compose.agents.yml` (your agent fleet), `docker-compose.override.yml`, `caddy/Caddyfile.local`, `caddy/certs/` | Host-specific config lives next to the code, not in `~/.mc`. | Copy these by hand when you move (see below). |
| **Docker images** | Pulled again on the next start. | Nothing to do. |

## Devices a chat may use

This covers the `CHAT_DEVICES` feature. It is off by default: `CHAT_DEVICES`
is off and needs `PLACES_PER_CHAT` and `CHAT_CORE_MODE=on`. Settings › Devices
sets a PC up and takes it away. See
[Devices a chat may use](../concepts/devices-a-chat-may-use.md).

**What a backup holds.** The database dump (the whole `mission_control`
database) holds the device tables `device_access`,
`device_visits` and `device_runs` from migration 0255, together with MC's
private key for each device. The key is stored encrypted in the credentials
vault (`credentials.encrypted_data`, Fernet with `SECRETS_ENCRYPTION_KEY`);
`device_access.credential_id` points to its row. The `.env` copy in a backup
is encrypted with your passphrase; without it a restore
cannot decrypt those keys on another machine.

**Restore.** Before it swaps the database, `backup.sh` runs this in the
restored dump: every `device_visits` row in state `asked` or `open` becomes
`ended` with `ended_why = 'restored'` and `ended_at = now()`; every
`device_runs` row in state `running` becomes `unknown` with
`reason = 'restarted'`. It does this only when the device tables exist in that
dump (`to_regclass`). So no window or ask is open after a restore, and a
command that was running is `unknown` and never repeated
([chat-devices.md](../../specs/chat-devices.md), "What ends a running
command"). What you changed after the backup is undone as well: a device you
locked or removed since is unlocked or listed again. No chat gets in without a
new yes.

**Going back to a version without devices.** `alembic downgrade` refuses while
a device has access, because MC would forget where its keys are; its downgrade
drops the three device tables and their records. The app's own way back does
not ask: it restores the backup from before the update, and every access made
since is lost without a word. MC's private keys go with it, so the key line
left on a device opens nothing for MC any more. A later backup that somebody
kept still holds the key, encrypted. The account and the line stay on the
device until somebody removes them there. So remove the devices first.

## Schedule it (daily 03:00)

```bash
make backup-schedule                    # → ./scripts/schedule-backup.sh
./scripts/schedule-backup.sh --remove   # uninstall
```

| OS | Mechanism | Where |
|---|---|---|
| macOS | launchd agent, 03:00 | `~/Library/LaunchAgents/com.mc.backup.plist` |
| Linux | crontab line `0 3 * * *`, tagged `# mission-control-backup` | your user crontab |
| anything else | unsupported — the script exits 1 | schedule `backup.sh` yourself |

The log is `backup.log` in the backup folder. A scheduled run has no
terminal, so it cannot ask for a passphrase: set `MC_BACKUP_PASSPHRASE_FILE`
in `.env` if the schedule should include `.env`. A failed run also writes its
outcome and a short reason code to `~/.mc/backup-status`; the watchdog reports
each failed attempt once through the existing alert channel, and says
nothing when that file is missing or damaged.

```bash
launchctl list | grep com.mc.backup                # macOS
crontab -l | grep mission-control-backup           # Linux
tail -20 "$(./backup.sh dir)/backup.log"           # did the last run succeed?
./backup.sh list --full                            # also reads every data archive (slow)
```

## Restore

```bash
./backup.sh restore                         # newest backup that passes the check
./backup.sh restore ~/mc-backups/mc_backup_2026-07-30_03-00-01.sql.gz
./backup.sh restore --yes                   # no question (for scripts)
```

What it does, in this order — **your data is not touched before step 6**:

1. **Check.** Picks the newest backup whose dump *and* data archive pass the
   check (damaged ones are skipped and named), or checks the file you gave
   (damaged → it stops: "nothing changed"). The last line of the dump is
   checked before anything else. If the backup has an encrypted `.env` and
   you give the passphrase, it is decrypted now — a wrong passphrase stops
   here too.
2. **Ask.** Shows what will be restored and asks once (`--yes` skips this).
3. **Preflight, before any service is stopped.** Asks the database for its
   state, names leftovers of earlier runs (with size and `DROP DATABASE`
   command — they are never deleted by the script), and requires **2 × the
   larger of the live database and the unpacked dump, plus 1 GB** free where
   both the data directory and `pg_wal` are. The script refuses to go on if
   the space cannot be read or is not enough.
   The dump is text and holds no indexes: a database with very large indexes
   can need more than that.
4. **Safety copy.** Saves the current state as
   `mc_backup_pre-restore_<time>` (+ data, + `.env` if a passphrase is given)
   in the backup folder. The last 3 are kept; the daily rotation never
   touches them. Skip only when this copy itself cannot be made:
   `--no-safety-copy`.
5. **Stop** `backend` and `mc-worker`, so nothing writes during the restore.
   The `db` container keeps running.
6. **New database beside the old one.** Creates
   `mission_control_restore_<time>_<pid>` owned by `mc` and loads the dump
   into it in one transaction. The live `mission_control` database is not
   touched while this runs.
7. **Swap.** Renames the old database aside
   (`mission_control_old_<time>_<pid>`) and the new one to
   `mission_control` in one transaction. Open connections to the old name
   are closed first; the services are already stopped.
8. **`~/.mc`:** extracts the data archive over `$HOME`. It overwrites files
   from the archive; files created since the backup stay (not a clean slate).
   File modes come from the archive, so files other containers read stay
   readable for them.
9. **`.env`** (only with the passphrase): the current one is kept as
   `.env.backup-pre-restore-<time>`, the restored one is written in place,
   and the database password is set to the restored `DB_PASSWORD`.
10. **Start** the services again and wait for the backend to become healthy
    (bounded; without a health check it must stay running for 10 s). Only
    then does the script announce and drop its own old database. If it does
    not become healthy, the old database is kept (not swapped back, because
    the backend may be migrating) and the script says so. If `.env` was
    replaced, the script does not start them itself; it prints
    `docker compose up -d`, because running containers still carry the old
    values, and keeps the old database named until you have started them.

`--keep-env` skips step 9: the current `.env` stays as it is, whatever the
backup holds.

If a step after 5 fails, the script stops with the services stopped on
purpose and asks the database whether the swap happened. After waiting for
a running swap to finish, the answer is used: before the swap the old
database is live; after it the swap names are put back (after the kept
`.env` and old password are put back, if this run changed them). `~/.mc`
cannot be put back automatically; the script prints the command that
restores it from the safety copy, or says there is no safety copy. The last
error line is always the reason and state; if the database cannot be asked,
the script says the state is unknown, names the databases, and prints a
command that shows which is which.

The failed restore copy is kept as a named `mission_control_restore_…`
database with its size and `DROP DATABASE` command. Leftovers of earlier
runs (exact names `mission_control_restore_<time>_<pid>` or
`mission_control_old_<time>_<pid>`) are only named, never deleted; an
`_old_` one may hold the only copy of the old data. The script deletes by
itself only its own old database after a healthy restore. Every command it
prints is safe to paste into a shell.

The `db` container must be running — the script uses `docker compose exec db`.
Backups made by older versions of the script are the same plain `pg_dump`
format (no `--clean`) and still load into the empty new database.

Notes:

- Schema version: the restored database is at the dump's migration state. A
  newer backend upgrades it on start; migrations are forward-only, so take a
  backup *before* every update ([Updating](updating.md)).

## Move to another machine

1. **Old machine:** push agent work that matters (unpushed commits are not in
   the backup). Then run a backup with a passphrase:
   `MC_BACKUP_PASSPHRASE='…' ./backup.sh` — or type it when asked.
2. Check it: `./backup.sh list --full` — the newest line must say `ok` twice.
3. Copy the backup folder (all three files of that time) to the new machine,
   plus the repo files the backup does not hold: `docker/docker-compose.agents.yml`
   and, if you have them, `docker-compose.override.yml`, `caddy/Caddyfile.local`,
   `caddy/certs/`.
4. **New machine:** install Argyelan with the one-liner from the
   [README](../../../README.md#install) — at the **same version** as the old
   machine or newer (`… | bash -s -- --version vX.Y.Z` pins it; the old
   version is `MC_IMAGE_TAG` in its `.env`). Wait until it is up.
5. Put the copied repo files from step 3 back into the new checkout.
6. Restore: `./backup.sh restore /path/to/mc_backup_<time>.sql.gz` and give
   the passphrase. The `.env` of the fresh install is kept as
   `.env.backup-pre-restore-<time>`.
7. Check host-specific values in the restored `.env` (addresses, ports,
   `MC_BACKUP_DIR`), then `docker compose up -d`.
8. Log in with your **old** account. Check that an agent answers and that
   **Settings → API Keys** shows your keys.
9. Agent workspaces: clone again from your remote what was not pushed before.

Without the `.env` (no passphrase): the restore works, but stored secrets
cannot be decrypted — enter provider keys again under **Settings → API Keys**.

## Uninstall

Take a last backup first if you may want the data again. Then, in the repo
folder:

1. `./scripts/schedule-backup.sh --remove` — the daily backup.
2. `make bridge-uninstall` — the host helper service (`cli-bridge`, launchd
   on macOS / systemd user unit on Linux), if you installed it.
3. Stop agent containers: `docker ps --filter name=mc-agent- -q | xargs -r docker rm -f`.
4. `docker compose down -v` — stops the stack and **deletes its volumes**
   (database, Qdrant, Redis, Caddy). Without `-v` the data stays on disk.
5. `rm -rf ~/.mc` — agent configs, vault, skills, workspaces.
6. Delete the repo folder, and the backup folder (`./backup.sh dir` shows it)
   once you are sure you do not need it.
7. Optional: remove the images — `docker image ls | grep mc-` and
   `docker image rm …`.
