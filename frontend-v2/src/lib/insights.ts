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
  /** What `list_usd` is made of, one entry per kind that occurred. Missing: nobody knows the split. */
  parts?: UsagePart[];
}

/**
 * The kinds of tokens a provider prices apart. Writing to the cache has two
 * prices, by how long the entry is kept.
 */
export type PartKind = "answer" | "fresh" | "cache_read" | "cache_write_1h" | "cache_write_5m";

export interface UsagePart {
  kind: PartKind;
  tokens: number;
  usd_per_million: number | null; // null: no price, or more than one
  list_usd: number | null;
}

/** The four kinds the page shows; how long a cache entry is kept matters only inside a model. */
export const SPLIT_KINDS = ["answer", "fresh", "cache_read", "cache_write"] as const;
export type SplitKind = (typeof SPLIT_KINDS)[number];

/** The id the server books usage under whose model nobody knows (some requests straight to a box). */
export const UNKNOWN_MODEL = "unknown";

export type UsageScope = "argyelan" | "machine";

export interface UsageOverview {
  generated_at: string;
  tz: string;
  scope: UsageScope;
  /** The asked calendar days when `from`/`to` were sent; null for the running week; missing on an old server. */
  period?: { from: string; to: string } | null;
  /** Days before this one hold only what ran through Argyelan. */
  complete_since: string | null;
  /** The first whole day on which every box hour knows its model; amounts before it are estimated, nothing is promised for the days after. */
  box_models_known_since: string | null;
  /**
   * The days `sources`, `services`, `models` and the paid money are about; null: the running week.
   * Missing: a server that does not know the parameter and answered with the running week.
   */
  period?: { from: string; to: string } | null;
  paid_week_usd: number | null; // of the period; null: no service with a bill is measured, or the account is no admin
  days: OverviewDay[]; // every day of the window, oldest first, today last
  weeks: OverviewWeek[]; // oldest first, the running week last
  sources: OverviewSource[]; // the period
  services: OverviewService[]; // the period; voice, dictation and Ollama Cloud only for an admin
  models: OverviewModel[]; // the period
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
 * number at the top. A quiet source stays also with nothing to show, under
 * every position of the switch: that is the news.
 */
export function sourceRows(data: UsageOverview, metric: HeatMetric): { id: SourceId; slice: UsageSlice; source: OverviewSource }[] {
  return data.sources
    .filter((s) => s.id !== "services")
    .map((source) => ({ id: source.id, slice: pick(source, metric), source }))
    .filter(({ slice, source }) => hasUsage(slice) || source.stale)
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
    rows.set(m.model, seen ? { ...seen, tokens: seen.tokens + m.tokens, list_usd: addKnown(seen.list_usd, m.list_usd), parts: addParts(seen.parts, m.parts) } : m);
  }
  return [...rows.values()].sort((a, b) => b.tokens - a.tokens);
}

/** The parts of a model that ran on both sides; unknown on one side is unknown. */
function addParts(a: UsagePart[] | undefined, b: UsagePart[] | undefined): UsagePart[] | undefined {
  if (!a || !b) return undefined;
  const out = new Map(a.map((p) => [p.kind, p]));
  for (const p of b) {
    const seen = out.get(p.kind);
    out.set(p.kind, seen ? {
      kind: p.kind,
      tokens: seen.tokens + p.tokens,
      usd_per_million: seen.usd_per_million === p.usd_per_million ? p.usd_per_million : null,
      list_usd: addKnown(seen.list_usd, p.list_usd),
    } : p);
  }
  return [...out.values()];
}

export const splitKind = (kind: PartKind): SplitKind => (kind === "cache_write_1h" || kind === "cache_write_5m" ? "cache_write" : kind);

/**
 * This week's list price by kind, summed over the models under the switch, so
 * it cannot disagree with their lines. Kinds that did not occur are left out.
 * null as soon as one model has no split: three quarters of a sum explain nothing.
 */
export function splitRows(models: OverviewModel[], metric: HeatMetric): ({ kind: SplitKind } & UsageSlice)[] | null {
  const used = modelRows(models, metric).filter((m) => hasUsage(m) || m.parts);
  if (used.length === 0 || used.some((m) => !m.parts)) return null;
  const parts = used.flatMap((m) => m.parts ?? []);
  return SPLIT_KINDS.map((kind) =>
    parts
      .filter((p) => splitKind(p.kind) === kind)
      .reduce((acc, p) => ({ kind, tokens: acc.tokens + p.tokens, list_usd: addKnown(acc.list_usd, p.list_usd) }), { kind, tokens: 0, list_usd: null as number | null }),
  ).filter((r) => r.tokens > 0);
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

/** One day, or one whole week named by its Monday. The running week is no period: it is what the page shows without a choice. */
export type Period = { kind: "day" | "week"; date: string };

export const samePeriod = (a: Period | null, b: Period | null) => a?.kind === b?.kind && a?.date === b?.date;

export const addDays = (date: string, by: number) => iso(utc(date) + by * DAY_MS);
export const mondayOf = (date: string) => addDays(date, -weekday(utc(date)));
/** The ISO week a Monday begins: the year is the one its Thursday lies in. */
export function isoWeek(monday: string): number {
  const thursday = utc(monday) + 3 * DAY_MS;
  return 1 + Math.floor((thursday - Date.UTC(new Date(thursday).getUTCFullYear(), 0, 1)) / (7 * DAY_MS));
}
export const periodEnd = (p: Period) => (p.kind === "day" ? p.date : addDays(p.date, 6));

/** The period as the page may show it: inside the window, whole; null for the running week and for anything else. */
export function knownPeriod(days: OverviewDay[], p: Period | null): Period | null {
  if (!p || days.length === 0) return null;
  const [first, today] = [days[0].date, days[days.length - 1].date];
  if (p.kind === "day") return days.some((d) => d.date === p.date) ? p : null;
  return p.date === mondayOf(p.date) && p.date >= first && p.date < mondayOf(today) ? p : null;
}

/** The period had not ended when the server answered: its numbers still grow, and asking again is worth it. */
export const answeredEarly = (answer: UsageOverview, to: string) => (answer.days[answer.days.length - 1]?.date ?? "") <= to;

/** One step earlier or later in the same kind; null at the ends of the window. The step after last week is the running week. */
export function neighbour(days: OverviewDay[], p: Period, step: 1 | -1): Period | null {
  if (days.length === 0) return null;
  const date = addDays(p.date, step * (p.kind === "day" ? 1 : 7));
  return date >= days[0].date && date <= days[days.length - 1].date ? { kind: p.kind, date } : null;
}

/**
 * The numbers of the period and of the one before it: a day against the day
 * before, a week against the week before. `before` is null when the two cannot
 * be compared: a day that still runs, or numbers that are not complete.
 */
export function periodTotals(
  days: OverviewDay[],
  p: Period | null,
  completeSince: string | null,
  staleSince: string | null,
): { now: UsagePair; before: UsagePair | null; incomplete: boolean } {
  if (!p) return { ...weekSoFar(days, completeSince), incomplete: false };
  const between = (from: string, to: string) => sum(days.filter((d) => d.date >= from && d.date <= to));
  const end = periodEnd(p);
  const from = addDays(p.date, p.kind === "day" ? -1 : -7);
  const incomplete = (completeSince !== null && p.date < completeSince) || (staleSince !== null && end >= staleSince);
  const comparable = !incomplete && from >= days[0].date && end < days[days.length - 1].date && (completeSince === null || from >= completeSince);
  return { now: between(p.date, end), before: comparable ? between(from, addDays(p.date, -1)) : null, incomplete };
}

/**
 * Tokens in one form everywhere: from 100 000 on millions with one decimal
 * ("0.2M", "2,0 Mio."), from 1 000 on whole thousands ("12K", "12 Tsd."),
 * below that the plain number. Billions keep the shape of the millions; three
 * digits need no decimal ("174M"), and would not fit the columns with one.
 */
export function formatTokens(value: number, locale: string): string {
  if (value < 1_000) return new Intl.NumberFormat(locale).format(value);
  // German has no compact form for thousands in Intl, so its unit stands here.
  if (value < 100_000) return `${Math.round(value / 1_000)}${locale.startsWith("de") ? "\u00a0Tsd." : "K"}`;
  const short = new Intl.NumberFormat(locale, { notation: "compact", minimumFractionDigits: 1, maximumFractionDigits: 1 });
  const digits = value >= 1e9 ? value / 1e9 : value / 1e6;
  if (digits >= 99.95) return new Intl.NumberFormat(locale, { notation: "compact", maximumFractionDigits: 0 }).format(value);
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

/** A price per million tokens: always with cents, and with more digits where the list has them ("$0.014"). */
export function formatUnitPrice(value: number, locale: string): string {
  return new Intl.NumberFormat(locale, { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 4 }).format(value);
}

/** A share in whole percent, one decimal below ten. */
export function formatPercent(share: number, locale: string): string {
  return new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: share > 0 && share < 0.1 ? 1 : 0 }).format(share);
}
