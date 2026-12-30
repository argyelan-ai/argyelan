# ADR-126 — The Insights page reads one answer with one measure

**Status:** Accepted (page draft 2026-12-27; backend and page 2026-12-28; extended by ADR-128 for an asked period)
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
   `argyelan` (`chat` + `service`). Paid money and the service entries
   `voice`, `dictation`, `ollama_cloud` (which accounts are set up) are for an
   admin only: everyone else gets `paid_week_usd: null` and no such entry.
3. **One measure:** `tokens` are written (output) tokens everywhere.
   `list_usd` is the stored list price (input, cache, output): `null` when no
   row in it has a price, otherwise the sum of the priced ones. Paid money
   (`paid_usd`, `paid_week_usd`: the live voice) is never added to it.
4. **Boxes:** box counter minus every row that ran on that box (chat,
   terminal, service), per UTC hour, never below 0. Which box a row ran on is
   stored on the row when it is booked (`model_usage_events.box_host_id`,
   `usage_scope.place_boxes` after each harvest pass, `usage_scope.box_for`
   in the bench writers): only rows booked as local (locality `local`, or no
   locality and a local engine as provider), from the runtimes of that moment.
   The enabled runtimes decide; a model none of them serves falls back to the
   disabled ones. A model id, compared without case and `org/` prefix, served
   by exactly one box and by no cloud runtime places the row there. A model
   no runtime serves any more (the box changed recipes between the answer and
   the placement) goes to the one box whose ledger booked that model in the
   row's UTC hour; two such boxes, none. Local rows
   left without a box are counted in the log (no names), and so are rows of a
   model on a box whose provider is neither local nor a known cloud. Migration 0253 places
   the existing rows once by the same rule. A row without a box is never subtracted; the
   calculation reads only that column, so renaming, moving or deleting a
   runtime changes nothing in the past. **The hour edge, in one sentence:** an
   hour's own shortfall (its rows above its counter) is used once — first
   against the box-only tokens of the hour before, the rest against the next
   hour — and an inherited shortfall is never carried further. An hour the
   box counted only in part (it worked while the switch was off,
   `runtime_token_hours.uncounted`, or the hour of its first reading) keeps
   its rows from its own count, but its shortfall is dropped: that is the
   uncounted part, not an answer across the edge. Box traffic is
   listed under the model the box booked in that hour
   (`runtime_token_hours.model`: the engine's own metrics, else the slot
   runtime at that moment, read when booking; the past filled once from the
   chats on that box in the same hour, else the nearest within 12 h, else
   NULL — `model_source` says which; a model given as a file path keeps its
   last part). The rows on a box are taken first from the box's count of
   their own model in that hour, only the rest from the rest of the box.
   Fields: the whole prompt (box minus rows), its cached part capped by the
   prompt left, and the written tokens — no money without tokens. Its list
   price is `match_price` valid at that hour (also under the name without
   its `org/` prefix): (prompt − cached) × input + cached × cache read +
   written × output. An hour whose cache counter is 0 although prompts came
   takes the box's cache ratio of that UTC week, else of the nearest week
   with one; never one: no price. No model, or a price whose fields are all
   0, gives `null` for that part. `sources[boxes].estimate` (always present
   on `boxes`) is null, or `{inferred_usd, cache_guessed_usd,
   unpriced_tokens}`, all three set, for this week: the list price of parts
   with an inferred model, of parts with a guessed cache share (the two
   overlap, never added up), and the prompt and written tokens without a
   price. `box_models_known_since` (top level) is the first whole day on
   which every box hour has a model read when booking (engine or slot
   runtime); box amounts before it are estimated, and nothing is promised for
   the days after it — the page says "model known since", never "measured".
   Cache the rows report above the box's own count of their model is
   dropped, never taken from another model or hour. No path is ever shown as
   a model name: the answer keeps the last part, for box hours and chat rows,
   every role.
5. **The sums add up:** sources (`services` included) = days of this week =
   models, for cloud and local, tokens and list price, both scopes; the
   running week = those days. Proven with random data around midnight, the
   week change and both clock changes in Europe/Berlin, on SQLite and Postgres.
6. **Fresh or stale:** `measured_at` is the last successful reading, also one
   that found nothing new: `usage_reads` (migration 0253) for `chats` and
   `terminal`, written by `run_harvest` (a missing agent folder is no
   reading); the ledger state for the boxes. Both keep their last three
   intervals; the rhythm is their median, so one odd interval (a pause of
   hours, a quick extra pass) moves nothing (live 451–464 s for the harvest).
   `stale` = three passes of that rhythm missed. The terminal is judged by the
   chats' rhythm, or by the pass itself when no chats are read (same pass; its own intervals stretch over every time the
   switch was off); a box never faster than `runtime_token_flush_interval`.
   Without a known rhythm nothing is stale. Turning the switch on arms the
   terminal: it is not stale before its first due pass. Several boxes: the
   one read longest ago decides. A box whose host or every runtime is
   switched off is not stale; a reader behind the switch is not in the answer.
7. **`complete_since`** (machine only): the first full day after both the
   oldest terminal row and the first box reading — derived, never written in.
8. **Never in the answer:** a title, a folder, a session id or a source file.
9. **One spelling per model** in `models[]` (no case, no `org/` prefix; the
   spelling with the most tokens is shown). Rows dated after `now` are in no
   day and no week.

## Consequences

- At live size (282k rows) the answer takes about 0.15 s on a copy of the real
  numbers; the row query is one sequential scan grouped by hour (the window
  covers nearly every row, an index would not help).
- The page reads this answer and nothing else. The endpoints it replaced had
  no other reader and are gone: `intelligence/costs` (with its list of single
  sessions), `costs/by-day`, `by-week`, `by-model`, `by-task`, `timeseries`,
  `intelligence/reports`, `intelligence/insights` and the live voice's
  `usage/summary`. The analysis itself keeps running (reports as memory
  entries, alerts) without the Redis copy only the page read; the page view counts for the keep or
  remove verdicts (`usage/pages`, now admins only). Under
  `/api/v1/intelligence/` a member can read only the overview.
- Home's card (`GET /system/daily-metrics`) and the daily digest take their
  week from this answer, in the scope the reader may see
  (`usage_scope.scope_for`): before, the card gave every account the whole
  sum, the operator's terminal included.
- A time zone the server does not know (a browser can say "Etc/Unknown")
  counts in the server's own; the answer names the zone it used.
- The page's requests and these answers are recorded in one file
  (`frontend-v2/src/lib/__tests__/recorded/insights.json`), checked from both
  sides, so page and server cannot drift apart unseen.
- Box traffic before a box's first reading, and in hours the switch was off,
  is not known; such hours show no box traffic.
- **Half-hour zones:** days end at midnight to the hour. Rows and box hours
  are grouped by UTC hour (the box ledger books by the hour), so in a zone
  with a 30 or 45 minute offset (Kolkata, Kathmandu) the first 30 or 45
  minutes after midnight count to the day before. The sums still add up.
- A model served by two boxes, or also by a cloud runtime, gets no box: its
  rows are not subtracted, so if one of those boxes has a counter its box-only
  traffic is too high by them. Live on 2026-12-28: 0 such rows (32 706 rows
  placed, every local row).
- A week's own cache ratio counts even when it rests on a single tiny hour
  (100 prompt, 1 cached would price 100 Mio. prompt at 99 % fresh); it is
  marked as estimated. Live there is no such week.
- Rows above their own model's count on a box (1000 against 900) take the
  missing part from the box's other models in that hour, by the hour-edge
  rule.
- A model change without an engine restart books up to one flush interval
  (5 min) of the old model's growth under the new one; with a restart (the
  usual recipe switch) it is exact.
- Downgrading 0253 drops the model columns; upgrading again fills the past
  from the chats, so a model the engine had named comes back as
  `same_hour`/`near` (estimated), never the other way round.
- A price whose fields are all 0 (`Lokal …` rows in `model_prices`) is "no
  list price known": a local row stored at 0 and a box part at such a price
  show `null`, on the page "no price", never 0. This replaces the earlier
  decision "a stored local price of 0 stays 0" (confirmed 2026-12-28). A
  cloud row stored at 0 (a flat rate) still shows 0.
- Measured on a copy of the real rows (28.12.): the week of 21 December is
  25.0 USD local at list price (0.80 chats + 24.2 boxes at that time), all of
  the boxes' share with a model taken from the chats (the ledger did not book
  models before this change). With the omp cache read booked on the chat rows
  (split_omp_context), part of it moves from the boxes' share to the chats. The four UTC weeks from 30 November up to 27.12.
  16:00 come to 27.0 USD, as the hand count before the build (27.0 with the
  cache rule). The week of 19 October had no cache counter at all: with the
  ratio of the nearest week it is 8.1 USD, at the full input price it was 43.

## Way back

Remove the endpoint and the module; migration 0253 drops `usage_reads`,
`box_host_id`, the interval columns and the model columns of
`runtime_token_hours` (two models in one hour are summed back into one row). Nothing else reads them.
