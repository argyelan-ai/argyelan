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
  readDelay: 0,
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
  readPlaceFile: async (_chat: string, path: string) => (listing.readDelay && (await new Promise((r) => setTimeout(r, listing.readDelay))), new Blob([path.endsWith(".html") ? "<!doctype html><title>Weather</title><h1>13°</h1>" : "text"])),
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
const { closeComputer, forgetComputerViews, openComputer, openResult } = await import("@/lib/chatCore/computerWindow");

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
  listing.readDelay = 0;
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

describe("round 2", () => {
  it("a steered turn that ends without a further step reads the folder again, and the file gets its card", async () => {
    server.state = state(1, { place: place() });
    server.write("m1", said("run it", "x1"), { turn: "T1", ts: stamp(1) });
    server.write("t1", turn("running", { message: "x1" }), { turn: "T1", ts: stamp(1) });
    server.write("c1", command("python make.py", "running"), { turn: "T1", ts: stamp(2) });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    server.write("m2", said("also a chart", "x2", { steered: true }), { turn: "T1", ts: stamp(10) });
    await tick();
    // The script works on for a while after the message: what was read meanwhile does not have the file yet.
    await tick(2500);
    const reads = listing.calls;
    listing.files = [file("late.txt", stamp(15))];
    server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
    await tick();
    await tick(2100);
    await tick();
    expect(listing.calls).toBeGreaterThan(reads);
    expect(screen.getByRole("button", { name: "Open late.txt" })).toBeInTheDocument();
  });

  it("an unreadable folder: the card shows every line, no 'more' that could not open anything", async () => {
    listing.fails = true;
    server.state = state(1, { place: place() });
    server.write("m1", said("make six", "x1"), { turn: "T1" });
    server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
    for (let n = 0; n < 6; n++)
      server.write(`e${n}`, { kind: "tool", tool_kind: "edit", name: "write", title: "write", status: "done", result: "ok", input: { path: `/workspace/files/n${n}.txt`, content: "x" }, locations: [`/workspace/files/n${n}.txt`] } as never, { turn: "T1" });
    server.write("a1", answer("Six."), { turn: "T1" });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const card = document.querySelector('[data-region="result-card"]') as HTMLElement;
    expect(card.querySelectorAll("li")).toHaveLength(5);
    expect(within(card).queryByRole("button", { name: /more/ })).toBeNull();
  });
});

const wrote = (id: string, path: string) =>
  server.write(id, { kind: "tool", tool_kind: "edit", name: "write", title: "write", status: "done", result: "ok", input: { path: `/workspace/files/${path}`, content: "x" }, locations: [`/workspace/files/${path}`] } as never, { turn: "T1" });

function madeChat(written: string[]) {
  server.state = state(1, { place: place() });
  server.write("m1", said("make them", "x1"), { turn: "T1" });
  server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
  written.forEach((p, n) => wrote(`w${n}`, p));
  server.write("c1", command("python shots.py", "done"), { turn: "T1" });
  server.write("a1", answer("Done."), { turn: "T1" });
}
const cardOf = () => document.querySelector('[data-region="result-card"]') as HTMLElement;
const moreCount = (card: HTMLElement) => Number(within(card).queryByRole("button", { name: /^and \d+ more$/ })?.textContent?.match(/\d+/)?.[0] ?? 0);

describe("round 3: files the choice does not hold", () => {
  it("one written file deleted again, 300 pictures: three lines and the exact rest, the gone file not listed", async () => {
    listing.files = many(300);
    madeChat(["settings.txt"]);
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const card = cardOf();
    expect(card.querySelectorAll("li")).toHaveLength(3);
    expect(card).not.toHaveTextContent("settings.txt");
    // main + three lines + the rest = every picture there is
    expect(1 + 3 + moreCount(card)).toBe(300);
  });

  it("a written file a cut list does not hold stays a line of its own, beside three of the choice", async () => {
    listing.files = many(300);
    listing.truncated = true;
    madeChat(["notes.txt"]);
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const card = cardOf();
    expect(card.querySelectorAll("li")).toHaveLength(4);
    expect(within(card).getByRole("button", { name: "Open notes.txt" })).toBeInTheDocument();
    expect(1 + 3 + moreCount(card)).toBe(300);
  });

  it("many written files a cut list does not hold: the card stays short, at most three of them", async () => {
    listing.files = many(300);
    listing.truncated = true;
    madeChat(Array.from({ length: 40 }, (_, n) => `notes/n${n}.txt`));
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const card = cardOf();
    expect(card.querySelectorAll("li")).toHaveLength(6);
    expect(1 + 3 + moreCount(card)).toBe(300);
  });

  it("only a list read after the turn ended can call a file gone: a failed read keeps the line", async () => {
    listing.files = many(30);
    server.state = state(1, { place: place() });
    server.write("m1", said("make them", "x1"), { turn: "T1" });
    server.write("t1", turn("running", { message: "x1" }), { turn: "T1" });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    wrote("w0", "fresh.txt");
    listing.fails = true;
    server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
    await tick();
    await tick(2100);
    await tick();
    expect(within(cardOf()).getByRole("button", { name: "Open fresh.txt" })).toBeInTheDocument();
  });
});

describe("round 3: the wish for the choice belongs to the open file", () => {
  async function askMore() {
    listing.files = many(20);
    endedChat();
    const shown = render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    const more = within(cardOf()).getByRole("button", { name: /^and \d+ more$/ });
    listing.readDelay = 3000;
    await act(async () => fireEvent.click(more));
    expect(screen.queryByTestId("result-name")).toBeNull();
    return shown;
  }
  const MAIN = "shots/shot-000.png";
  const choice = () => screen.queryByRole("dialog", { name: /results in this chat/ });

  it.each([3000, 20_000])("the file takes %i ms to load: the choice still opens over it", async (ms) => {
    listing.files = many(20);
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    listing.readDelay = ms;
    await act(async () => fireEvent.click(within(cardOf()).getByRole("button", { name: /^and \d+ more$/ })));
    await tick(ms - 500);
    expect(choice()).toBeNull();
    await tick(800);
    await tick();
    expect(await screen.findByRole("dialog", { name: "20 results in this chat" })).toBeInTheDocument();
  });

  it("the Result tab already shows another file: the choice still opens over the asked one", async () => {
    listing.files = many(20);
    endedChat();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    act(() => openResult("c", "shots/shot-007.png"));
    await tick(200);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", "shots/shot-007.png");
    listing.readDelay = 3000;
    await act(async () => fireEvent.click(within(cardOf()).getByRole("button", { name: /^and \d+ more$/ })));
    await tick(3500);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", MAIN);
    expect(await screen.findByRole("dialog", { name: "20 results in this chat" })).toBeInTheDocument();
  });

  it("the window closes while it loads: opened again later, no choice jumps up", async () => {
    await askMore();
    await tick(1000);
    act(() => closeComputer());
    await tick(3500);
    listing.readDelay = 0;
    act(() => openResult("c", MAIN));
    await tick(200);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", MAIN);
    expect(choice()).toBeNull();
  });

  it("another file opens while it loads: back on the first, no choice", async () => {
    await askMore();
    await tick(1000);
    act(() => openResult("c", "shots/shot-001.png"));
    act(() => openResult("c", MAIN));
    await tick(3500);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", MAIN);
    expect(choice()).toBeNull();
  });

  it("another tab opens while it loads: back on Result, no choice", async () => {
    await askMore();
    await tick(1000);
    act(() => openComputer("c", "files"));
    act(() => openComputer("c", "result"));
    await tick(3500);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", MAIN);
    expect(choice()).toBeNull();
  });

  it("the chat is left while it loads: back in it, no choice", async () => {
    const shown = await askMore();
    await tick(1000);
    shown.rerender(wrap(<ConversationView chatId="d" />));
    await tick();
    shown.rerender(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    act(() => openResult("c", MAIN));
    await tick(3500);
    await tick();
    expect(screen.getByTestId("result-name")).toHaveAttribute("title", MAIN);
    expect(choice()).toBeNull();
  });
});
