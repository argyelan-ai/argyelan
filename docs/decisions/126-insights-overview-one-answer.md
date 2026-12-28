# ADR-126 — The Insights page reads one answer with one measure

**Status:** Accepted (page draft 2026-12-27; this is its backend, the page follows)
**Date:** 2026-12-28
**Scope:** Backend/Services · Backend/DB · Backend/API · Costs · Security

## Context

The Insights page read up to ten endpoints (`costs`, `costs/by-day`,
`costs/by-week`, `costs/by-model`, `costs/by-task`, `reports`, `insights`,
`usage/pages`, the live voice summary). They measured differently: the head
used written tokens, the heatmap input plus output, so the same day showed a
local share of 0.8 % in one place and 82.4 % in another. List price and paid
money stood side by side, a missing price read as 0, and a quiet reader looked
the same as a broken one. Every logged-in account could read the totals,
whoever's they were.

ADR-125 gave every row an `origin` and put the traffic outside Argyelan
behind an admin switch. The page needs one answer that respects that.

## Decision

1. **One endpoint:** `GET /api/v1/intelligence/overview?days&weeks&tz`
   (`services/usage_overview.py`) answers `days[]`, `weeks[]`, `sources[]`,
   `services[]`, `models[]`, `paid_week_usd` and `complete_since`; shapes in
   `frontend-v2/src/lib/insights.ts`. Days end at midnight in `tz`.
2. **Scope by role:** `machine` (rows with origin `terminal` and the boxes on
   top of `chat` and `service`) only for an admin while the usage-scope switch
   is on; every other account, and the admin with the switch off, gets
   `argyelan` (`chat` + `service`).
3. **One measure:** `tokens` are written (output) tokens everywhere.
   `list_usd` is the stored list price (input, cache, output): `null` when no
   row in it has a price, otherwise the sum of the priced ones. Paid money
   (`paid_usd`, `paid_week_usd`: the live voice) is never added to it.
4. **Boxes:** box counter minus every local row that ran on that box (chat,
   terminal, service), per UTC hour, never below 0. The runtimes table ties a
   model to its box; boxes serving the same model are one pool; a box without
   a counter is never subtracted from another. One hour of slack each way at
   the hour edge: a shortfall first takes back the hour before, then carries
   into the next one, never more than its own rows. The ledger knows no model:
   box traffic is listed as model `unknown`.
5. **The sums add up:** sources (`services` included) = days of this week =
   models, for cloud and local, tokens and list price, both scopes; the
   running week = those days. Proven with random data around midnight, the
   week change and both clock changes in Europe/Zurich, on SQLite and Postgres.
6. **Fresh or stale:** `measured_at` is the last successful reading, also one
   that found nothing new: `usage_reads` (migration 0253) for `chats` and
   `terminal`, written by `run_harvest`; the ledger state for the boxes.
   `stale` after three missed rounds (harvest 150 s, ledger
   `runtime_token_flush_interval`). A box whose host or every runtime is
   switched off is not stale; a reader behind the switch is not in the answer.
7. **`complete_since`** (machine only): the first full day after both the
   oldest terminal row and the first box reading — derived, never written in.
8. **Never in the answer:** a title, a folder, a session id or a source file.

## Consequences

- At live size (282k rows) the answer takes about 0.1 s on a copy of the real
  numbers; the row query is one sequential scan grouped by hour (the window
  covers nearly every row, an index would not help).
- The old endpoints stay until the new page is live; their readers are the
  current page (`insights/page.tsx`, `InsightsDetails.tsx`, `VoiceUsage.tsx`)
  and `playwright/readme-shots.mjs`. They still answer every account in full.
- Box traffic before a box's first reading, and in hours the switch was off,
  is not known; such hours show no box traffic.
- Rows priced 0 in `model_prices` (the own boxes today) show a list price of
  0, not `null`.

## Way back

Remove the endpoint and the module; migration 0253 drops `usage_reads`.
Nothing else reads either.
