# ADR-125 — The usage count reads only Argyelan, unless an admin switches on the whole machine

**Status:** Accepted (operator decision 2026-12-27: whoever downloads Argyelan sees only Argyelan's traffic; everything else only when switched on)
**Date:** 2026-12-28
**Scope:** Backend/Services · Backend/DB · Backend/API · Costs · Security

## Context

The token harvester and the box token ledger also counted traffic that did
not come from Argyelan:

- the host's Claude Code transcripts (`~/.claude/projects`, an opt-in mount):
  the lead's folder, and every other session whose folder or branch looked
  like Argyelan work (`_should_attribute_boss_path`); other lines were
  skipped line by line, so one session was often counted in part;
- Grok's log and the Hermes ledger, in full, whenever mounted;
- the boxes' own counters (`runtime_token_hours`): every request a box served,
  whoever sent it.

A fresh install mounts none of the host folders, but the box ledger booked as
soon as a box was configured. And where the folders were mounted, rows kept
the full path of the transcript (`source_file`, the harvest state) and the
plain session id: a folder name is not a number.

`_should_attribute_boss_path` is also the gate that decides which lines of the
lead's transcript the lead chat may show (`transcript_chat.transcript_allowed`).
Loosening it to count more would open chat content.

## Decision

1. **One switch, off by default:** "count everything on this machine"
   (`app_settings` key `usage_count_machine`), read and set only by an admin
   through `GET`/`PUT /api/v1/intelligence/usage-scope` (403 for every other
   role). The answer also lists `readers[]` (`claude`, `grok`, `hermes`,
   `boxes`) with `readable=false` when the source is not mounted or no box is
   configured, so a switch that is on never counts nothing silently.
2. **Off:** only Argyelan's own traffic is read — agent and chat folders, head
   runs, Argyelan's own service rows. The host's Claude Code transcripts,
   Grok's log and the Hermes ledger are not opened at all; the box ledger
   books no hours (a known box only moves its stored counters forward, a box
   never seen is not recorded). A chat with its own place (ADR-121) is
   Argyelan's own chat: the omp sessions directly in
   `~/.mc/places/<place id>/omp/<cwd>/` (and a helper's one level deeper) are
   read as `chat` rows (harness `omp`, the chat's agent when it has one) and,
   where a local box served the model, taken from that box's count as ADR-126
   decides.
3. **On:** those sources are read in full (no per-line filter any more) and
   the box ledger books. Only numbers are stored. Switching on also reads
   what is already on disk and was not read before: lines written while the
   switch was off, files never read, and (with no stored offset) old files
   from their start. The admin backfill button
   (`POST /api/v1/admin/usage/backfill-attribution`) never resets the offsets
   of these sources; re-reading their past is the guarded re-read's job.
4. **Off again:** reading stops; what was counted stays in the table. Which
   rows a view shows for the current scope is the view's job (Insights).
5. **Where a row came from is decided when it is booked:**
   `model_usage_events.origin` — `chat` (Argyelan's chats, agents, head
   runs), `terminal` (sessions on this machine outside Argyelan), `service`
   (Argyelan's own service calls), `box` (reserved for box traffic outside
   Argyelan; nothing writes it yet). Migration 0252 places existing rows from
   what the harvester knew (harness, the `.claude/projects/` folder, the bench
   marker) and leaves paths as they are.
6. **No names from outside Argyelan:** a `terminal` row stores
   `terminal:<HMAC>` instead of its file path, an HMAC instead of its session
   id, and line keys that carry a session id or file name (Grok, Hermes,
   omp lines) as an HMAC too
   (`usage_scope.file_key`, `session_key`, `line_key`; key: the installation's
   server secret, `browser_access.server_key`). The harvest state uses the
   same key; a state row still keyed by a plain path is moved to the key with
   its offset, so switching on continues where reading stopped and never
   re-reads the past by accident. Log lines of these sources carry no path.
7. **`_should_attribute_boss_path` stays word for word** (pinned by a test);
   only the harvester stopped calling it.

## Alternatives

- **Keep the per-line filter for "MC-looking" terminal lines by default.**
  Rejected: it is not Argyelan's traffic either, it splits sessions, and it
  reads the operator's transcripts on an install that never asked for it.
- **Measure box traffic outside Argyelan now** (box minus Argyelan per hour as
  rows). Rejected for this step: the subtraction belongs to the one overview
  calculation; here the ledger is only gated, and `box` is reserved.
- **A plain hash of the path.** Rejected: folder names can be guessed and
  hashed; only a keyed hash hides them.
- **Rewrite the stored paths of old rows in this migration.** Rejected: old
  `host` rows must be classified first; that is the guarded re-read of the
  past, with a backup and a table per week.

## Changing it later (ADR-093)

The switch is one admin setting (`/api/v1/intelligence/usage-scope`); its
place on the Insights page, with one sentence of what is then read, comes
with the page rebuild. A further outside source is one entry in
`token_harvester.outside_source_paths` and `usage_scope.readers`, read behind
the same switch.

## Consequences

- An install that counted host sessions before stops counting them until an
  admin switches on; the box card shows no new hours meanwhile.
- With the switch on, sessions are counted whole, also lines that do not look
  like Argyelan work.
- If the server secret changes, every key changes and outside files are read
  again from the start, also lines never counted before. Claude Code rows
  still count once (the answer key `message_id` is not hashed); Grok,
  Hermes and omp rows from outside Argyelan are booked a second time, since
  their only key is the hashed line key. Proposal, not built: keep a short key id with each hashed value,
  or dedupe Grok/Hermes on (source, timestamp, tokens), so a new secret does
  not double them.
- **Way back to older code** (before this ADR) after the switch was on: the
  old code books Grok, Hermes and omp lines under their plain line keys and
  does not know the hashed ones, so delete the `terminal` rows whose
  `message_uuid` starts with `terminal:` (Grok, Hermes, omp) booked since
  switch-on first, or they count twice. Claude Code rows are safe. Back up
  the table before deleting: the old code reads Hermes only 30 days back and
  Grok only as far as its log still reaches, so older deleted rows do not
  come back. Then
  downgrade 0252.
- Host agents (a lead or other agent that runs as a host Claude Code, Grok or
  Hermes session) are Argyelan's own work, but their transcripts lie in the
  host folders: while the switch is off they count 0. A group chat's spending
  limit and the loop limit read the same table and do not see them either.
  Decided: they stay behind the switch (operator lead, 2026-12-28).
- Box: when the switch goes on, up to one flush interval
  (`runtime_token_flush_interval`, 300 s) of traffic from the off period is
  booked with the first hour. A box that restarted while off books only its
  growth after the last reading taken while off; only a box that was never
  read during the whole off period books its whole counter since the restart.
- `task_id` of terminal rows is still resolved as before (dispatch marker,
  workspace) — it names an Argyelan task, not an outside folder.

## References

- `backend/app/services/usage_scope.py`, `backend/app/services/token_harvester.py`
  (`run_harvest`, `_harvest_state`), `backend/app/services/runtime_token_ledger.py`
  (`book_counters(book_hours=)`), `backend/app/routers/system.py` (usage-scope),
  migration `0252_usage_origin`
- Tests: `backend/tests/test_usage_scope.py`, `backend/tests/test_migration_0252_usage_origin.py`
- ADR-123 (each answer counts once), ADR-073 (lead chat content gate)
