# ADR-123 — Each answer counts once in the usage table

**Status:** Accepted (operator yes 2026-12-27 to removing the surplus rows and recomputing their cost, after a backup and a table per week)
**Date:** 2026-12-27
**Scope:** Backend/DB · Backend/Services · Costs

## Context

Claude Code writes one answer of the API as several transcript lines, one per
content block. Each line has its own `uuid` and carries the usage of the whole
answer. The token harvester booked one row per `uuid`, so most answers counted
two or three times.

The code forbade the obvious key: "message.id has 1042+ collisions, never
dedupe on that". Measured on every transcript at hand (2,927 files, 318,272
lines with usage, 159,687 answers): no `message.id` appears in two sessions or
with two models, and none is empty. What looked like collisions were the lines
of one answer, and copies of lines in the file of a resumed session or a
subagent. Those copies are the same call, not new usage.

Two pricing faults added to it. New models fell to the row of the model before
them (Opus 5.6 was priced as Opus 5), and the `*` row at 0 USD counted as a
price, so a model without a price never showed as one.

## Decision

1. **One row per answer.** The key is `message.id` plus `requestId`; some
   providers behind Claude Code send no `requestId`, then `message.id` alone.
   It is stored in `model_usage_events.message_id`, unique across all files
   and sources. Lines without a `message.id` and all other sources keep their
   own key in `message_uuid`.
2. **The line with the highest output counts**, on a tie the last one. All
   numbers come from that one line. Early lines can carry an unfinished output
   count, and one provider changes the input too. When a better line arrives
   later, in another file or in another run, the row is raised.
3. **Old rows are cleaned by a script**, not by the migration:
   `scripts/count_answers_once.py`, a dry run unless told otherwise. With a
   transcript the answer key decides. Without one, rows of the same file and
   model with the same input and cache numbers, each at most 600 s after the
   one before, are one answer (checked against 195,332 rows whose transcript
   exists: 1 of 105,445 answers merged wrongly, 1.2 % left double, nearly all
   of them from one provider that changes the input; cost off by 0.01 %). Rows without any
   input and cache tokens are left alone: equal zeros prove nothing.
4. **Removed rows are kept** in `model_usage_events_removed`. The harvester
   never books a `uuid` that stands there, so reading an old file again adds
   nothing. The migration's way back restores the rows, but not the amounts
   from before the recompute: those come only from the database backup.
5. **`*` at 0 USD is not a price.** The cost is NULL and the model shows under
   "unmatched". Models that are free on purpose have their own row at 0.

## Alternatives

- **Dedupe when reading (in the queries).** Rejected: every reader (Insights,
  budgets, task cost, bench) would have to repeat it.
- **First or last line of the answer.** Rejected: the first can be unfinished,
  and in 4 of 114,928 groups the last by time was not the highest.
- **Delete in the migration.** Rejected: it needs the transcripts, a look at
  the table first, and must be able to stop half way.

## Changing it later (ADR-093)

Prices are changed in Settings → Costs, where unmatched models are listed.
The key is a property of the transcript format, not a setting.

## Consequences

- Token and cost figures before the cleanup are about twice too high; figures
  noted down earlier (`docs/metrics/2026-09-baseline.md`) are not comparable.
- A new minor version of a Claude model still falls to the row of its family
  until it gets its own (`claude-opus-5*` also matches a future Opus 5.7).
- Cache writes are priced as 5-minute writes; 1-hour writes cost more
  (2x instead of 1.25x the input price) and are not told apart.
- Haiku 5.5 is priced with its lower tier (prompts up to 100,000 tokens).
- The two points above ended with [ADR-127](127-cost-split-by-kind.md) (2026-12-29).

## References

- `backend/app/services/token_harvester.py` (`message_key`, `_book_answers`),
  `backend/app/services/usage_count_once.py`, migration 0250
- Prices: https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-27
