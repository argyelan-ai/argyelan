/** Insights: a click on a day or a week filters the whole page (made-up numbers, today is Wed 2026-12-30). */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { USER_INFO_KEY, api } from "@/lib/api";
import { useAppStore } from "@/lib/store";
import { browserTimeZone, formatMoney, formatPercent, isoWeek, knownPeriod, localShare, periodTotals, pick, sourceRows, modelRows, sum, type Period, type UsageOverview } from "@/lib/insights";
import { mkAnswer } from "@/lib/__tests__/usageFixtures";
import recorded from "@/lib/__tests__/recorded/insights.json";

vi.mock("@/components/layout/AppShell", () => ({ default: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));

import InsightsPage from "../page";

type Range = { from: string; to: string } | undefined;
let answer: (range: Range) => Promise<UsageOverview>;

/** The periods asked for so far, in order; undefined: this week. */
const asked = () => vi.mocked(api.intelligence.overview).mock.calls.map((c) => c[3]);

async function show(url = "/insights", queries: object = { retry: false }, client = new QueryClient({ defaultOptions: { queries: { retryDelay: 1, ...queries } } })) {
  window.history.replaceState(null, "", url);
  vi.spyOn(api.intelligence, "overview").mockImplementation((_d, _w, _tz, range) => answer(range));
  render(<QueryClientProvider client={client}><InsightsPage /></QueryClientProvider>);
  await screen.findByTestId("period-head");
}
const cell = (date: string) => screen.getByTestId("heatmap-grid-52").querySelector(`[data-date="${date}"]`)!;
const bar = (week: number) => screen.getByRole("button", { name: new RegExp(`^Week ${week}: \\d`) });
const heading = () => within(screen.getByTestId("period-head")).getByRole("heading").textContent;
const price = () => screen.getByTestId("hero-list").querySelector("p")!.textContent;
const lists = () => screen.getByTestId("insights-lists");
const money = (range: Range) => formatMoney(pick(sum(mkAnswer(range).sources), "all").list_usd!, "en");
const DAY = { from: "2026-12-17", to: "2026-12-17" };
const WEEK = { from: "2026-12-14", to: "2026-12-20" };

beforeEach(() => {
  vi.restoreAllMocks();
  useAppStore.setState({ currentUser: null });
  answer = async (range) => mkAnswer(range);
});

describe("picking a day or a week", () => {
  it("shows the day everywhere, and the same click takes it back", async () => {
    await show();
    fireEvent.click(cell(DAY.from));
    expect(heading()).toBe("Thu, Dec 17");
    expect(price()).toBe(`${money(DAY)}list price`);
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    const terminal = mkAnswer(DAY).sources[0];
    expect(screen.getByTestId("source-terminal")).toHaveTextContent(formatMoney(terminal.cloud.list_usd!, "en"));
    expect(screen.getByTestId("hero-change")).toHaveTextContent("on the day before");
    expect(window.location.search).toBe("?day=2026-12-17");
    fireEvent.click(cell(DAY.from));
    expect(heading()).toBe("This week");
    expect(window.location.search).toBe("");
    expect(price()).toBe(`${money(undefined)}list price`);
  });

  it("shows the week of a bar; the bar of this week and the way back return", async () => {
    await show();
    fireEvent.click(bar(51));
    expect(heading()).toMatch(/^Week 51 · Dec 14\s–\s20$/);
    expect(bar(51)).toHaveAttribute("aria-pressed", "true");
    expect(price()).toBe(`${money(WEEK)}list price`);
    expect(screen.getByTestId("hero-change")).toHaveTextContent("on the week before");
    fireEvent.click(bar(53));
    expect(heading()).toBe("This week");
    fireEvent.click(bar(51));
    fireEvent.click(screen.getByRole("button", { name: "This week" }));
    expect(heading()).toBe("This week");
    expect(screen.queryByRole("button", { name: "This week" })).toBeNull();
  });

  it("keeps the pick under Cloud and Local, and over a reload", async () => {
    await show("/insights?day=2026-12-17");
    expect(heading()).toBe("Thu, Dec 17");
    fireEvent.click(screen.getByRole("radio", { name: "Local" }));
    expect(heading()).toBe("Thu, Dec 17");
    await waitFor(() => expect(screen.queryByTestId("source-terminal")).toBeNull());
  });

  it("does not repeat the day below the map: the arrows name where they lead", async () => {
    await show();
    expect(screen.getByTestId("heatmap-day")).toHaveTextContent("Dec 30");
    fireEvent.click(cell(DAY.from));
    expect(screen.getByTestId("heatmap-day").textContent).toBe("Dec 16Dec 18");
    fireEvent.click(screen.getByRole("button", { name: "Day after: Dec 18" }));
    expect(heading()).toBe("Fri, Dec 18");
    fireEvent.click(bar(52));
    fireEvent.click(screen.getByRole("button", { name: "Week after: Week 53" }));
    expect(heading()).toBe("This week");
  });

  it("works by keyboard: arrows move, Enter picks, Esc takes it back", async () => {
    await show();
    bar(53).focus();
    await userEvent.keyboard("{ArrowLeft}{ArrowLeft}");
    expect(bar(51)).toHaveFocus();
    expect(heading()).toBe("This week");
    await userEvent.keyboard("{Enter}");
    expect(heading()).toMatch(/^Week 51/);
    within(screen.getByTestId("heatmap-grid-52")).getByRole("button").focus();
    await userEvent.keyboard("{ArrowUp}{ArrowLeft}{Enter}"); // Sun 20 → Sat 19 → Sat 12
    expect(heading()).toBe("Sat, Dec 12");
    await userEvent.keyboard("{Escape}");
    expect(heading()).toBe("This week");
  });

  it("closes the sheet with the first Esc and keeps the pick", async () => {
    await show("/insights?day=2026-12-17");
    fireEvent.click(screen.getByRole("button", { name: "About the numbers" }));
    await screen.findByTestId("insights-info-sheet");
    await userEvent.keyboard("{Escape}");
    expect(heading()).toBe("Thu, Dec 17");
  });
});

it("leaves Esc to whatever lies over the page", async () => {
  await show("/insights?day=2026-12-17");
  const palette = document.body.appendChild(document.createElement("div"));
  palette.setAttribute("role", "dialog");
  await userEvent.keyboard("{Escape}");
  expect(heading()).toBe("Thu, Dec 17");
  palette.remove();
  await userEvent.keyboard("{Escape}");
  expect(heading()).toBe("This week");
});

describe("what is said about a pick", () => {
  const share = (range: Range) => formatPercent(localShare(sum(mkAnswer(range).sources))!, "en");

  it("gives the marked bar its week's share while the number above is the day's", async () => {
    await show("/insights?day=2026-12-17");
    expect(share(DAY)).not.toBe(share(WEEK));
    expect(screen.getByTestId("hero-share")).toHaveTextContent(`${share(DAY)}on your own boxes`);
    expect(screen.getByTestId("hero-week-name")).toHaveTextContent(`Week 51: ${share(WEEK)}`);
    fireEvent.click(bar(51));
    expect(screen.getByTestId("hero-week-name").textContent).toBe("Week 51"); // its share stands above
    fireEvent.click(bar(51));
    expect(screen.queryByTestId("hero-week-name")).toBeNull();
  });

  it("dims the legend with the map", async () => {
    await show();
    const step = () => (screen.getByText("less").parentElement!.children[1] as HTMLElement).style.opacity;
    expect(step()).toBe("1");
    fireEvent.click(cell(DAY.from));
    expect(step()).toBe(cell("2026-12-16").getAttribute("opacity"));
  });

  it("shows no list and no second zero for a day without anything", async () => {
    await show("/insights?day=2026-12-25");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(screen.getByTestId("hero-paid")).toHaveTextContent("$0.00paid");
    expect(lists()).toBeEmptyDOMElement();
  });

  it("keeps the line of a bill on a day nothing was written, without names for empty columns", async () => {
    answer = async (range) => ({ ...mkAnswer(range), ...(range ? { paid_week_usd: 0.4 } : {}) });
    await show("/insights?day=2026-12-25");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(screen.getByTestId("source-services")).toHaveTextContent("$0.40 paid");
    expect(lists()).not.toHaveTextContent("Answer tokens");
  });

  it("says behind the word what is missing, and Esc closes only that", async () => {
    answer = async (range) => {
      const data = mkAnswer(range);
      data.sources[2] = { ...data.sources[2], stale: true, measured_at: "2026-12-20T10:00:00Z" };
      return data;
    };
    await show("/insights?day=2026-10-08");
    fireEvent.click(screen.getByRole("button", { name: "incomplete" }));
    const why = await screen.findByRole("dialog");
    expect(why).toHaveTextContent("Before October 12 not every answer was counted.");
    expect(why).not.toHaveTextContent("Boxes");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(heading()).toBe("Thu, Oct 8");
    fireEvent.click(cell("2026-12-22"));
    fireEvent.click(screen.getByRole("button", { name: "incomplete" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent(/^incompleteBoxes: no data since Dec 20$/);
  });
});

describe("the numbers belong to the pick, whoever looks and whatever happens meanwhile", () => {
  const signIn = (id: string) => localStorage.setItem(USER_INFO_KEY, JSON.stringify({ id, email: `${id}@b.c`, name: id, role: id }));

  it("asks anew for the next account in the same tab, for this week and for a kept day", async () => {
    signIn("admin");
    const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 1, staleTime: 60_000 } } });
    await show("/insights?day=2026-12-17", {}, client);
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(screen.getByTestId("hero-paid")).toBeInTheDocument();
    cleanup();
    signIn("member");
    let let_go = () => {};
    const gate = new Promise<void>((done) => { let_go = done; });
    answer = async (range) => { await gate; return { ...mkAnswer(range), paid_week_usd: null, services: [], sources: mkAnswer(range).sources.slice(1) }; };
    vi.mocked(api.intelligence.overview).mockClear();
    render(<QueryClientProvider client={client}><InsightsPage /></QueryClientProvider>);
    // Not for a moment the numbers of the account before.
    expect(screen.getByTestId("insights-skeleton")).toBeInTheDocument();
    let_go();
    await screen.findByTestId("period-head");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(asked()).toEqual([undefined, DAY]);
    expect(document.body.textContent).not.toMatch(/paid|Terminal/i);
    localStorage.removeItem(USER_INFO_KEY);
  });

  const grown = (range: Range, at: string) => {
    const data = mkAnswer(range);
    return { ...data, generated_at: at, days: data.days.map((d) => (d.date === DAY.from ? { ...d, cloud: { tokens: d.cloud.tokens + 1_000_000, list_usd: d.cloud.list_usd! + 1_000 } } : d)) };
  };
  const more = () => `${formatMoney(pick(grown(undefined, "").days.find((d) => d.date === DAY.from)!, "all").list_usd!, "en")}list price`;

  it("follows a past day that grew: the head at once, the lists asked again, once", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 1 } } });
    await show("/insights?day=2026-12-17", {}, client);
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    const forDay = () => asked().filter(Boolean).length;
    expect(forDay()).toBe(1);
    let let_go = () => {};
    const gate = new Promise<void>((done) => { let_go = done; });
    answer = async (range) => { if (range) await gate; return grown(range, range ? "2026-12-30T17:10:01Z" : "2026-12-30T17:10:00Z"); };
    await act(() => client.refetchQueries({ predicate: (q) => q.queryKey.at(-1) === browserTimeZone() }));
    await waitFor(() => expect(price()).toBe(more())); // the gate is still shut: from the map's own answer
    await waitFor(() => expect(forDay()).toBe(2));
    let_go();
    await act(async () => {});
    expect(price()).toBe(more());
    expect(forDay()).toBe(2);
  });

  it("does not ask again for a past day that stayed the same, and says so when the new numbers do not come", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 1 } } });
    await show("/insights?day=2026-12-17", {}, client);
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    const week = () => act(() => client.refetchQueries({ predicate: (q) => q.queryKey.at(-1) === browserTimeZone() }));
    answer = async () => ({ ...mkAnswer(), generated_at: "2026-12-30T17:10:00Z" });
    await week();
    await act(() => new Promise((done) => setTimeout(done, 50)));
    expect(asked().filter(Boolean)).toHaveLength(1);
    answer = async (range) => { if (range) throw new Error("boom"); return grown(undefined, "2026-12-30T17:20:00Z"); };
    await week();
    expect(await screen.findByTestId("insights-lists-failed")).toBeInTheDocument();
    expect(price()).toBe(more());
  });

  it("the sheet behind the i speaks of the picked days, and of none while their lists are missing", async () => {
    const unpriced = (range: Range) => ({
      ...mkAnswer(range),
      models: [{ model: range ? "day-model" : "week-model", name: range ? "Day Model" : "Week Model", where: "cloud" as const, tokens: 5, list_usd: null }],
      sources: mkAnswer(range).sources.map((s) => (s.id === "boxes" ? { ...s, estimate: range ? null : { inferred_usd: 1, cache_guessed_usd: 0, unpriced_tokens: 9 } } : s)),
    });
    let let_go = () => {};
    answer = (range) => (range?.from === DAY.from ? new Promise((done) => { let_go = () => done(unpriced(range)); }) : range ? Promise.reject(new Error("boom")) : Promise.resolve(unpriced(range)));
    await show();
    fireEvent.click(screen.getByRole("button", { name: "About the numbers" }));
    const sheet = () => screen.getByTestId("insights-info-sheet");
    expect(sheet()).toHaveTextContent("Week Model");
    expect(sheet()).toHaveTextContent("Estimated for boxes directly");
    fireEvent.click(cell(DAY.from));
    expect(sheet()).not.toHaveTextContent(/Week Model|Estimated/);
    await waitFor(() => expect(asked()).toHaveLength(2));
    await act(async () => let_go());
    await waitFor(() => expect(sheet()).toHaveTextContent("Day Model"));
    fireEvent.click(cell("2026-12-16"));
    await screen.findByTestId("insights-lists-failed");
    expect(sheet()).not.toHaveTextContent(/Week Model|Day Model|Estimated/);
  });

  it("steps the paid money back too while it is still that of the week", async () => {
    answer = (range) => (range ? new Promise(() => {}) : Promise.resolve(mkAnswer()));
    await show();
    expect(screen.getByTestId("hero-paid").className).not.toContain("opacity-40");
    fireEvent.click(cell(DAY.from));
    expect(screen.getByTestId("hero-paid").className).toContain("opacity-40");
  });

  it("takes no answer whose last day is another one", async () => {
    answer = async (range) => (range ? { ...mkAnswer(range), period: { from: range.from, to: "2026-12-19" } } : mkAnswer());
    await show("/insights?day=2026-12-17");
    expect(await screen.findByTestId("insights-lists-failed")).toBeInTheDocument();
  });

  it("carries the period's number in the line at the top once the big one is out of sight", async () => {
    let seen: IntersectionObserverCallback = () => {};
    vi.stubGlobal("IntersectionObserver", class { constructor(cb: IntersectionObserverCallback) { seen = cb; } observe() {} disconnect() {} });
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    try {
      await show("/insights?day=2026-12-17");
      const head = screen.getByTestId("period-head");
      expect(head).not.toHaveTextContent(money(DAY));
      act(() => seen([{ isIntersecting: false, boundingClientRect: { top: -50 } } as IntersectionObserverEntry], {} as IntersectionObserver));
      expect(money(DAY)).not.toBe(money(undefined));
      expect(head).toHaveTextContent(money(DAY));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("compares cloud with cloud and own boxes with own boxes", async () => {
    await show("/insights?day=2026-12-17");
    const change = (now: number, before: number) => {
      const by = now / before - 1;
      return by >= 1 ? `${Math.round(by + 1)}×` : `${by < 0 ? "−" : "+"}${Math.round(Math.abs(by) * 100)}%`;
    };
    const day = (date: string) => mkAnswer().days.find((d) => d.date === date)!;
    const [now, before] = [day("2026-12-17"), day("2026-12-16")];
    const cloud = change(now.cloud.list_usd!, before.cloud.list_usd!);
    expect(cloud).not.toBe(change(now.cloud.list_usd!, pick(before, "all").list_usd!));
    fireEvent.click(screen.getByRole("radio", { name: "Cloud" }));
    expect(screen.getByTestId("hero-change").textContent).toBe(`${cloud} on the day before`);
  });
});

describe("nothing moves under the finger", () => {
  const lines = () => screen.getByTestId("hero-list").querySelectorAll("li").length;

  it("keeps the four lines of the price on a day without any, and on Local the three it has", async () => {
    await show("/insights?day=2026-12-25");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(lines()).toBe(4);
    expect(screen.getByTestId("split-answer")).toHaveTextContent("Answers0$0.00");
    fireEvent.click(screen.getByRole("radio", { name: "Local" }));
    expect(screen.getByTestId("hero-local").querySelectorAll("li")).toHaveLength(3);
  });

  it("says 0 only where nothing was counted, never for a split nobody knows or that did not load", async () => {
    answer = async (range) => {
      if (range?.from === "2026-12-16") throw new Error("boom");
      const data = mkAnswer(range);
      return { ...data, models: data.models.map(({ parts: _parts, ...m }) => m) };
    };
    await show("/insights?day=2026-12-17");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(lines()).toBe(4);
    expect(screen.queryByTestId("cost-split")).toBeNull();
    fireEvent.click(cell("2026-12-16"));
    await screen.findByTestId("insights-lists-failed");
    expect(lines()).toBe(4);
    expect(screen.queryByTestId("cost-split")).toBeNull();
  });

  it("does not wait for the lists to say that there was nothing", async () => {
    answer = (range) => (range ? new Promise(() => {}) : Promise.resolve(mkAnswer()));
    await show();
    fireEvent.click(cell("2026-12-25"));
    expect(screen.getByTestId("split-answer")).toHaveTextContent("Answers0$0.00");
  });

  it("keeps the part of the screen the lists fill, so a short day does not scroll the page", async () => {
    await show();
    vi.spyOn(document.querySelector("main")!, "getBoundingClientRect").mockReturnValue({ bottom: 844 } as DOMRect);
    const below = lists().parentElement!;
    vi.spyOn(below, "getBoundingClientRect").mockReturnValue({ top: 500 } as DOMRect);
    fireEvent.click(cell("2026-12-25"));
    expect(below.style.minHeight).toBe("344px");
  });
});

describe("asking for a period", () => {
  it("shows the last pick when several come quickly, whatever is answered first, and ends the others", async () => {
    const open = new Map<string, () => void>();
    answer = (range) => (range ? new Promise((done) => open.set(range.from, () => done(mkAnswer(range)))) : Promise.resolve(mkAnswer()));
    await show();
    for (const date of ["2026-12-15", "2026-12-16", "2026-12-17"]) fireEvent.click(cell(date));
    await waitFor(() => expect(open.size).toBe(3));
    const signals = vi.mocked(api.intelligence.overview).mock.calls.slice(1).map((c) => c[4]!.aborted);
    expect(signals).toEqual([true, true, false]);
    await act(async () => { open.get("2026-12-17")!(); });
    await act(async () => { open.get("2026-12-15")!(); open.get("2026-12-16")!(); });
    expect(heading()).toBe("Thu, Dec 17");
    expect(lists()).toHaveAttribute("aria-busy", "false");
    expect(screen.getByTestId("source-terminal")).toHaveTextContent(formatMoney(mkAnswer(DAY).sources[0].cloud.list_usd!, "en"));
  });

  it("keeps a day that is over, and asks again for one that still runs", async () => {
    await show();
    for (const [date, times] of [[DAY.from, 1], ["2026-12-30", 2]] as const) {
      for (let i = 0; i < 2; i++) {
        fireEvent.click(cell(date));
        await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
        await act(async () => {}); // the request of a second visit runs behind the kept numbers
        fireEvent.click(cell(date));
      }
      expect(asked().filter((r) => r?.from === date)).toHaveLength(times);
    }
  });

  it("over midnight today becomes a day like any other, asked for once more with all its hours", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let now = "2026-12-30";
      answer = async (range) => mkAnswer(range, now);
      await show("/insights?day=2026-12-30");
      expect(heading()).toBe("Today");
      await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
      now = "2026-12-31";
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000 + 100));
      await waitFor(() => expect(heading()).toBe("Wed, Dec 30"));
      const forDay = () => asked().filter(Boolean).length;
      expect(forDay()).toBe(2);
      await act(() => vi.advanceTimersByTimeAsync(11 * 60_000));
      expect(forDay()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("over the end of the week this week is the new one, and a picked week stays", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let now = "2027-01-03"; // Sunday
      answer = async (range) => mkAnswer(range, now);
      await show("/insights?week=2026-12-21");
      now = "2027-01-04";
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000 + 100));
      await waitFor(() => expect(screen.getByRole("button", { name: "Week after: Week 53" })).toBeInTheDocument());
      expect(heading()).toMatch(/^Week 52 · Dec 21/);
      // Week 53 is over now, so it is a week to pick and not "this week" any more.
      fireEvent.click(screen.getByRole("button", { name: "Week after: Week 53" }));
      expect(heading()).toMatch(/^Week 53/);
    } finally {
      vi.useRealTimers();
    }
  });

  it("follows the address when the browser goes back or forward", async () => {
    await show();
    act(() => {
      window.history.replaceState(null, "", "/insights?week=2026-12-14");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(heading()).toMatch(/^Week 51/);
  });

  it("shows a member the day without a word about money paid", async () => {
    answer = async (range) => ({ ...mkAnswer(range), scope: "argyelan", complete_since: null, paid_week_usd: null, services: [] });
    await show("/insights?day=2026-12-17");
    await waitFor(() => expect(lists()).toHaveAttribute("aria-busy", "false"));
    expect(screen.queryByTestId("hero-paid")).toBeNull();
    expect(document.body.textContent).not.toMatch(/paid/i);
    expect(price()).toBe(`${money(DAY)}list price`);
  });
});

describe("for the keyboard and a screen reader", () => {
  it("says the pick and its number, also when it is taken back, and nothing on arriving", async () => {
    await show();
    const said = () => screen.getByTestId("period-head").querySelector("[aria-live]")!.textContent;
    expect(said()).toBe("");
    fireEvent.click(cell(DAY.from));
    expect(said()).toBe(`Thu, Dec 17: ${money(DAY)}`);
    await userEvent.keyboard("{Escape}");
    expect(said()).toBe(`This week: ${money(undefined)}`);
  });

  it("with a week picked no single day says that it is pressed, and Enter picks the day", async () => {
    await show("/insights?week=2026-12-14");
    const day = within(screen.getByTestId("heatmap-grid-52")).getByRole("button");
    expect(day).toHaveAccessibleName(/^Sun, Dec 20/);
    expect(day).toHaveAttribute("aria-pressed", "false");
    act(() => day.focus());
    await userEvent.keyboard("{Enter}");
    expect(heading()).toBe("Sun, Dec 20");
  });

  it("names every bar and the day in focus, with their state", async () => {
    await show("/insights?day=2026-12-17");
    expect(bar(51)).toHaveAttribute("aria-pressed", "false"); // the day is picked, not its week
    const map = within(screen.getByTestId("heatmap-grid-52"));
    const day = map.getByRole("button");
    expect(day).toHaveAccessibleName(/^Thu, Dec 17: .+ answer tokens$/);
    expect(day).toHaveAttribute("aria-pressed", "true");
    day.focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(map.getByRole("button")).toHaveFocus();
    expect(map.getByRole("button")).toHaveAccessibleName(/^Fri, Dec 18: /);
    expect(map.getByRole("button")).toHaveAttribute("aria-pressed", "false");
    expect(heading()).toBe("Thu, Dec 17");
  });

  it("is one stop for the bars and one for the map", async () => {
    await show();
    const stops = (root: Element) => [...root.querySelectorAll("button, [tabindex]")].filter((e) => (e as HTMLElement).tabIndex === 0).length;
    expect(stops(screen.getByTestId("hero-weeks"))).toBe(1);
    expect(stops(screen.getByTestId("heatmap-grid-52"))).toBe(1);
  });

  it("keeps the focus on the line when the way back goes away", async () => {
    await show("/insights?day=2026-12-17");
    fireEvent.click(screen.getByRole("button", { name: "This week" }));
    expect(screen.getByRole("heading", { name: "This week" })).toHaveFocus();
  });
});

describe("when the numbers are not there", () => {
  it("steps the old lists back while the new ones load, the head is right at once", async () => {
    answer = (range) => (range ? new Promise(() => {}) : Promise.resolve(mkAnswer()));
    await show();
    fireEvent.click(cell(DAY.from));
    expect(price()).toBe(`${money(DAY)}list price`);
    expect(lists()).toHaveAttribute("aria-busy", "true");
    expect(screen.getByTestId("source-terminal")).toHaveTextContent(formatMoney(mkAnswer().sources[0].cloud.list_usd!, "en"));
  });

  it("never shows this week's lists as the day's, not from a failed request and not from an older server", async () => {
    let old = false;
    answer = async (range) => {
      if (!range) return mkAnswer();
      if (!old) throw new Error("boom");
      const { period: _none, ...rest } = mkAnswer();
      return rest;
    };
    await show("/insights?day=2026-12-17");
    const failed = async (times: number) => {
      await waitFor(() => expect(asked().filter(Boolean)).toHaveLength(times));
      expect(await screen.findByTestId("insights-lists-failed")).toHaveTextContent("Could not load the numbers.");
      expect(screen.queryByTestId("insights-lists")).toBeNull();
      expect(price()).toBe(`${money(DAY)}list price`);
    };
    await failed(2);
    old = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await failed(3); // an older server is not asked twice
    answer = async (range) => mkAnswer(range);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("source-terminal")).toBeInTheDocument();
  });

  it("says nothing counted on an empty day, without a price or a comparison, nor on the day after it", async () => {
    await show("/insights?day=2026-12-25");
    expect(price()).toBe("Nothing counted");
    expect(screen.queryByTestId("hero-change")).toBeNull();
    fireEvent.click(cell("2026-12-26"));
    expect(price()).toContain("list price");
    expect(screen.queryByTestId("hero-change")).toBeNull();
  });

  it.each(["day=2031-01-01", "day=2019-01-01", "day=2026-02-31", "day=yesterday", "day=", "week=2026-12-15", "week=2026-12-28", "week=2027-01-04", "week=2020-01-06", "week=2026-13-45"])(
    "shows this week for an address that names no period of the page (%s), without a word about it", async (query) => {
      await show(`/insights?${query}`);
      expect(heading()).toBe("This week");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(asked()).toEqual([undefined]);
      // The page still works from there.
      fireEvent.click(cell(DAY.from));
      expect(window.location.search).toBe("?day=2026-12-17");
    },
  );

  it("asks an older server once, and a failing one twice", async () => {
    let known = false;
    answer = async (range) => {
      if (!range) return mkAnswer();
      if (known) throw new Error("boom");
      const { period: _none, ...rest } = mkAnswer();
      return rest;
    };
    await show("/insights?day=2026-12-17", {});
    await screen.findByTestId("insights-lists-failed");
    expect(asked().filter(Boolean)).toHaveLength(1);
    known = true;
    fireEvent.click(cell("2026-12-16"));
    await waitFor(() => expect(asked().filter((r) => r?.from === "2026-12-16")).toHaveLength(2));
    expect(await screen.findByTestId("insights-lists-failed")).toBeInTheDocument();
  });
});

describe("the numbers of a period", () => {
  const days = mkAnswer().days;
  const day = (date: string): Period => ({ kind: "day", date });

  it("agree: days, sources and models of a picked period are one sum", () => {
    for (const range of [undefined, DAY, WEEK, { from: "2026-12-25", to: "2026-12-25" }]) {
      const data = mkAnswer(range);
      const period: Period | null = range ? { kind: range.from === range.to ? "day" : "week", date: range.from } : null;
      const head = pick(periodTotals(data.days, period, null, null).now, "all");
      for (const rows of [sourceRows(data, "all").map((r) => r.slice), modelRows(data.models, "all")]) {
        expect(rows.reduce((a, r) => a + r.tokens, 0)).toBe(head.tokens);
        expect(rows.reduce((a, r) => a + (r.list_usd ?? 0), 0)).toBeCloseTo(head.list_usd ?? 0, 4);
      }
    }
  });

  it("compare only what can be compared", () => {
    expect(periodTotals(days, day("2026-12-17"), null, null).before).not.toBeNull();
    expect(periodTotals(days, day("2026-12-30"), null, null).before).toBeNull(); // today still runs
    expect(periodTotals(days, day(days[0].date), null, null).before).toBeNull(); // nobody sent the day before it
    expect(periodTotals(days, day(days[1].date), null, null).before).not.toBeNull();
    expect(periodTotals(days, day("2026-12-17"), "2026-12-17", null)).toMatchObject({ before: null, incomplete: false });
    expect(periodTotals(days, day("2026-12-16"), "2026-12-17", null)).toMatchObject({ before: null, incomplete: true });
    expect(periodTotals(days, day("2026-12-17"), null, "2026-12-17")).toMatchObject({ before: null, incomplete: true });
  });

  it("know the running week as no pick, and count weeks as the calendar does", () => {
    expect(knownPeriod(days, { kind: "week", date: "2026-12-28" })).toBeNull();
    expect(knownPeriod(days, { kind: "week", date: "2026-12-15" })).toBeNull();
    expect(knownPeriod(days, { kind: "week", date: "2026-12-21" })).not.toBeNull();
    expect([isoWeek("2026-12-28"), isoWeek("2025-12-29"), isoWeek("2027-01-04")]).toEqual([53, 1, 1]);
  });

  it("the server's recorded answer for a period adds up to its days, as the page reads them", () => {
    const data = recorded.overview_period.answer as unknown as UsageOverview;
    const { from, to } = data.period!;
    const days = sum(data.days.filter((d) => d.date >= from && d.date <= to));
    const sources = sum(data.sources);
    for (const side of ["cloud", "local"] as const) expect(sources[side].tokens).toBe(days[side].tokens);
    expect(days.cloud.tokens + days.local.tokens).toBeGreaterThan(0);
  });

  it("read a recorded answer of the server: without a choice it names no period", () => {
    const data = recorded.overview_off.answer as unknown as UsageOverview;
    expect(data.period).toBeNull();
    const last = data.days[data.days.length - 2];
    expect(periodTotals(data.days, day(last.date), null, null).now.cloud.tokens).toBe(last.cloud.tokens);
  });
});
