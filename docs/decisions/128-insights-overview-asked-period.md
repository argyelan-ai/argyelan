# ADR-128 — The Insights overview can answer for an asked period

**Status:** Accepted (extends ADR-126; the running-week answer stays unchanged)
**Date:** 2026-12-30
**Scope:** Backend/Services · Backend/API · Costs · Docs

## Context

The Insights page shows the running week in its head, sources, models,
services and paid money. A person will tap a day or a week, and the whole page
has to show the numbers of that period. The server has to answer that without
a second calculation beside ADR-126: the same one answer, the same measure,
the same sums.

## Decision

1. `GET /api/v1/intelligence/overview` takes `from` and `to`: calendar days in
   `tz`, both included, always together. Without both the running week stays as
   before. A missing partner, `from > to`, an invalid date, `to` after today or
   `from` before the first day of the `days` window is refused with 422.
   The spelling of a model name is chosen over the whole window in both
   cases, so a week and a day always name the same model alike; this is the
   one allowed difference to the answer before the period was added.

2. The answer carries one new field `period`: `{"from","to"}` as asked, or
   `null` without the parameters. A page tells an old server by the missing
   field.
3. For a period, `sources[]` (cloud and local, `sources[boxes].estimate`
   included), `models` (with `parts`), `services` and `paid_week_usd` (the name
   stays for the old page) speak of those days. `days`, `weeks`,
   `complete_since`, `box_models_known_since`, and each source's
   `measured_at` and `stale` stay untouched: they speak of now.
4. An empty period answers `models: []`, sources with 0 tokens and `null` list
   price, and `paid_week_usd` 0 where voice is measured, never null for an
   admin then.
5. The sums hold for every period: days in it = sources (with `services`) =
   models, cloud and local, tokens and list price. Seven single days add up to
   their week, per source and model. Box hours are always worked out over the
   same fixed range from the box's first reading, so a day's box numbers (the
   hour edge, a week's cache ratio) never depend on which period was asked.
6. A period answer costs no more database work than the running-week answer:
   the row query and box calculation keep the same window derived from
   `days`/`weeks`; only the in-memory booking is filtered to the period and
   the service query gets the same single shape with the period's bounds.
7. Role rules stay as ADR-126: a member who is no admin gets no paid money and
   no services kept from them today, for a period either; the admin switch
   "count everything on this machine" includes terminal rows and boxes for a
   period as for the week.

## Alternatives

- **A second endpoint per period.** Rejected: a second path for the same
  measure would drift apart.
- **Recompute the box hour edge only inside the asked period.** Rejected: a
  day's box number would change with the period asked and seven days would
  not add up to their week.
- **Change `paid_week_usd`'s name to `paid_usd`.** Rejected: the old page
  keeps reading the name; the field now carries the asked period's money.

## Changing it later (ADR-093)

The period is a query parameter of the existing overview endpoint; the page
picks it from its day and week taps. Removing it is dropping the two query
parameters and the `period` field.

## Consequences

- Without `from`/`to` the answer is today's answer plus `period: null`, except
  that a model name is now spelled by the most tokens over the whole window
  instead of the running week (proven against a recorded answer of the earlier
  code over the same data: only that spelling can differ).
- A period outside the `days` window or after today is a 422, not a silently
  clamped answer.
- No new endpoint, table or setting.

## References

- `backend/app/services/usage_overview.py`, `backend/app/routers/system.py`
- Tests: `backend/tests/test_usage_overview_period.py`
- ADR-125 (usage scope), ADR-126 (one answer for the page), ADR-127 (cost by
  kind of token)
