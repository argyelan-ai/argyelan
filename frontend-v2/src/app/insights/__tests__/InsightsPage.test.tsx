/** Insights: one answer feeds the page; unknown is never shown as zero. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useAppStore } from "@/lib/store";
import { METRICS, browserTimeZone, formatMoney, formatTokens, pick, splitRows, weekSoFar, type OverviewDay, type UsageOverview, type UsageSlice } from "@/lib/insights";
import { mkModel, mkOverview } from "@/lib/__tests__/usageFixtures";
import recorded from "@/lib/__tests__/recorded/insights.json";

vi.mock("@/components/layout/AppShell", () => ({
  default: ({ children, mobileAction }: { children: React.ReactNode; mobileAction?: React.ReactNode }) => (
    <div>
      <div data-testid="bar">{mobileAction}</div>
      {children}
    </div>
  ),
}));

import InsightsPage from "../page";

// Made-up numbers. Two full weeks ending Sunday 2026-12-27.
const days: OverviewDay[] = Array.from({ length: 14 }, (_, i) => ({
  date: new Date(Date.UTC(2026, 11, 14 + i)).toISOString().slice(0, 10),
  cloud: { tokens: 3_000_000, list_usd: i < 7 ? 50 : 100 },
  local: { tokens: 1_000_000, list_usd: 2 },
}));
const week = { cloud: { tokens: 21_000_000, list_usd: 700 }, local: { tokens: 7_000_000, list_usd: 14 } };
const none = { tokens: 0, list_usd: null };
const at = "2026-12-27T12:00:00Z";

function overview(over: Partial<UsageOverview> = {}): UsageOverview {
  return {
    generated_at: at,
    tz: "Europe/Berlin",
    scope: "machine",
    box_models_known_since: null,
    complete_since: "2026-12-14",
    paid_week_usd: 0.29,
    days,
    weeks: [{ week: "2026-W51", week_start: "2026-12-14", ...week }, { week: "2026-W52", week_start: "2026-12-21", ...week }],
    sources: [
      { id: "terminal", cloud: week.cloud, local: none, measured_at: at, stale: false },
      { id: "boxes", cloud: none, local: week.local, measured_at: at, stale: false },
    ],
    services: [
      { id: "voice", name: "voice", measured: true, measured_at: at, tokens: null, list_usd: null, paid_usd: 0.29 },
      { id: "dictation", name: "dictation", measured: false, measured_at: null, tokens: null, list_usd: null, paid_usd: null },
    ],
    models: [
      { model: "claude-opus-5-6", name: null, where: "cloud", tokens: 21_000_000, list_usd: 700 },
      { model: "grok-4.7", name: "Grok 4.7", where: "cloud", tokens: 900, list_usd: null },
    ],
    ...over,
  };
}

function show(data: UsageOverview | Error) {
  const spy = vi.spyOn(api.intelligence, "overview");
  if (data instanceof Error) spy.mockRejectedValue(data);
  else spy.mockResolvedValue(data);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><InsightsPage /></QueryClientProvider>) };
}

/** A mock that answers a picked period with the picked range, as the server does. */
function showDays(data: UsageOverview) {
  vi.spyOn(api.intelligence, "overview").mockImplementation(async (_days, _weeks, _tz, range) => ({ ...data, period: range ?? null }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><InsightsPage /></QueryClientProvider>) };
}

beforeEach(() => {
  window.history.replaceState(null, "", "/insights");
  vi.restoreAllMocks();
  useAppStore.setState({ currentUser: null });
});

const openInfo = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "About the numbers" }));
  return screen.findByTestId("insights-info-sheet");
};

describe("InsightsPage", () => {
  it("shows list price and paid money apart, never added", async () => {
    show(overview());
    expect(await screen.findByTestId("hero-list")).toHaveTextContent("$714list price+96% on last week");
    expect(screen.getByTestId("hero-paid")).toHaveTextContent("$0.29paid");
    expect(screen.getByTestId("hero-share")).toHaveTextContent("25%on your own boxes$14");
  });

  it("carries no sentence: the explanations stand in the sheet", async () => {
    const { container } = show(overview());
    await screen.findByTestId("hero-list");
    expect(container.textContent).not.toMatch(/\p{L}{3,}\.(\s|$)/u);
  });

  it("names what has no price and what is not measured instead of a zero", async () => {
    show(overview());
    expect(await screen.findByTestId("model-grok-4.7")).toHaveTextContent("900no price");
    fireEvent.click(screen.getByTestId("source-services"));
    expect(screen.getByTestId("service-dictation")).toHaveTextContent("not measured");
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("Not measuredDictation. Also other computers");
    expect(sheet).toHaveTextContent("No priceGrok 4.7. Missing from the list price.");
  });

  it("leads with the list price on Local as on Cloud, the tokens beside it, and leaves the boxes out on Cloud", async () => {
    show(overview());
    await screen.findByTestId("hero-list");
    fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: "Local" }));
    expect(screen.getByTestId("hero-list")).toHaveTextContent(/^\$14list price/);
    expect(screen.getByTestId("hero-local")).toHaveTextContent(/^7\.0Manswer tokens25% of everything$/);
    expect(screen.queryByTestId("hero-paid")).toBeNull();
    fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: "Cloud" }));
    expect(screen.queryByTestId("source-boxes")).toBeNull();
  });

  it("says at the top when a source went quiet, and marks the day", async () => {
    const data = overview();
    data.sources[1] = { ...data.sources[1], stale: true };
    show(data);
    expect(await screen.findByTestId("insights-stale")).toHaveTextContent("Boxes: last read Dec 27");
    expect(screen.getByTestId("source-boxes")).toHaveTextContent("last read Dec 27");
    expect(screen.queryByRole("button", { name: "Not used any more" })).toBeNull();
    expect(screen.getByTestId("heatmap-day")).toHaveTextContent("incomplete");
  });

  it("ends a source from its warning and counts it again from its line", async () => {
    const quiet = overview();
    quiet.sources[0] = { ...quiet.sources[0], stale: true };
    const ended = overview();
    ended.sources[0] = { ...ended.sources[0], measured_at: "2026-12-30T12:00:00Z", ended_at: at };
    show(quiet);
    await screen.findByTestId("insights-stale");
    vi.mocked(api.intelligence.overview).mockResolvedValueOnce(ended);
    const save = vi.spyOn(api.intelligence, "setSourceEnded").mockResolvedValue({ source: "terminal", ended: true, ended_at: at });

    fireEvent.click(screen.getByRole("button", { name: "Not used any more" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("terminal", true));
    expect(await screen.findByTestId("source-terminal")).toHaveTextContent("until Dec 27");
    expect(screen.queryByTestId("insights-stale")).toBeNull();
    expect(screen.getByTestId("heatmap-day")).not.toHaveTextContent("incomplete");
    const again = within(screen.getByTestId("source-terminal")).getByRole("button", { name: "Count again" });
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("Terminal: until Dec 27");
    const inSheet = within(sheet).getByRole("button", { name: "Count again" });
    // 16 px of text and 14 px above and below: a tap area of 44 px without a taller row.
    for (const b of [again, inSheet]) expect(b).toHaveClass("before:-inset-y-3.5");
    fireEvent.keyDown(document, { key: "Escape" });

    vi.mocked(api.intelligence.overview).mockResolvedValueOnce(quiet);
    save.mockResolvedValueOnce({ source: "terminal", ended: false, ended_at: null });
    fireEvent.click(again);
    await waitFor(() => expect(save).toHaveBeenLastCalledWith("terminal", false));
    expect(await screen.findByTestId("insights-stale")).toHaveTextContent("Terminal: last read Dec 27");
  });

  it("shows a short failure where ending the terminal fails", async () => {
    const data = overview();
    data.sources[0] = { ...data.sources[0], stale: true };
    show(data);
    await screen.findByTestId("insights-stale");
    expect(screen.queryByText("Not saved. Please try again.")).toBeNull();
    const save = vi.spyOn(api.intelligence, "setSourceEnded")
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce({ source: "terminal", ended: true, ended_at: at });
    const button = screen.getByRole("button", { name: "Not used any more" });
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved. Please try again.");
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
  });

  it("shows a short failure where Count again fails", async () => {
    const ended = overview();
    ended.sources[0] = { ...ended.sources[0], measured_at: at, ended_at: at };
    show(ended);
    await screen.findByTestId("source-terminal");
    vi.spyOn(api.intelligence, "setSourceEnded").mockRejectedValue(new Error("boom"));
    expect(screen.queryByText("Not saved. Please try again.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Count again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved. Please try again.");
  });

  it("counts the terminal again from the sheet", async () => {
    const ended = overview();
    ended.sources[0] = { ...ended.sources[0], measured_at: at, ended_at: at };
    show(ended);
    const sheet = await openInfo();
    const before = vi.mocked(api.intelligence.overview).mock.calls.length;
    const save = vi.spyOn(api.intelligence, "setSourceEnded").mockResolvedValue({ source: "terminal", ended: false, ended_at: null });
    fireEvent.click(within(sheet).getByRole("button", { name: "Count again" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("terminal", false));
    await waitFor(() => expect(vi.mocked(api.intelligence.overview).mock.calls.length).toBe(before + 1));
  });

  it("shows a short failure in the sheet where Count again fails", async () => {
    const ended = overview();
    ended.sources[0] = { ...ended.sources[0], measured_at: at, ended_at: at };
    show(ended);
    const sheet = await openInfo();
    vi.spyOn(api.intelligence, "setSourceEnded").mockRejectedValue(new Error("boom"));
    expect(screen.queryByText("Not saved. Please try again.")).toBeNull();
    fireEvent.click(within(sheet).getByRole("button", { name: "Count again" }));
    expect(await within(sheet).findByRole("alert")).toHaveTextContent("Not saved. Please try again.");
  });

  it("explains the time before counting was complete only on a day before it", async () => {
    show(overview({ complete_since: "2026-12-21" }));
    const day = await screen.findByTestId("heatmap-day");
    expect(day).not.toHaveTextContent("incomplete");
    // Last week was counted differently: no comparison with it.
    expect(screen.queryByTestId("hero-change")).toBeNull();
    for (let i = 0; i < 7; i++) fireEvent.click(screen.getByRole("button", { name: /^Day before/ }));
    expect(screen.getByRole("heading", { name: "Sun, Dec 20" })).toBeInTheDocument();
    expect(screen.getByTestId("hero-incomplete")).toHaveTextContent("incomplete");
    expect(screen.queryByTestId("hero-change")).toBeNull();
  });

  it("says in the sheet what is counted, and gives an admin the way to the switch", async () => {
    useAppStore.setState({ currentUser: { id: "1", email: "a@b.c", name: "A", role: "admin" } as never });
    show(overview({ scope: "argyelan", complete_since: null }));
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("Only what runs through Argyelan.");
    expect(sheet).not.toHaveTextContent("Only work on Argyelan.");
    expect(within(sheet).getByRole("link", { name: "Change what is counted" })).toHaveAttribute("href", "/settings?section=intelligence");
  });

  it("says in the sheet that not every answer was counted before the complete date", async () => {
    show(overview({ complete_since: "2026-12-14" }));
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("Not every answer was counted.");
    expect(sheet).not.toHaveTextContent("Only work on Argyelan.");
  });

  it("offers a new chat when nothing was counted", async () => {
    show(overview({ paid_week_usd: null, days: days.map((d) => ({ ...d, cloud: none, local: none })) }));
    expect(await screen.findByTestId("insights-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("hero-list")).toBeNull();
    expect(screen.queryByRole("radiogroup")).toBeNull();
    expect(screen.getByRole("button", { name: "About the numbers" })).toBeInTheDocument();
  });

  it("is not empty when a list price stands without any written token", async () => {
    const read = { tokens: 0, list_usd: 5.2 };
    show(overview({ paid_week_usd: null, days: days.map((d, i) => ({ ...d, cloud: none, local: i === 13 ? read : none })), sources: [{ id: "boxes", cloud: none, local: read, measured_at: at, stale: false }], services: [], models: [] }));
    expect(await screen.findByTestId("hero-list")).toHaveTextContent("$5.20list price");
    expect(screen.queryByTestId("insights-empty")).toBeNull();
    expect(screen.getByTestId("heatmap-day")).toHaveTextContent("0 answer tokens · $5.20");
  });

  it("moves through All, Cloud and Local with the arrow keys, one stop for Tab", async () => {
    show(overview());
    await screen.findByTestId("hero-list");
    const bar = within(screen.getByTestId("bar"));
    const stops = () => bar.getAllByRole("radio").filter((r) => r.tabIndex === 0).map((r) => r.textContent);
    expect(stops()).toEqual(["All"]);
    act(() => bar.getByRole("radio", { name: "All" }).focus());
    await userEvent.keyboard("{ArrowRight}");
    expect(bar.getByRole("radio", { name: "Cloud" })).toBeChecked();
    expect(bar.getByRole("radio", { name: "Cloud" })).toHaveFocus();
    expect(screen.getByTestId("hero-cloud")).toBeInTheDocument();
    expect(stops()).toEqual(["Cloud"]);
    await userEvent.keyboard("{ArrowLeft}{ArrowLeft}");
    expect(bar.getByRole("radio", { name: "Local" })).toBeChecked();
    await userEvent.keyboard("{ArrowDown}");
    expect(bar.getByRole("radio", { name: "All" })).toHaveFocus();
  });

  it("offers to try again when the numbers did not load, and shows them then", async () => {
    show(new Error("boom"));
    const again = await screen.findByRole("button", { name: "Try again" });
    vi.spyOn(api.intelligence, "overview").mockResolvedValue(overview());
    fireEvent.click(again);
    expect(await screen.findByTestId("hero-list")).toBeInTheDocument();
    expect(screen.queryByTestId("insights-failed")).toBeNull();
  });

  it("keeps the numbers when loading again failed, and says how old they are", async () => {
    const { client } = show(overview());
    await screen.findByTestId("hero-list");
    vi.spyOn(api.intelligence, "overview").mockRejectedValue(new Error("boom"));
    await client.refetchQueries();
    expect(await screen.findByTestId("insights-old")).toHaveTextContent("As of Dec 27");
    expect(screen.getByTestId("hero-list")).toBeInTheDocument();
    vi.spyOn(api.intelligence, "overview").mockResolvedValue(overview());
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByTestId("insights-old")).toBeNull());
  });

  it("asks once for a year of days in the browser's zone", async () => {
    show(overview());
    await screen.findByTestId("hero-list");
    expect(vi.mocked(api.intelligence.overview).mock.calls).toEqual([[371, 12, browserTimeZone()]]);
  });

  it("says a source switched on but never read is not read yet", async () => {
    const data = overview();
    data.sources.push({ id: "chats", cloud: none, local: none, measured_at: null, stale: true });
    show(data);
    expect(await screen.findByTestId("insights-stale")).toHaveTextContent("Chats: not read yet");
    expect(screen.getByTestId("source-chats")).toHaveTextContent("not read yet0");
    expect(screen.queryByRole("button", { name: "Not used any more" })).toBeNull();
  });

  it("says nothing yet on a week without usage, not a price and not a missing one", async () => {
    show(overview({ days: days.map((d, i) => (i < 7 ? d : { ...d, cloud: none, local: none })), sources: [], services: [], models: [], paid_week_usd: null }));
    expect(await screen.findByTestId("hero-list")).toHaveTextContent(/^Nothing yet$/);
    expect(document.querySelector("main, [data-region=hero]")).not.toHaveTextContent("$0");
  });
});

describe("Local head", () => {
  const local = () => fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: "Local" }));
  const said = () => screen.getByTestId("period-head").querySelector("[aria-live]")!.textContent;
  const change = (f: (d: OverviewDay, i: number) => OverviewDay) => overview({ days: days.map(f) });

  it("says Nothing counted on Local when only cloud was used", async () => {
    showDays(change((d) => d.date === "2026-12-24" ? { ...d, local: none } : d));
    await screen.findByTestId("hero-list");
    local();
    fireEvent.click(document.querySelector('[data-date="2026-12-24"]')!);
    expect(screen.getByTestId("hero-list")).toHaveTextContent(/^Nothing counted/);
    expect(screen.getByTestId("hero-local")).toHaveTextContent(/^0answer tokens/);
    expect(screen.getByTestId("hero-local").querySelectorAll("p")).toHaveLength(2);
  });

  it("keeps the Local token and share lines on an empty day", async () => {
    showDays(change((d) => d.date === "2026-12-24" ? { ...d, cloud: none, local: none } : d));
    await screen.findByTestId("hero-list");
    local();
    fireEvent.click(document.querySelector('[data-date="2026-12-24"]')!);
    expect(screen.getByTestId("hero-list")).toHaveTextContent(/^Nothing counted/);
    expect(screen.getByTestId("hero-local").querySelectorAll("p")).toHaveLength(2);
  });

  it("keeps an unknown local model without price and without zero", async () => {
    showDays(change((d) => ({ ...d, local: { tokens: 1_000_000, list_usd: null } })));
    await screen.findByTestId("hero-list");
    local();
    expect(screen.getByTestId("hero-list")).toHaveTextContent(/^no price/);
    expect(screen.getByTestId("hero-list")).not.toHaveTextContent(/\$0\.00/);
    expect(screen.queryByTestId("hero-change")).toBeNull();
    fireEvent.click(document.querySelector('[data-date="2026-12-24"]')!);
    expect(said()).toMatch(/no price$/);
  });

  it("shows incomplete on Local before the complete date", async () => {
    showDays(overview({ complete_since: "2026-12-23" }));
    await screen.findByTestId("hero-list");
    local();
    fireEvent.click(document.querySelector('[data-date="2026-12-22"]')!);
    expect(screen.getByTestId("hero-incomplete")).toHaveTextContent("incomplete");
  });

  it("compares Local price with the previous Local period", async () => {
    showDays(change((d, i) => ({ ...d, local: { tokens: 1_000_000, list_usd: i < 7 ? 1 : 1.5 } })));
    await screen.findByTestId("hero-list");
    local();
    expect(screen.getByTestId("hero-change")).toHaveTextContent("+50% on last week");
    fireEvent.click(document.querySelector('[data-date="2026-12-24"]')!);
    expect(said()).toMatch(/\$1\.50$/);
  });
});

// Recorded from the real route with invented numbers (backend/tests/test_insights_page_contract.py).
const RECORDED = { off: recorded.overview_off, on: recorded.overview_on, member: recorded.overview_member };

describe.each(Object.keys(RECORDED) as (keyof typeof RECORDED)[])("recorded answer: %s", (name) => {
  const data = RECORDED[name].answer as unknown as UsageOverview;

  it.each(METRICS)("on %s the lines under Where from are the big number", async (metric) => {
    show(data);
    await screen.findByTestId("hero-list");
    fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: { all: "All", cloud: "Cloud", local: "Local" }[metric] }));
    // Only the lines a person sees count, each with the numbers it shows.
    const lines = within(document.querySelector<HTMLElement>("[data-region=sources]")!).getAllByTestId(/^source-/).map((line) => {
      const source = data.sources.find((s) => `source-${s.id}` === line.dataset.testid)!;
      const sides: UsageSlice[] = metric === "all" ? [source.cloud, source.local] : [source[metric]];
      const usd = sides.some((s) => s.list_usd !== null) ? sides.reduce((a, s) => a + (s.list_usd ?? 0), 0) : null;
      const tokens = sides.reduce((a, s) => a + s.tokens, 0);
      expect(line).toHaveTextContent(`${formatTokens(tokens, "en")}${usd === null ? "no price" : formatMoney(usd, "en")}`);
      return { tokens, usd: usd ?? 0 };
    });
    const tokens = lines.reduce((a, l) => a + l.tokens, 0);
    const usd = lines.reduce((a, l) => a + l.usd, 0);
    expect(screen.getByTestId("hero-list")).toHaveTextContent(`${formatMoney(usd, "en")}list price`);
    if (metric !== "all") expect(screen.getByTestId(`hero-${metric}`)).toHaveTextContent(`${formatTokens(tokens, "en")}answer tokens`);
  });
});

describe("the real answer", () => {
  it("says behind the i that the boxes' price is estimated, and nothing about it on the page", async () => {
    const { container } = show(recorded.overview_on.answer as unknown as UsageOverview);
    await screen.findByTestId("hero-list");
    expect(container).not.toHaveTextContent(/estimated/i);
    expect(await openInfo()).toHaveTextContent("Not a bill. Estimated for boxes directly.");
  });

  it("names the day since when the boxes' model is known, without calling the days after it exact", async () => {
    const data = structuredClone(recorded.overview_on.answer) as unknown as UsageOverview;
    data.box_models_known_since = "2026-12-22";
    show(data);
    await screen.findByTestId("hero-list");
    expect(await openInfo()).toHaveTextContent("Not a bill. Estimated for boxes directly, model known since December 22.");
  });

  it("speaks of the time before when nothing of this week is estimated", async () => {
    const data = structuredClone(recorded.overview_on.answer) as unknown as UsageOverview;
    data.box_models_known_since = "2026-12-01";
    data.sources.find((s) => s.id === "boxes")!.estimate = null;
    show(data);
    await screen.findByTestId("hero-list");
    expect(await openInfo()).toHaveTextContent("Not a bill. Estimated for boxes directly before December 1.");
  });

  it("names a box model without a price that only read, and leads to the price", async () => {
    useAppStore.setState({ currentUser: { id: "1", email: "a@b.c", name: "A", role: "admin" } as never });
    const data = structuredClone(recorded.overview_on.answer) as unknown as UsageOverview;
    data.sources.find((s) => s.id === "boxes")!.estimate = { inferred_usd: 0, cache_guessed_usd: 0, unpriced_tokens: 5_000 };
    data.models = [...data.models.filter((m) => m.list_usd !== null), { model: "box-model-x", name: null, where: "local", tokens: 0, list_usd: null }];
    show(data);
    await screen.findByTestId("hero-list");
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("No pricebox model x. Missing from the list price.");
    expect(within(sheet).getByRole("link", { name: "Add a price" })).toBeInTheDocument();
  });

  it("does not say estimated when every price is exact, and names a part without one", async () => {
    const data = structuredClone(recorded.overview_on.answer) as unknown as UsageOverview;
    data.sources.find((s) => s.id === "boxes")!.estimate = { inferred_usd: 0, cache_guessed_usd: 0, unpriced_tokens: 5 };
    data.models = data.models.filter((m) => m.list_usd !== null);
    data.box_models_known_since = null;
    show(data);
    await screen.findByTestId("hero-list");
    const sheet = await openInfo();
    expect(sheet).not.toHaveTextContent("Estimated");
    expect(sheet).toHaveTextContent("No pricePart of boxes directly. Missing from the list price.");
    expect(within(sheet).queryByRole("link", { name: "Add a price" })).toBeNull();
  });

  it("gives the usage nobody knows the model of a word, and no price to add for it", async () => {
    useAppStore.setState({ currentUser: { id: "1", email: "a@b.c", name: "A", role: "admin" } as never });
    const data = recorded.overview_on.answer as unknown as UsageOverview;
    show({ ...data, models: data.models.filter((m) => m.model !== "new-model-without-price") });
    expect(await screen.findByTestId("model-unknown")).toHaveTextContent(/^Unknown model.*no price$/);
    const sheet = await openInfo();
    expect(sheet).toHaveTextContent("No priceUnknown model. Missing from the list price.");
    expect(within(sheet).queryByRole("link", { name: "Add a price" })).toBeNull();
  });

  it("shows benchmarks under Local with what ran on the own boxes", async () => {
    show(recorded.overview_on.answer as unknown as UsageOverview);
    await screen.findByTestId("hero-list");
    fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: "Local" }));
    fireEvent.click(screen.getByTestId("source-services"));
    const local = recorded.overview_on.answer.sources.find((s) => s.id === "services")!.local;
    expect(screen.getByTestId("service-bench")).toHaveTextContent(`Benchmarks${formatTokens(local.tokens, "en")}`);
    expect(screen.queryByTestId("service-voice")).toBeNull();
  });

  it("tells a member nothing about paid money or the way to the switch", async () => {
    useAppStore.setState({ currentUser: { id: "2", email: "b@b.c", name: "B", role: "viewer" } as never });
    show(recorded.overview_member.answer as unknown as UsageOverview);
    await screen.findByTestId("hero-list");
    expect(screen.queryByTestId("hero-paid")).toBeNull();
    const sheet = await openInfo();
    expect(sheet).not.toHaveTextContent("Paid");
    expect(within(sheet).queryByRole("link")).toBeNull();
  });
});

describe("what the list price is made of", () => {
  const row = (kind: string) => screen.queryByTestId(`split-${kind}`);

  it("shows the four kinds, and they follow the switch", async () => {
    show(mkOverview());
    expect(await screen.findByTestId("hero-list")).toHaveTextContent("$1,584");
    expect(row("answer")).toHaveTextContent("Answers20.8M$247");
    expect(row("fresh")).toHaveTextContent("Read fresh29.1M$8.88");
    expect(row("cache_read")).toHaveTextContent("Read from cache3.0B$478");
    expect(row("cache_write")).toHaveTextContent("Written to cache174M$850");
    fireEvent.click(within(screen.getByTestId("bar")).getByRole("radio", { name: "Local" }));
    expect(row("cache_read")).toHaveTextContent("620M$8.68");
    expect(row("cache_write")).toBeNull();
  });

  it("adds up to the number at the top under every position of the switch", () => {
    const data = mkOverview();
    for (const metric of METRICS) {
      const top = pick(weekSoFar(data.days).now, metric);
      const rows = splitRows(data.models, metric)!;
      expect(rows.reduce((a, r) => a + (r.list_usd ?? 0), 0)).toBeCloseTo(top.list_usd!, 6);
      expect(Math.abs(rows.find((r) => r.kind === "answer")!.tokens - top.tokens)).toBeLessThan(10);
    }
  });

  it("opens a model by its name: each kind with its price, both cache prices apart", async () => {
    show(mkOverview());
    const opus = await screen.findByRole("button", { name: /^Opus 5\.6/ });
    expect(screen.queryByTestId("part-answer")).toBeNull();
    fireEvent.click(opus);
    expect(opus).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("part-answer")).toHaveTextContent("Answers10.0M tokens · $20.00 per 1M$200");
    expect(screen.getByTestId("part-cache_write_1h")).toHaveTextContent("kept 1 hour · 50.0M tokens · $8.00 per 1M$400");
    expect(screen.getByTestId("part-cache_write_5m")).toHaveTextContent("kept 5 min · 60.0M tokens · $5.00 per 1M$300");
    fireEvent.click(opus);
    expect(screen.queryByTestId("part-answer")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Sonnet 5\.5/ }));
    expect(screen.getByTestId("part-cache_write_5m")).not.toHaveTextContent("kept");
  });

  it("shows no price for a kind that was paid at two prices", async () => {
    const at = (usd: number) => [{ kind: "answer" as const, tokens: 1_000_000, usd_per_million: usd, list_usd: usd }];
    const both = { model: "m-1", name: "Both", tokens: 1_000_000 };
    show(mkOverview([
      { ...both, where: "cloud", list_usd: 3, parts: at(3) },
      { ...both, where: "local", list_usd: 1, parts: at(1) },
    ]));
    fireEvent.click(await screen.findByRole("button", { name: /^Both/ }));
    expect(screen.getByTestId("part-answer")).toHaveTextContent(/^Answers2\.0M tokens\$4\.00$/);
  });

  it("never turns a missing price into a zero", async () => {
    show(mkOverview([mkModel("unknown", "local", { answer: [0.2, null], fresh: [3, null] })]));
    fireEvent.click(await screen.findByRole("button", { name: /^Unknown model.*no price/ }));
    expect(screen.getByTestId("part-fresh")).toHaveTextContent(/^Read fresh3\.0M tokens$/);
    expect(row("fresh")).toHaveTextContent(/^Read fresh3\.0M$/);
  });

  it("shows no split when one model has none, and that model opens nothing", async () => {
    const data = mkOverview();
    data.models = data.models.map((m, i) => (i === 0 ? { ...m, parts: undefined } : m));
    show(data);
    expect(await screen.findByTestId("hero-list")).toHaveTextContent("$1,584");
    expect(screen.queryByTestId("cost-split")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Opus/ })).toBeNull();
  });
});

it("writes tokens in one form, at every border", () => {
  const values = [0, 840, 999, 1_000, 12_345, 99_999, 100_000, 203_527, 949_999, 950_000, 2_000_000, 28_240_000, 99_960_000, 174_000_000, 1_250_000_000];
  const forms = (locale: string) => values.map((n) => formatTokens(n, locale).replace(/\u00a0/g, " "));
  expect(forms("en")).toEqual(["0", "840", "999", "1K", "12K", "100K", "0.1M", "0.2M", "0.9M", "1.0M", "2.0M", "28.2M", "100M", "174M", "1.3B"]);
  expect(forms("de")).toEqual(["0", "840", "999", "1 Tsd.", "12 Tsd.", "100 Tsd.", "0,1 Mio.", "0,2 Mio.", "0,9 Mio.", "1,0 Mio.", "2,0 Mio.", "28,2 Mio.", "100 Mio.", "174 Mio.", "1,3 Mrd."]);
});
