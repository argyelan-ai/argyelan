/**
 * E0 measuring layer in MC (ROADMAP E0): the daily metrics digest (M1–M5)
 * on Home. Backend: /api/v1/system/daily-metrics. The Insights page has its
 * own shapes (lib/insights.ts). Pure helpers here, so the cards stay thin.
 */

/** The running week of the Insights answer, in the scope this account may see. */
export interface DailyUsageWeek {
  week: string;
  tokens: number;
  list_usd: number | null; // null: none of it has a price
  local_share: number | null;
}

export interface DailyMetrics {
  stale_cards: { id: string; title: string; status: string; hours_still: number }[];
  reviews_to_lead_24h: number;
  reviews_total_24h: number;
  double_dispatch_24h: number;
  healer_repeats_24h: number;
  hand_status_changes_24h: number;
  hand_status_changes_by_reason: Record<string, number>;
  usage_week: DailyUsageWeek | { error: true } | null;
  computed_at: string;
}

/** "2026-W39" → 39. */
export function weekNumber(week: string): number {
  return Number(week.split("-W")[1]);
}

/** The usage-week part of the digest, or null when there is none (no rows yet, or the query failed). */
export function usageWeekOf(m: DailyMetrics | undefined): DailyUsageWeek | null {
  const u = m?.usage_week;
  return u && !("error" in u) ? u : null;
}

/** Share 0..1 as a percent with one decimal ("4.9 %" / "4,9 %"); null → null (K3: leave it out). */
export function formatShare(share: number | null | undefined, locale: string): string | null {
  if (share === null || share === undefined) return null;
  return new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1, minimumFractionDigits: share > 0 && share < 0.1 ? 1 : 0 }).format(share);
}
