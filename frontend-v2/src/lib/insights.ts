/**
 * Insights page: the shape of the one answer the page reads
 * (`GET /api/v1/intelligence/overview`) and pure helpers around it.
 *
 * One measure everywhere: written tokens (what the model produced). The head,
 * the map and the day row therefore can never name two different local shares.
 *
 * Two kinds of money that are never added up:
 *   list_usd — the value by the providers' price list (subscription, own boxes)
 *   paid_usd — a service that sends a bill
 * `null` always means "unknown" (no price, not measured), never zero.
 */

/** Written tokens and their list price on one side (cloud or own boxes). */
export interface UsageSlice {
  tokens: number;
  list_usd: number | null; // null: none of it has a price
}

export interface UsagePair {
  cloud: UsageSlice;
  local: UsageSlice;
}

export interface OverviewDay extends UsagePair {
  date: string; // "2026-12-27", a calendar day in `tz`
}

export interface OverviewWeek extends UsagePair {
  week: string; // "2026-W52"
  week_start: string;
}

/** Where usage comes from. `terminal` and `boxes` exist only with the wide scope; `services` holds the services that write tokens. */
export type SourceId = "chats" | "terminal" | "boxes" | "services";
export type ServiceId = "voice" | "dictation" | "ollama_cloud" | "bench";

export interface OverviewSource extends UsagePair {
  id: SourceId;
  /** Last time this source was read, also when it had nothing new. */
  measured_at: string | null;
  /** The source should have answered by now and did not. */
  stale: boolean;
  /**
   * Only on `boxes`, for this week: the list price that is an estimate (the
   * model taken from chats nearby, the cache share guessed; the two overlap,
   * never add them up) and the prompt and written tokens without a price.
   * null: all measured and priced.
   */
  estimate?: { inferred_usd: number; cache_guessed_usd: number; unpriced_tokens: number } | null;
}

export interface OverviewService {
  id: ServiceId | string;
  name: string; // for a service the page has no words for
  measured: boolean;
  measured_at: string | null;
  tokens: number | null;
  list_usd: number | null;
  paid_usd: number | null;
}

export interface OverviewModel {
  model: string;
  name: string | null; // the catalogue's display name
  where: "cloud" | "local";
  tokens: number;
  list_usd: number | null;
}

/** The id the server books usage under whose model nobody knows (some requests straight to a box). */
export const UNKNOWN_MODEL = "unknown";

export type UsageScope = "argyelan" | "machine";

export interface UsageOverview {
  generated_at: string;
  tz: string;
  scope: UsageScope;
  /** Days before this one hold only what ran through Argyelan. */
  complete_since: string | null;
  /** The first whole day on which every box hour knows its model; amounts before it are estimated, nothing is promised for the days after. */
  box_models_known_since: string | null;
  paid_week_usd: number | null; // null: no service with a bill is measured, or the account is no admin
  days: OverviewDay[]; // every day of the window, oldest first, today last
  weeks: OverviewWeek[]; // oldest first, the running week last
  sources: OverviewSource[]; // this week
  services: OverviewService[]; // this week; voice, dictation and Ollama Cloud only for an admin
  models: OverviewModel[]; // this week
}

/** Settings: what gets counted (`/api/v1/intelligence/usage-scope`, admin). */
export interface UsageScopeSetting {
  machine: boolean;
  /** What the wide scope reads, and whether it can be read right now. */
  readers: { id: "claude" | "grok" | "hermes" | "boxes"; readable: boolean }[];
}

/** The page-wide switch: all usage, only cloud, or only the own boxes. */
export type HeatMetric = "all" | "cloud" | "local";
export const METRICS: readonly HeatMetric[] = ["all", "cloud", "local"];
export type HeatLevel = 0 | 1 | 2 | 3 | 4;

export interface HeatCell {
  date: string;
  value: number;
  level: HeatLevel;
  inWindow: boolean; // false: before the data window (drawn empty)
}

/** The browser's IANA zone, so days end at the operator's midnight. */
export function browserTimeZone(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined;
  } catch {
    return undefined;
  }
}

/** The part of a day, week or source the switch asks for. */
export function pick(pair: UsagePair, metric: HeatMetric): UsageSlice {
  if (metric !== "all") return pair[metric];
  return { tokens: pair.cloud.tokens + pair.local.tokens, list_usd: addKnown(pair.cloud.list_usd, pair.local.list_usd) };
}

/** Unknown plus unknown stays unknown. */
function addKnown(a: number | null, b: number | null): number | null {
  return a === null && b === null ? null : (a ?? 0) + (b ?? 0);
}

export function sum(pairs: UsagePair[]): UsagePair {
  return pairs.reduce<UsagePair>(
    (acc, p) => ({
      cloud: { tokens: acc.cloud.tokens + p.cloud.tokens, list_usd: addKnown(acc.cloud.list_usd, p.cloud.list_usd) },
      local: { tokens: acc.local.tokens + p.local.tokens, list_usd: addKnown(acc.local.list_usd, p.local.list_usd) },
    }),
    { cloud: { tokens: 0, list_usd: null }, local: { tokens: 0, list_usd: null } },
  );
}

/**
 * The rows under "Where from", the services apart: together they are the
 * number at the top. A quiet source stays also with nothing to show, that is
 * the news.
 */
export function sourceRows(data: UsageOverview, metric: HeatMetric): { id: SourceId; slice: UsageSlice; source: OverviewSource }[] {
  return data.sources
    .filter((s) => s.id !== "services")
    .map((source) => ({ id: source.id, slice: pick(source, metric), source }))
    .filter(({ id, slice, source }) => hasUsage(slice) || (source.stale && metric !== (id === "boxes" ? "cloud" : "local")))
    .sort((a, b) => b.slice.tokens - a.slice.tokens);
}

/**
 * The services under the switch. `slice` is what they wrote (part of the
 * number at the top, null without any). A service entry carries no cloud and
 * local halves, only the source does; with one writing service the halves are
 * that service's. A service nobody measures and a bill belong to the cloud.
 */
export function serviceRows(data: UsageOverview, metric: HeatMetric): { slice: UsageSlice | null; services: OverviewService[] } {
  const source = data.sources.find((s) => s.id === "services");
  const slice = source ? pick(source, metric) : null;
  const writes = data.services.filter((s) => s.tokens !== null);
  const others = metric === "local" ? [] : data.services.filter((s) => s.tokens === null);
  const used = slice !== null && hasUsage(slice);
  const mine = metric === "all" ? writes : used && writes.length === 1 ? [{ ...writes[0], ...slice }] : [];
  return { slice: used ? slice : null, services: [...mine, ...others] };
}

/** The models under the switch, most tokens first; one that ran on both sides is one line on All. */
export function modelRows(models: OverviewModel[], metric: HeatMetric): OverviewModel[] {
  const rows = new Map<string, OverviewModel>();
  for (const m of models) {
    if (metric !== "all" && m.where !== metric) continue;
    const seen = rows.get(m.model);
    rows.set(m.model, seen ? { ...seen, tokens: seen.tokens + m.tokens, list_usd: addKnown(seen.list_usd, m.list_usd) } : m);
  }
  return [...rows.values()].sort((a, b) => b.tokens - a.tokens);
}

/** Tokens, or a price without any (a row that only read). */
export const hasUsage = (s: UsageSlice) => s.tokens > 0 || (s.list_usd ?? 0) > 0;

/** Share of the written tokens that came from the own boxes; null without any. */
export function localShare(pair: UsagePair): number | null {
  const all = pair.cloud.tokens + pair.local.tokens;
  return all > 0 ? pair.local.tokens / all : null;
}

/**
 * Colour level per value by quartiles of the days that had any usage — every
 * level holds about as many days, so one huge day does not grey out the rest.
 * 0 = nothing, 4 = the busiest quarter (always including the maximum).
 */
export function heatLevels(values: number[]): (v: number) => HeatLevel {
  const used = values.filter((v) => v > 0).sort((a, b) => a - b);
  if (used.length === 0) return () => 0;
  const q = (p: number) => used[Math.floor((used.length - 1) * p)];
  const [q1, q2, q3, max] = [q(0.25), q(0.5), q(0.75), used[used.length - 1]];
  return (v) => {
    if (v <= 0) return 0;
    if (v >= max) return 4;
    if (v <= q1) return 1;
    if (v <= q2) return 2;
    if (v <= q3) return 3;
    return 4;
  };
}

const DAY_MS = 86_400_000;
const utc = (iso: string) => Date.parse(`${iso}T00:00:00Z`);
const iso = (ms: number) => new Date(ms).toISOString().slice(0, 10);
/** 0 = Monday … 6 = Sunday. */
const weekday = (ms: number) => (new Date(ms).getUTCDay() + 6) % 7;

/**
 * `weeks` Monday-first columns of 7 cells, the last column holding today (the
 * last day in `days`). Days after today are null; days before the window are
 * empty cells. `months` names the column that holds the 1st of a month that
 * has begun (month 0 = January).
 */
export function heatmapGrid(days: OverviewDay[], weeks: number, metric: HeatMetric) {
  const byDate = new Map(days.map((d) => [d.date, d]));
  const today = days.length ? utc(days[days.length - 1].date) : Date.now();
  const firstMonday = today - weekday(today) * DAY_MS - (weeks - 1) * 7 * DAY_MS;
  const level = heatLevels(days.map((d) => pick(d, metric).tokens));

  const columns: (HeatCell | null)[][] = [];
  const months: { col: number; month: number }[] = [];
  for (let col = 0; col < weeks; col++) {
    const cells: (HeatCell | null)[] = [];
    for (let row = 0; row < 7; row++) {
      const ms = firstMonday + (col * 7 + row) * DAY_MS;
      const date = iso(ms);
      if (ms > today) {
        cells.push(null);
        continue;
      }
      if (new Date(ms).getUTCDate() === 1) months.push({ col, month: new Date(ms).getUTCMonth() });
      const day = byDate.get(date);
      const value = day ? pick(day, metric).tokens : 0;
      cells.push({ date, value, level: day ? level(value) : 0, inWindow: !!day });
    }
    columns.push(cells);
  }
  return { columns, months };
}

/** The next/previous day inside the window (stops at both ends). */
export function shiftDay(days: OverviewDay[], date: string, step: 1 | -1): string {
  const i = days.findIndex((d) => d.date === date);
  if (i < 0) return days[days.length - 1]?.date ?? date;
  return days[Math.min(days.length - 1, Math.max(0, i + step))].date;
}

/**
 * This week so far (Monday up to today) and the same weekdays of last week —
 * a running week is never compared with a whole one, and never with one from
 * the time only Argyelan was counted (`before` null).
 */
export function weekSoFar(days: OverviewDay[], completeSince: string | null = null): { now: UsagePair; before: UsagePair | null } {
  if (days.length === 0) return { now: sum([]), before: null };
  const today = utc(days[days.length - 1].date);
  const monday = today - weekday(today) * DAY_MS;
  const between = (from: number, to: number) => days.filter((d) => utc(d.date) >= from && utc(d.date) <= to);
  const before = monday - 7 * DAY_MS;
  const comparable = completeSince === null || utc(completeSince) <= before;
  return { now: sum(between(monday, today)), before: comparable ? sum(between(before, today - 7 * DAY_MS)) : null };
}

/**
 * Tokens in one form everywhere: from 100 000 on millions with one decimal
 * ("0.2M", "2,0 Mio."), from 1 000 on whole thousands ("12K", "12 Tsd."),
 * below that the plain number. Billions keep the shape of the millions.
 */
export function formatTokens(value: number, locale: string): string {
  if (value < 1_000) return new Intl.NumberFormat(locale).format(value);
  // German has no compact form for thousands in Intl, so its unit stands here.
  if (value < 100_000) return `${Math.round(value / 1_000)}${locale.startsWith("de") ? "\u00a0Tsd." : "K"}`;
  const short = new Intl.NumberFormat(locale, { notation: "compact", minimumFractionDigits: 1, maximumFractionDigits: 1 });
  if (value >= 1_000_000) return short.format(value);
  const number = new Intl.NumberFormat(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 }).format(value / 1_000_000);
  // The unit and its gap as the locale writes them after a million.
  const parts = short.formatToParts(1_000_000);
  return number + parts.slice(parts.findIndex((p) => p.type === "fraction") + 1).map((p) => p.value).join("");
}

/** List price and paid money: cents only below ten dollars; less than a cent is "<$0.01", never zero. */
export function formatMoney(value: number, locale: string): string {
  if (value > 0 && value < 0.01) return `<${formatMoney(0.01, locale)}`;
  const digits = value >= 10 ? 0 : 2;
  return new Intl.NumberFormat(locale, { style: "currency", currency: "USD", minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value);
}

/** A share in whole percent, one decimal below ten. */
export function formatPercent(share: number, locale: string): string {
  return new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: share > 0 && share < 0.1 ? 1 : 0 }).format(share);
}
