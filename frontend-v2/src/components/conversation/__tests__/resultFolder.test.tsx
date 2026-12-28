import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, command, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";

vi.unmock("next-intl");

type PlaceFile = { path: string; size: number; modified: string };

const listing = vi.hoisted(() => ({
  calls: 0,
  files: [] as PlaceFile[],
  truncated: false,
  fails: false,
}));
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  listPlaceFiles: async () => {
    listing.calls += 1;
    if (listing.fails) throw new Error("network");
    return { files: listing.files, truncated: listing.truncated };
  },
  readPlaceFile: async (_chat: string, path: string) => new Blob([path.endsWith(".html") ? "<!doctype html><title>Weather</title><h1>13°</h1>" : "text"]),
  resultViewUrl: async () => "/api/v1/chat-view/cv1.a.b/x",
}));
vi.mock("../useScreen", () => ({
  useScreen: () => ({ frame: null, state: null, pointer: null, connection: "open" as const }),
}));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => true }));

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { closeComputer, forgetComputerViews } = await import("@/lib/chatCore/computerWindow");

const place = (): ChatPlace => ({ state: "paused", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null });
const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const wrap = (node: React.ReactNode) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
      {node}
    </NextIntlClientProvider>
  </QueryClientProvider>
);
const file = (path: string, modified: string): PlaceFile => ({ path, size: 5, modified });

function endedChat() {
  server.state = state(1, { place: place() });
  server.write("m1", said("make a chart", "x1"), { turn: "T1" });
  server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
  server.write("c1", command("python chart.py", "done"), { turn: "T1" });
  server.write("a1", answer("Done."), { turn: "T1" });
}

beforeEach(() => {
  closeComputer();
  forgetComputerViews();
  vi.useFakeTimers({ now: Date.parse(stamp(60)), shouldAdvanceTime: true });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
  });
  window.localStorage.clear();
  listing.calls = 0;
  listing.files = [];
  listing.truncated = false;
  listing.fails = false;
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});

afterEach(() => {
  closeComputer();
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("results from the folder listing", () => {
  it("a turn that only ran a command gets its card from the folder listing", async () => {
    listing.files = [file("chart.txt", stamp(10))];
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const open = screen.getByRole("button", { name: "Open chart.txt" });
    const card = open.closest('[data-region="result-card"]')!;
    expect(card).toHaveTextContent("chart.txt");
    expect(within(card as HTMLElement).queryByRole("button", { name: /Changes/ })).toBeNull();
  });

  it("a copy with the same page title still has a name of its own", async () => {
    listing.files = [file("w.html", stamp(10)), file("w-copy.html", stamp(30))];
    endedChat();
    server.write("m2", said("copy it", "x2"), { turn: "T2", ts: stamp(25) });
    server.write("t2", turn("ended", { message: "x2", ended_at: stamp(40) }), { turn: "T2", ts: stamp(25) });
    server.write("c2", command("cp w.html w-copy.html", "done"), { turn: "T2", ts: stamp(26) });
    server.write("a2", answer("Copied."), { turn: "T2", ts: stamp(27) });
    render(wrap(<ConversationView chatId="c" />));
    for (let i = 0; i < 6; i++) await tick();
    const cards = document.querySelectorAll('[data-region="result-card"]');
    expect(cards).toHaveLength(2);
    const names = [...cards].map((c) => c.querySelector("[data-card-open]")!.getAttribute("aria-label"));
    expect(cards[0]).toHaveTextContent("Weather");
    expect(new Set(names).size).toBe(2);
  });

  it("reads once, then reads again about 2 s after the turn ended", async () => {
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    expect(listing.calls).toBe(1);
    listing.files = [file("late.txt", new Date(Date.parse(stamp(20)) + 500).toISOString())];
    await tick(1900);
    expect(listing.calls).toBe(1);
    await tick(150);
    expect(listing.calls).toBe(2);
    await tick();
    expect(screen.getByRole("button", { name: "Open late.txt" })).toBeInTheDocument();
  });

  it("a later read that fails takes nothing away: the card stays", async () => {
    endedChat();
    listing.files = [file("chart.html", stamp(10))];
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(screen.getByRole("button", { name: "Open Weather, chart.html" })).toBeInTheDocument();
    listing.fails = true;
    const before = listing.calls;
    await tick(2500);
    await tick();
    expect(listing.calls).toBeGreaterThan(before);
    expect(screen.getByRole("button", { name: "Open Weather, chart.html" })).toBeInTheDocument();
  });

  it("a turn that waited counts from when it began", async () => {
    server.state = state(1, { place: place() });
    server.write("m1", said("make a chart", "x1"), { turn: "T1" });
    server.write("t1", turn("ended", { message: "x1", ts: stamp(15), began: stamp(5), ended_at: stamp(20) }), { turn: "T1" });
    server.write("a1", answer("Done."), { turn: "T1" });
    listing.files = [file("chart.html", stamp(10))];
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(screen.getByRole("button", { name: "Open Weather, chart.html" })).toBeInTheDocument();
  });

  it("never reads again while no turn has ended", async () => {
    server.state = state(1, { place: place() });
    server.write("m1", said("working", "x1"), { turn: "T1" });
    server.write("t1", turn("running", { message: "x1" }), { turn: "T1" });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    expect(listing.calls).toBe(1);
    await tick(5000);
    expect(listing.calls).toBe(1);
  });

  it("drops the later read when the chat closes", async () => {
    endedChat();
    const view = render(wrap(<ConversationView chatId="c" />));
    await tick();
    expect(listing.calls).toBe(1);
    view.unmount();
    await tick(3000);
    expect(listing.calls).toBe(1);
  });

  it("a cut list reaches the choice: no position, and the heading claims no count", async () => {
    listing.truncated = true;
    listing.files = [file("a.txt", stamp(10)), file("b.txt", stamp(12))];
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(screen.getByTestId("computer-toggle"));
    await tick();
    await tick();
    const panel = screen.getByRole("complementary", { name: en.conversation.computer.title });
    const name = within(panel).getByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(within(panel).queryByTestId("result-position")).toBeNull();
    await act(async () => fireEvent.click(name));
    expect(await screen.findByRole("dialog", { name: "Newest results" })).toBeInTheDocument();
  });
});
