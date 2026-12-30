// Made-up numbers for tests and screenshots — never real usage.
import type { OverviewDay, OverviewModel, PartKind, UsageOverview, UsagePair, UsageSlice } from "../insights";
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

/** Millions of tokens and price per million, by kind. */
type Priced = Partial<Record<PartKind, [millions: number, usdPerMillion: number | null]>>;

/** A model whose amounts are its tokens times its prices. */
export function mkModel(model: string, where: "cloud" | "local", kinds: Priced): OverviewModel {
  const parts = (Object.entries(kinds) as [PartKind, [number, number | null]][]).map(([kind, [millions, usd]]) => ({
    kind,
    tokens: Math.round(millions * 1e6),
    usd_per_million: usd,
    list_usd: usd === null ? null : millions * usd,
  }));
  const known = parts.filter((p) => p.list_usd !== null);
  return {
    model,
    name: null,
    where,
    tokens: parts.find((p) => p.kind === "answer")?.tokens ?? 0,
    list_usd: known.length ? known.reduce((a, p) => a + (p.list_usd ?? 0), 0) : null,
    parts,
  };
}

const MODELS = [
  mkModel("claude-opus-5-6", "cloud", { answer: [10, 20], fresh: [1, 4], cache_read: [1_600, 0.2], cache_write_1h: [50, 8], cache_write_5m: [60, 5] }),
  mkModel("DeepSeek-V4.1-Flash", "local", { answer: [5.2, 0.28], fresh: [22, 0.14], cache_read: [620, 0.014] }),
  mkModel("claude-sonnet-5-5", "cloud", { answer: [4, 10], fresh: [0.8, 2], cache_read: [700, 0.2], cache_write_5m: [56, 2.5] }),
  mkModel("claude-haiku-5-5", "cloud", { answer: [1.1, 5], fresh: [0.2, 1], cache_read: [90, 0.1], cache_write_5m: [8, 1.25] }),
  mkModel("new-model-without-price", "cloud", { answer: [0.34, null], fresh: [2.1, null], cache_read: [18, null] }),
  mkModel("unknown", "local", { answer: [0.2, null], fresh: [3, null] }),
];

function total(models: OverviewModel[], where: "cloud" | "local"): UsageSlice {
  const mine = models.filter((m) => m.where === where);
  const priced = mine.filter((m) => m.list_usd !== null);
  return { tokens: mine.reduce((a, m) => a + m.tokens, 0), list_usd: priced.length ? priced.reduce((a, m) => a + (m.list_usd ?? 0), 0) : null };
}
const scale = (s: UsageSlice, by: number): UsageSlice => ({ tokens: Math.round(s.tokens * by), list_usd: s.list_usd === null ? null : s.list_usd * by });

/**
 * A whole answer for Insights in which every sum agrees: the days of the week
 * from Monday 2026-12-21, the sources and the models add up to the same number.
 */
export function mkOverview(models: OverviewModel[] = MODELS): UsageOverview {
  const week: UsagePair = { cloud: total(models, "cloud"), local: total(models, "local") };
  const none: UsageSlice = { tokens: 0, list_usd: null };
  const at = "2026-12-27T18:00:00Z";
  const shares = [0.19, 0.17, 0.2, 0.08, 0.06, 0.14, 0.16]; // Monday to Sunday, together 1
  const growth = [0.3, 0.42, 0.38, 0.55, 0.61, 0.5, 0.72, 0.66, 0.8, 0.74, 0.88, 1];
  const monday = Date.UTC(2026, 11, 21);
  const date = (ms: number) => new Date(ms).toISOString().slice(0, 10);
  const days: OverviewDay[] = Array.from({ length: 371 }, (_, i) => {
    const back = 370 - i;
    const w = 11 - Math.floor(back / 7);
    const by = w < 0 ? 0 : growth[w] * shares[6 - (back % 7)];
    const local = by * (w < 0 ? 0 : 0.4 + (w / 11) * 0.6);
    return { date: date(monday + (6 - back) * 86_400_000), cloud: by ? scale(week.cloud, by) : none, local: by ? scale(week.local, local) : none };
  });
  return {
    generated_at: at,
    tz: "Europe/Berlin",
    scope: "machine",
    complete_since: date(monday - 11 * 7 * 86_400_000),
    box_models_known_since: null,
    paid_week_usd: 0.29,
    days,
    weeks: growth.map((by, w) => ({
      week: `2026-W${41 + w}`,
      week_start: date(monday - (11 - w) * 7 * 86_400_000),
      cloud: scale(week.cloud, by),
      local: scale(week.local, by * (0.4 + (w / 11) * 0.6)),
    })),
    sources: [
      { id: "terminal", cloud: scale(week.cloud, 0.85), local: none, measured_at: at, stale: false },
      { id: "chats", cloud: scale(week.cloud, 0.15), local: scale(week.local, 0.4), measured_at: at, stale: false },
      { id: "boxes", cloud: none, local: scale(week.local, 0.6), measured_at: at, stale: false },
    ],
    services: [
      { id: "voice", name: "Live voice", measured: true, measured_at: at, tokens: null, list_usd: null, paid_usd: 0.29 },
      { id: "dictation", name: "Dictation", measured: false, measured_at: null, tokens: null, list_usd: null, paid_usd: null },
    ],
    models,
  };
}

const DAY = 86_400_000;
const NOTHING: UsageSlice = { tokens: 0, list_usd: null };

/** What one made-up day held: its own mix of models, so every period has other numbers. */
function dayModels(date: string): OverviewModel[] {
  const n = Math.round(Date.parse(`${date}T00:00:00Z`) / DAY);
  if (date === "2026-12-25" || n % 17 === 0) return [];
  const wave = (step: number) => 0.15 + ((n * step) % 11) / 10;
  const recent = Math.max(0.05, 1 - (Date.UTC(2026, 11, 30) / DAY - n) / 380);
  return MODELS.map((m, i) => ({ m, by: (m.where === "local" ? recent ** 2 : 1) * recent * wave(i * 2 + 3) * 0.2 }))
    .filter(({ m }, i) => i < 3 || (n + i) % 3 === 0 || m.where === "local")
    .map(({ m, by }) => ({
      ...m,
      ...scale(m, by),
      parts: m.parts?.map((p) => ({ ...p, ...scale(p, by) })),
    }));
}

function addModels(all: OverviewModel[]): OverviewModel[] {
  const add = (a: UsageSlice, b: UsageSlice): UsageSlice => ({ tokens: a.tokens + b.tokens, list_usd: a.list_usd === null && b.list_usd === null ? null : (a.list_usd ?? 0) + (b.list_usd ?? 0) });
  const out = new Map<string, OverviewModel>();
  for (const m of all) {
    const seen = out.get(m.model);
    out.set(m.model, seen ? { ...seen, ...add(seen, m), parts: seen.parts?.map((p, i) => ({ ...p, ...add(p, m.parts![i]) })) } : m);
  }
  return [...out.values()];
}

const pairOf = (models: OverviewModel[]): UsagePair => ({ cloud: total(models, "cloud"), local: total(models, "local") });

/**
 * The server's answer for a picked period, or for the running week without one.
 * Today is Wednesday, 2026-12-30, unless said otherwise. In every answer the sum of the days is the
 * sum of the sources and of the models. 2026-12-25 held nothing.
 */
export function mkAnswer(period?: { from: string; to: string }, now = "2026-12-30"): UsageOverview {
  const today = Date.parse(`${now}T00:00:00Z`);
  const monday = today - ((new Date(today).getUTCDay() + 6) % 7) * DAY;
  const date = (ms: number) => new Date(ms).toISOString().slice(0, 10);
  const at = "2026-12-30T17:00:00Z";
  const span = (from: number, to: number) => Array.from({ length: Math.max(0, (to - from) / DAY + 1) }, (_, i) => date(from + i * DAY));
  const held = (dates: string[]) => addModels(dates.flatMap(dayModels));
  const { from, to } = period ?? { from: date(monday), to: date(today) };
  const models = held(span(Date.parse(from), Date.parse(to))).sort((a, b) => b.tokens - a.tokens);
  const { cloud, local } = pairOf(models);
  const part = (s: UsageSlice, by: number) => (s.tokens > 0 ? scale(s, by) : NOTHING);
  const rest = (s: UsageSlice, taken: UsageSlice): UsageSlice => ({ tokens: s.tokens - taken.tokens, list_usd: s.list_usd === null ? null : s.list_usd - (taken.list_usd ?? 0) });
  const chats = { cloud: part(cloud, 0.15), local: part(local, 0.4) };
  const paid = models.length ? 0.07 * span(Date.parse(from), Date.parse(to)).length : 0;
  return {
    generated_at: at,
    tz: "Europe/Berlin",
    scope: "machine",
    complete_since: "2026-10-12",
    box_models_known_since: null,
    period: period ?? null,
    paid_week_usd: paid,
    days: span(today - 370 * DAY, today).map((d) => ({ date: d, ...pairOf(dayModels(d)) })),
    weeks: Array.from({ length: 12 }, (_, i) => {
      const start = monday - (11 - i) * 7 * DAY;
      return { week: `2026-W${42 + i}`, week_start: date(start), ...pairOf(held(span(start, Math.min(today, start + 6 * DAY)))) };
    }),
    sources: [
      { id: "terminal", cloud: rest(cloud, chats.cloud), local: NOTHING, measured_at: at, stale: false },
      { id: "chats", ...chats, measured_at: at, stale: false },
      { id: "boxes", cloud: NOTHING, local: rest(local, chats.local), measured_at: at, stale: false },
    ],
    services: [
      { id: "voice", name: "Live voice", measured: true, measured_at: at, tokens: null, list_usd: null, paid_usd: paid },
      { id: "dictation", name: "Dictation", measured: false, measured_at: null, tokens: null, list_usd: null, paid_usd: null },
    ],
    models,
  };
}
