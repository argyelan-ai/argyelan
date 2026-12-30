"use client";

/**
 * Insights → what is picked on the page. One state for every block: a click on
 * a day or a week filters all the others, a second click takes it back. It
 * lives in the address (`?day=2026-12-24`, `?week=2026-12-14`), so a reload
 * keeps it and coming back from another page finds it. It adds no step to the
 * history: a filter is not a page, Back leaves Insights as before.
 *
 * Another filter (a model, a source) is one more field here and one more word
 * in the address; the blocks only read the filter and never each other.
 */

import { useCallback, useMemo, useSyncExternalStore } from "react";
import { samePeriod, type Period } from "@/lib/insights";

export interface InsightsFilter {
  period: Period | null;
}

const CHANGED = "insights:filter";
const DATE = /^\d{4}-\d{2}-\d{2}$/;

export function readFilter(search: string): InsightsFilter {
  const params = new URLSearchParams(search);
  for (const kind of ["day", "week"] as const) {
    const date = params.get(kind);
    if (date && DATE.test(date) && !Number.isNaN(Date.parse(`${date}T00:00:00Z`))) return { period: { kind, date } };
  }
  return { period: null };
}

function subscribe(changed: () => void) {
  window.addEventListener("popstate", changed);
  window.addEventListener(CHANGED, changed);
  return () => {
    window.removeEventListener("popstate", changed);
    window.removeEventListener(CHANGED, changed);
  };
}

export function useInsightsFilter() {
  const search = useSyncExternalStore(subscribe, () => window.location.search, () => "");
  const filter = useMemo(() => readFilter(search), [search]);

  const pick = useCallback((period: Period | null) => {
    const now = readFilter(window.location.search).period;
    if (samePeriod(now, period)) return;
    const { pathname } = window.location;
    window.history.replaceState(null, "", period ? `${pathname}?${period.kind}=${period.date}` : pathname);
    window.dispatchEvent(new Event(CHANGED));
  }, []);

  /** Pick, or take back what is already picked. */
  const toggle = useCallback((period: Period) => pick(samePeriod(readFilter(window.location.search).period, period) ? null : period), [pick]);

  return { filter, pick, toggle };
}
