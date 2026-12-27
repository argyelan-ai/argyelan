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
const spy = vi.hoisted(() => ({ withListed: 0 }));
vi.mock("@/lib/chatCore/result", async (real) => {
  const r = await real<typeof import("@/lib/chatCore/result")>();
  return { ...r, withListed: (...a: Parameters<typeof r.withListed>) => ((spy.withListed += 1), r.withListed(...a)) };
});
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

const many = (n: number) => Array.from({ length: n }, (_, i) => file(`shots/shot-${String(i).padStart(3, "0")}.png`, stamp(10)));

describe("a turn that made very many files", () => {
  it("the card lists three more files, then one quiet line that opens the choice", async () => {
    listing.files = many(500);
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const card = document.querySelector('[data-region="result-card"]') as HTMLElement;
    expect(card.querySelectorAll("li")).toHaveLength(3);
    const more = within(card).getByRole("button", { name: "and 496 more" });
    await act(async () => fireEvent.click(more));
    await tick();
    await tick();
    const list = await screen.findByRole("dialog", { name: "500 results in this chat" });
    expect(within(list).getAllByRole("button")).toHaveLength(500);
  });

  it("the files are not matched to turns again while an answer grows", async () => {
    listing.files = many(20);
    endedChat();
    server.write("m2", said("more", "x2"), { turn: "T2", ts: stamp(30) });
    server.write("t2", turn("running", { message: "x2" }), { turn: "T2", ts: stamp(30) });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const before = spy.withListed;
    for (let n = 1; n <= 20; n++) {
      server.write("a2", answer("word ".repeat(n)), { turn: "T2", ts: stamp(31) });
      await tick();
    }
    expect(spy.withListed - before).toBe(0);
  });
});

describe("the same file name in two folders", () => {
  it("the card and the choice show the path that tells them apart, also to a screen reader", async () => {
    listing.files = [file("a/index.txt", stamp(10)), file("b/index.txt", stamp(11))];
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(screen.getByRole("button", { name: "Open a/index.txt" })).toBeInTheDocument();
    const card = document.querySelector('[data-region="result-card"]') as HTMLElement;
    expect(card.querySelector("li")).toHaveTextContent("b/index.txt");
    expect(within(card).getByRole("button", { name: "Open b/index.txt" })).toBeInTheDocument();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Open a/index.txt" })));
    await tick();
    const name = screen.getByTestId("result-name");
    expect(name).toHaveTextContent("a/index.txt");
    expect(name.getAttribute("aria-label")).toContain("a/index.txt");
    await act(async () => fireEvent.click(name));
    const list = await screen.findByRole("dialog", { name: "2 results in this chat" });
    expect(within(list).getAllByRole("button").map((b) => b.textContent?.replace(/\d\d:\d\d/, ""))).toEqual(["b/index.txt", "a/index.txt"]);
  });
});
