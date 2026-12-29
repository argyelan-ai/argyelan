# ADR-127 — Every answer stores what it cost by kind of token

**Status:** Accepted (page draft confirmed by the operator 2026-12-29)
**Date:** 2026-12-29
**Scope:** Backend/DB · Backend/Services · Backend/API · Costs

## Context

A row of `model_usage_events` held one amount, `cost_usd`. Nobody could see
what a week was made of, although providers price five kinds of tokens apart:
written, read fresh, read from the cache, written to the cache for 5 minutes
and for 1 hour. Two prices were missing, so the amounts were also too low
(ADR-123, Consequences): cache writes for 1 hour (2x the input price, booked
at 1.25x) and Haiku 5.5 for prompts over 100,000 tokens (5x).

Multiplying the tokens of a week with a price when the page asks would give a
split that does not match the stored sum as soon as a price changes.

## Decision

1. **The split is stored with the cost.** `cost_fresh_usd`,
   `cost_cache_read_usd`, `cost_cache_write_5m_usd`, `cost_cache_write_1h_usd`
   stand next to `cost_usd`; the written answer is `cost_usd` minus these
   four, so the kinds always add up. All `NULL`: the split is not known. The
   page adds up, it never prices.
2. **One function gives both** (`token_harvester.cost_columns`). Every place
   that writes a cost uses it: a new row, a raised row, omp and its
   correction, Grok, Hermes, both bench writers, the recompute. A test searches the code for a
   place that writes `cost_usd` alone. Without a price all five are `NULL`;
   an old amount the recompute leaves standing loses its split.
3. **`cache_write_1h_tokens`** is the part of `cache_write_tokens` (still the
   sum) kept for 1 hour. `NULL` = the source did not say (rows before this
   change, every source but Claude Code transcripts), `0` = known to be none.
   A line with a senseless number still counts; the number is 0, or cut to
   the sum.
4. **Two price fields.** `cache_write_1h_per_mtok` (`NULL` = the same as
   `cache_write_per_mtok`) and `prompt_over_tokens`: the row holds for
   requests that read more than this (fresh + cache read + cache written).
   Order: priority, `valid_from`, then the higher `prompt_over_tokens`; so a
   newer row for every size ends an older one for long prompts. Where no
   single request is known (boxes per hour, a Hermes session, the list of
   unmatched models, a bench quote) the price for every size counts.
5. **Rows booked before** get their split from the harvester, a bounded piece
   per pass, newest first (`services/usage_cost_parts.py`), and only when the
   kinds at the prices of now add up to the booked `cost_usd` (relative
   1e-6). `cost_usd` never changes; what does not add up stays unknown. Long
   Haiku prompts booked at the lower price are split at that lower price: the
   split describes the booked amount.
6. **`models[].parts`** in the Insights overview (ADR-126): one entry per kind
   that occurred, `{kind, tokens, usd_per_million, list_usd}`, adding up to
   `list_usd` to the last digit (the rest of the rounding goes to the largest). `usd_per_million` is
   the price when all rows paid the same, otherwise `null`, never an average.
   `parts` is left out when one priced row has no split, or a box never
   had a cache counter; without a price the tokens stand there and the money is `null`.
   For a box the three counted fields are the kinds; its subtraction is unchanged.

## Alternatives

- **Price the tokens when the page asks.** Rejected: a second calculation
  that disagrees with the stored sum after every price change.
- **A table with one row per kind.** Rejected: five times the rows for
  numbers that are always written and read together.
- **Recompute all rows in the migration.** Rejected: it changes past amounts
  unseen, and the 1-hour tokens of old rows are not in the database.

## Changing it later (ADR-093)

Prices, including both new fields, are rows of `model_prices`
(`/api/v1/model-prices`). A price change for the past needs the recompute
(`POST /api/v1/model-prices/recompute`), which writes cost and split.

## Consequences

- Amounts from now on are higher where the 1-hour cache is used; amounts of
  rows already booked stay until they are read again or recomputed. A
  recompute prices long Haiku prompts at the higher price.
- Old rows whose price was edited since show no split, and hide it for their
  model in that week.
- `model_usage_events_removed` has the same columns; its old rows stay
  without a split, nothing shows them.
- Not covered: fast mode, batch discount, data residency (none of it seen in
  the transcripts).

## Way back

Downgrade 0254: the columns go, and with them every price row for long
prompts, which older code would take for all sizes. `cost_usd` stays as booked.

## References

- `backend/app/services/token_harvester.py` (`cost_columns`, `match_price`),
  `backend/app/services/usage_cost_parts.py`, `backend/app/services/usage_overview.py`
- Tests: `backend/tests/test_cost_by_kind.py`, `backend/tests/test_cost_by_kind_postgres.py`
- ADR-123 (each answer counts once), ADR-126 (one answer for the page)
- Prices: https://platform.claude.com/docs/en/about-claude/pricing.md, read 2026-12-29
