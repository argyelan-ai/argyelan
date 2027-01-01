/**
 * Insights: the page's requests and the rules behind its rows. The answers are
 * recorded from the real routes (backend/tests/test_insights_page_contract.py
 * replays the same requests there); all numbers are invented.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { METRICS, formatMoney, hasUsage, modelRows, pick, serviceRows, sourceRows, weekSoFar, type OverviewDay, type UsageOverview, type UsageSlice } from "../insights";
import recorded from "./recorded/insights.json";

const ANSWERS = { off: recorded.overview_off, on: recorded.overview_on, member: recorded.overview_member };
const answer = (name: keyof typeof ANSWERS) => ANSWERS[name].answer as unknown as UsageOverview;

afterEach(() => vi.unstubAllGlobals());

describe("the page's own functions send exactly what the routes were asked", () => {
  const calls: [keyof typeof recorded, () => Promise<unknown>][] = [
    ["scope_as_shipped", () => api.intelligence.usageScope()],
    ["switch_on", () => api.intelligence.setUsageScope(true)],
    ["switch_off", () => api.intelligence.setUsageScope(false)],
    ["home_member", () => api.system.dailyMetrics("Europe/Berlin")],
    ["overview_on", () => api.intelligence.overview(371, 12, "Europe/Berlin")],
  ];
  it.each(calls)("%s", async (name, call) => {
    const fetched = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(recorded[name].answer), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetched);
    await expect(call()).resolves.toEqual(recorded[name].answer);
    const [url, init] = fetched.mock.calls[0];
    expect({ method: init?.method ?? "GET", path: url, body: init?.body ? JSON.parse(String(init.body)) : null }).toEqual({
      method: recorded[name].method,
      path: recorded[name].path,
      body: recorded[name].body,
    });
  });

  it.each([true, false])("setSourceEnded(%s) uses the ended route", async (ended) => {
    const answer = { source: "terminal", ended, ended_at: ended ? "2026-12-20T12:00:00+00:00" : null };
    const fetched = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(answer), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetched);
    await expect(api.intelligence.setSourceEnded("terminal", ended)).resolves.toEqual(answer);
    const [url, init] = fetched.mock.calls[0];
    expect({ method: init?.method, path: url, body: JSON.parse(String(init?.body)) }).toEqual({
      method: "PUT",
      path: "/api/v1/intelligence/usage-sources/terminal/ended",
      body: { ended },
    });
  });
});

/** Sum of the rows; null when none has a price. */
const total = (slices: UsageSlice[]) => ({
  tokens: slices.reduce((a, s) => a + s.tokens, 0),
  usd: slices.some((s) => s.list_usd !== null) ? slices.reduce((a, s) => a + (s.list_usd ?? 0), 0) : null,
});

describe.each(Object.keys(ANSWERS) as (keyof typeof ANSWERS)[])("recorded answer %s adds up", (name) => {
  it.each(METRICS)("on %s: where from = models = the number at the top", (metric) => {
    const data = answer(name);
    const top = pick(weekSoFar(data.days, data.complete_since).now, metric);
    const { slice, services } = serviceRows(data, metric);
    const from = total([...sourceRows(data, metric).map((r) => r.slice), ...(slice ? [slice] : [])]);
    const models = total(modelRows(data.models, metric));
    expect(top.tokens).toBeGreaterThan(0);
    expect([from.tokens, models.tokens]).toEqual([top.tokens, top.tokens]);
    expect(from.usd).toBeCloseTo(top.list_usd!, 3);
    expect(models.usd).toBeCloseTo(top.list_usd!, 3);
    // The unfolded services are what their own line says.
    expect(services.reduce((a, s) => a + (s.tokens ?? 0), 0)).toBe(slice?.tokens ?? 0);
  });
});

describe("rows under the switch", () => {
  it("shows a benchmark on the own box under Local, bills and unmeasured services under Cloud", () => {
    const ids = (metric: (typeof METRICS)[number]) => serviceRows(answer("on"), metric).services.map((s) => s.id);
    expect(ids("local")).toEqual(["bench"]);
    expect(ids("cloud")).toEqual(["bench", "voice", "dictation", "ollama_cloud"]);
  });

  it("makes one line of a model that ran on both sides, and keeps an unknown price unknown", () => {
    const m = { model: "m", name: null, tokens: 5, list_usd: null };
    expect(modelRows([{ ...m, where: "cloud" }, { ...m, where: "local", tokens: 7 }], "all")).toEqual([{ ...m, where: "cloud", tokens: 12 }]);
    expect(modelRows([{ ...m, where: "cloud" }, { ...m, where: "local", list_usd: 2 }], "all")[0].list_usd).toBe(2);
  });

  it("keeps a quiet source without usage under every position of the switch", () => {
    const none = { tokens: 0, list_usd: null };
    const quiet = { ...answer("on"), sources: [{ id: "boxes" as const, cloud: none, local: none, measured_at: null, stale: true }] };
    expect(METRICS.map((m) => sourceRows(quiet, m).length)).toEqual([1, 1, 1]);
    const chats = { ...quiet, sources: [{ ...quiet.sources[0], id: "chats" as const, cloud: { tokens: 9, list_usd: 1 } }] };
    expect(METRICS.map((m) => sourceRows(chats, m).length)).toEqual([1, 1, 1]);
    expect(hasUsage({ tokens: 0, list_usd: 0.4 })).toBe(true);
  });
});

describe("weekSoFar", () => {
  const day = (date: string, tokens: number): OverviewDay => ({ date, cloud: { tokens, list_usd: tokens }, local: { tokens: 0, list_usd: null } });
  // Monday 2026-12-14 to Wednesday 2026-12-23
  const days = Array.from({ length: 10 }, (_, i) => day(new Date(Date.UTC(2026, 11, 14 + i)).toISOString().slice(0, 10), 1));

  it("compares with the same weekdays only", () => {
    const { now, before } = weekSoFar(days);
    expect([now.cloud.tokens, before?.cloud.tokens]).toEqual([3, 3]);
  });

  it("compares with nothing from before counting was complete", () => {
    expect(weekSoFar(days, "2026-12-14").before).not.toBeNull();
    expect(weekSoFar(days, "2026-12-15").before).toBeNull();
  });
});

it("never writes an amount that is not zero as zero", () => {
  const forms = (locale: string) => [0, 0.0001, 0.0099, 0.01, 0.8, 9.99, 24.2].map((v) => formatMoney(v, locale).replace(/\u00a0/g, " "));
  expect(forms("en")).toEqual(["$0.00", "<$0.01", "<$0.01", "$0.01", "$0.80", "$9.99", "$24"]);
  expect(forms("de")).toEqual(["0,00 $", "<0,01 $", "<0,01 $", "0,01 $", "0,80 $", "9,99 $", "24 $"]);
});
