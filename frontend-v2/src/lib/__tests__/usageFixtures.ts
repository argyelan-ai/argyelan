// Made-up numbers for tests and screenshots — never real usage.
import type { DailyMetrics } from "../usage";

export function mkDaily(over: Partial<DailyMetrics> = {}): DailyMetrics {
  return {
    stale_cards: [{ id: "c1", title: "Card", status: "review", hours_still: 6.5 }, { id: "c2", title: "Card 2", status: "in_progress", hours_still: 5 }],
    reviews_to_lead_24h: 2,
    reviews_total_24h: 5,
    double_dispatch_24h: 0,
    healer_repeats_24h: 1,
    hand_status_changes_24h: 4,
    hand_status_changes_by_reason: {},
    usage_week: { week: "2026-W40", tokens: 1e6, list_usd: 120, local_share: 0.2 },
    computed_at: "2026-10-01T09:00:00Z",
    ...over,
  };
}
