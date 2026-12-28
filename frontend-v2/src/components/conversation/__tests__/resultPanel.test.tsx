import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";

vi.unmock("next-intl");

const files = vi.hoisted(() => ({
  bodies: new Map<string, Blob | Error>(),
  reads: [] as { path: string; max: number }[],
  minted: [] as string[],
}));
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  readPlaceFile: async (_chat: string, path: string, max: number) => {
    files.reads.push({ path, max });
    const body = files.bodies.get(path);
    if (body === undefined) throw new Refused(404, "file_unknown");
    if (body instanceof Error) throw body;
    if (body.size > max) throw new Refused(413, "too_large");
    return body;
  },
  resultViewUrl: async (_chat: string, path: string) => {
    files.minted.push(path);
    return `/api/v1/chat-view/cv1.a.b/${path.split("/").pop()}`;
  },
}));
const watched = vi.hoisted(() => [] as string[]);
vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    if (active) watched.push(chatId);
    return { frame: null, state: null, pointer: null, connection: "open" as const };
  },
}));
vi.mock("../usePlaceFiles", () => ({ usePlaceFiles: () => ({ status: "idle", list: null, reason: null, reload: () => {} }) }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => true }));

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { ResultView } = await import("../ResultView");
const { closeComputer: closeResult, forgetComputerViews, openComputer } = await import("@/lib/chatCore/computerWindow");

const PAGE = '<!doctype html><title>Weather</title><h1>13° on Thursday</h1><p>Dry until Friday.</p><script>parent.stolen = localStorage.getItem("mc_auth_token")</script>';
const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({ state: "paused", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null, ...more });
function setWidth(width: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
}
function setPhone(phone: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (q: string) => ({
      matches: phone && (q.includes("max-width") || q.includes("coarse")),
      media: q,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    }),
  });
}
const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const blob = (text: string) => new Blob([text]);

beforeEach(() => {
  closeResult();
  forgetComputerViews();
  vi.useFakeTimers({ now: Date.parse(stamp(60)), shouldAdvanceTime: true });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  setWidth(1440);
  setPhone(false);
  files.bodies.clear();
  files.reads.length = 0;
  files.minted.length = 0;
  watched.length = 0;
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});

afterEach(() => {
  closeResult();
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const wrap = (node: React.ReactNode, locale: "en" | "de" = "en") => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
      {node}
    </NextIntlClientProvider>
  </QueryClientProvider>
);
const write = (id: string, path: string, turnId: string) =>
  server.write(id, { kind: "tool", tool_kind: "edit", name: "edit", title: "write", status: "done", result: "ok", input: {}, locations: [path], diffs: [{ path, oldText: null, newText: "x" }] } as never, { turn: turnId });

function chatWithResults() {
  server.state = state(1, { place: place() });
  server.write("m1", said("make a page", "x1"), { turn: "T1" });
  server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
  write("e1", "/workspace/files/w/index.html", "T1");
  server.write("a1", answer("First version."), { turn: "T1" });
  server.write("m2", said("all seven days", "x2"), { turn: "T2" });
  server.write("t2", turn("ended", { message: "x2", ended_at: stamp(40) }), { turn: "T2" });
  write("e2", "/workspace/files/w/index.html", "T2");
  write("e3", "/workspace/files/w/notes.md", "T2");
  write("e4", "/workspace/src/build.sh", "T2");
  server.write("a2", answer("All seven days."), { turn: "T2" });
}

const { useSidebarYield } = await import("@/lib/computerPanel");
function YieldProbe() {
  return <span data-testid="yield">{useSidebarYield() ? "aside" : "shown"}</span>;
}
const openName = (words: typeof en.conversation, name: string) => words.result.openName.replace("{name}", name);

describe("a result opens in the computer's Result tab", () => {
  for (const locale of ["en", "de"] as const) {
    it(`PC: Open shows the file beside the chat, a second Open switches it (${locale})`, async () => {
      const words = (locale === "de" ? de : en).conversation;
      files.bodies.set("w/index.html", blob(PAGE));
      files.bodies.set("w/notes.md", blob("# Sources\n\nMeteo."));
      chatWithResults();
      render(wrap(<ConversationView chatId="c" />, locale));
      await tick();
      await tick();
      expect(screen.queryByRole("complementary")).toBeNull();

      fireEvent.click(screen.getByRole("button", { name: openName(words, "Weather, index.html") }));
      await tick();
      await tick();
      const panel = screen.getByRole("complementary", { name: words.computer.title });
      expect(screen.queryByRole("dialog")).toBeNull();
      const tab = within(panel).getByRole("tab", { name: words.computer.result });
      expect(tab).toHaveAttribute("aria-selected", "true");
      expect(tab.querySelector("[title]")).toHaveAttribute("title", "index.html");
      expect(within(panel).getByTestId("result-name")).toHaveTextContent("index.html");
      expect(panel.querySelector('[data-region="result-view"] iframe')?.getAttribute("sandbox")).toBe("allow-scripts");
      // The path is the one below the files folder.
      expect(files.minted).toEqual(["w/index.html"]);
      // The card says it is shown beside, only while the Result tab shows it.
      const card = screen.getByRole("button", { name: openName(words, "Weather, index.html") });
      const region = card.closest('[data-region="result-card"]')!;
      expect(card).toHaveAttribute("aria-current", "true");
      expect(region).toHaveTextContent(words.result.shownBeside);
      fireEvent.click(within(panel).getByRole("tab", { name: words.computerFiles.title }));
      await tick();
      expect(card).not.toHaveAttribute("aria-current");
      expect(region).not.toHaveTextContent(words.result.shownBeside);
      fireEvent.click(within(panel).getByRole("tab", { name: words.computer.result }));
      await tick();
      expect(card).toHaveAttribute("aria-current", "true");

      fireEvent.click(screen.getByRole("button", { name: openName(words, "notes.md") }));
      await tick();
      await tick();
      expect(within(panel).getByTestId("result-name")).toHaveTextContent("notes.md");
      expect(within(panel).getByText("Sources")).toBeInTheDocument();
      expect(panel.querySelector("iframe")).toBeNull();

      // Files and back: still the same file.
      fireEvent.click(within(panel).getByRole("tab", { name: words.computerFiles.title }));
      await tick();
      fireEvent.click(within(panel).getByRole("tab", { name: words.computer.result }));
      await tick();
      expect(within(panel).getByTestId("result-name")).toHaveTextContent("notes.md");
    });
  }

  it("phone: Open shows the file in the sheet, nearly full height", async () => {
    setPhone(true);
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "Weather, index.html") }));
    await tick();
    await tick();
    const sheet = screen.getByRole("dialog", { name: en.conversation.computer.title });
    expect(within(sheet).getByRole("tab", { name: en.conversation.computer.result })).toHaveAttribute("aria-selected", "true");
    const view = sheet.querySelector('[data-region="result-view"]')!;
    expect(view.querySelector("iframe")).not.toBeNull();
    // The result comes right under the one row of tabs: no title, no second row.
    expect(view.closest('[role="tabpanel"]')!.className).toContain("h-[calc(100dvh-7rem)]");
    expect(within(sheet).getAllByRole("tablist")).toHaveLength(1);
    expect(within(sheet).queryByRole("heading")).toBeNull();
    expect(screen.queryByRole("complementary")).toBeNull();
  });
});

describe("the chat list while the panel is open", () => {
  it("1085 px: the list steps aside and the header offers the way to it; closing brings it back", async () => {
    setWidth(1085);
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    const probe = render(<YieldProbe />);
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(screen.queryByTestId("chat-to-list")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "Weather, index.html") }));
    await tick();
    expect(probe.getByTestId("yield")).toHaveTextContent("aside");
    const link = screen.getByTestId("chat-to-list");
    expect(link).toHaveAttribute("href", "/chats");
    expect(link).toHaveAccessibleName(en.cockpit.backToOverview);
    // The panel takes a good part of the room now.
    expect(screen.getByRole("complementary").style.width).toBe("360px"); // jsdom has no room to measure: the floor
    act(() => closeResult());
    await tick();
    expect(probe.getByTestId("yield")).toHaveTextContent("shown");
    expect(screen.queryByTestId("chat-to-list")).toBeNull();
  });

  it("1440 px with the default list: the list stays, no extra way", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "Weather, index.html") }));
    await tick();
    expect(screen.getByRole("complementary")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-to-list")).toBeNull();
  });
});

describe("focus when the panel closes", () => {
  async function opened() {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "Weather, index.html") }));
    await tick();
    return screen.getByRole("complementary");
  }
  const field = () => screen.getByRole("textbox", { name: en.conversation.composer.placeholder });

  it("PC, ×: the focus goes to the message field, not nowhere", async () => {
    const panel = await opened();
    const close = within(panel).getByTestId("computer-close");
    close.focus();
    fireEvent.click(close);
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(document.activeElement).toBe(field());
  });

  it("PC, Esc from inside the panel: the focus goes to the message field", async () => {
    const panel = await opened();
    const tab = within(panel).getByRole("tab", { name: en.conversation.computer.result });
    tab.focus();
    fireEvent.keyDown(tab, { key: "Escape", bubbles: true });
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(document.activeElement).toBe(field());
  });
});

describe("the head's button opens and closes the computer", () => {
  const button = () => screen.queryByTestId("computer-toggle");
  for (const locale of ["en", "de"] as const) {
    it(`PC: shut, then the newest result, then shut again; named and stated for a screen reader (${locale})`, async () => {
      const words = (locale === "de" ? de : en).conversation;
      files.bodies.set("w/index.html", blob(PAGE));
      chatWithResults();
      render(wrap(<ConversationView chatId="c" />, locale));
      await tick();
      await tick();
      const toggle = button()!;
      expect(toggle).toHaveAccessibleName(words.computer.title);
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByRole("complementary")).toBeNull();
      toggle.focus();
      fireEvent.click(toggle);
      await tick();
      await tick();
      const panel = screen.getByRole("complementary", { name: words.computer.title });
      expect(within(panel).getByRole("tab", { name: words.computer.result })).toHaveAttribute("aria-selected", "true");
      expect(within(panel).getByTestId("result-name")).toHaveTextContent("index.html");
      expect(button()).toHaveAttribute("aria-expanded", "true");
      // Open shows as the filled sign only: no filled field beside the chosen tab.
      expect(button()!.className).toContain("aria-expanded:bg-transparent");
      // The chosen tab's ring goes inside: the row scrolls and would cut it off.
      expect(within(panel).getByRole("tab", { name: words.computer.result }).className).toMatch(/(^|\s)ui-ring-inset(\s|$)/);
      // The browser is never started by it: the Screen tab is not chosen.
      expect(within(panel).queryByTestId("screen-picture")).toBeNull();
      fireEvent.click(button()!);
      await tick();
      expect(screen.queryByRole("complementary")).toBeNull();
      expect(button()).toHaveAttribute("aria-expanded", "false");
    });
  }

  it("opens again on the tab this chat was left on", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    fireEvent.click(within(screen.getByRole("complementary")).getByRole("tab", { name: en.conversation.screen.console }));
    await tick();
    fireEvent.click(screen.getByTestId("computer-close"));
    await tick();
    fireEvent.click(button()!);
    await tick();
    expect(within(screen.getByRole("complementary")).getByRole("tab", { name: en.conversation.screen.console })).toHaveAttribute("aria-selected", "true");
  });

  it("is not there for a chat without a computer", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    server.state = state(1);
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(button()).toBeNull();
  });

  for (const awake of ["on", "paused", "failed"] as const) {
    it(`is there while the computer is ${awake}, and never starts the browser`, async () => {
      // Long after the answer: the conversation's own "watch the computer" card is gone, only the panel could watch.
      vi.setSystemTime(Date.parse(stamp(60)) + 60 * 60_000);
      const calls = vi.fn();
      vi.stubGlobal("fetch", (...args: unknown[]) => (calls(String(args[0])), Promise.reject(new Error("offline"))));
      files.bodies.set("w/index.html", blob(PAGE));
      chatWithResults();
      server.state = state(1, { place: place({ state: awake }) });
      render(wrap(<ConversationView chatId="c" />));
      await tick();
      await tick();
      fireEvent.click(button()!);
      await tick();
      await tick();
      expect(button()).toHaveAttribute("aria-expanded", "true");
      const panel = screen.getByRole("complementary");
      expect(within(panel).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.computer.result);
      // Nothing watches the screen and nothing asks the computer for anything.
      expect(watched).toEqual([]);
      expect(calls.mock.calls.flat().filter((url) => /computer|screen/.test(String(url)))).toEqual([]);
    });
  }

  it("without a result yet it opens Files, not the screen", async () => {
    vi.setSystemTime(Date.parse(stamp(60)) + 60 * 60_000);
    server.state = state(1, { place: place({ state: "on" }) });
    server.write("m1", said("hello", "x1"), { turn: "T1" });
    server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    const panel = screen.getByRole("complementary");
    expect(within(panel).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.computerFiles.title);
    expect(within(panel).queryByRole("tab", { name: en.conversation.computer.result })).toBeNull();
    expect(watched).toEqual([]);
  });

  it("a turn still running is not the newest result: its file may be half written", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    server.state = state(1, { place: place() });
    server.write("m1", said("make a page", "x1"), { turn: "T1" });
    server.write("t1", turn("ended", { message: "x1", ended_at: stamp(20) }), { turn: "T1" });
    write("e1", "/workspace/files/w/index.html", "T1");
    server.write("a1", answer("Done."), { turn: "T1" });
    server.write("m2", said("another one", "x2"), { turn: "T2" });
    server.write("t2", turn("running", { message: "x2" }), { turn: "T2" });
    write("e2", "/workspace/files/w/draft.html", "T2");
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    await tick();
    const panel = screen.getByRole("complementary");
    expect(within(panel).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.computer.result);
    expect(within(panel).getByTestId("result-name")).toHaveTextContent("index.html");
  });

  it("Esc closes it and the button says so", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    fireEvent.keyDown(within(screen.getByRole("complementary")).getByRole("tab", { selected: true }), { key: "Escape" });
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(button()).toHaveAttribute("aria-expanded", "false");
  });

  it("another chat starts closed, with its own button", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    const view = render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    expect(screen.getByRole("complementary")).toBeInTheDocument();
    view.rerender(wrap(<ConversationView chatId="d" />));
    await tick();
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(button()).toHaveAttribute("aria-expanded", "false");
  });
});

describe("PC: the head's button and the open screen", () => {
  const button = () => screen.queryByTestId("computer-toggle");

  it("the screen beside the chat counts as open; the button shuts it and brings it back", async () => {
    vi.setSystemTime(Date.parse(stamp(60)) + 60 * 60_000); // the screen card rests: nothing watches
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    await tick();
    fireEvent.click(within(screen.getByRole("complementary", { name: en.conversation.computer.title })).getByRole("tab", { name: en.conversation.screen.tab }));
    await tick();
    expect(button()).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(button()!);
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(button()).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(button()!);
    await tick();
    await tick();
    const panel = screen.getByRole("complementary", { name: en.conversation.computer.title });
    expect(within(panel).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.screen.tab);
    expect(button()).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByTestId("computer-strip")).toBeNull();
  });
});

describe("phone: the head's button always brings the sheet back", () => {
  const button = () => screen.queryByTestId("computer-toggle");
  // The operator's way (live 2026-12-27): sheet, Screen tab (only a strip is
  // left above the chat), head button. The sheet has to come back.
  for (const state of ["paused", "on", "failed"] as const) {
    it(`sheet, Screen, button: the sheet is back, the strip gone (computer ${state})`, async () => {
      vi.setSystemTime(Date.parse(stamp(60)) + 60 * 60_000); // the screen card rests: nothing watches
      setPhone(true);
      files.bodies.set("w/index.html", blob(PAGE));
      chatWithResults();
      server.state = state === "paused" ? server.state : { ...server.state!, place: place({ state }) };
      render(wrap(<ConversationView chatId="c" />));
      await tick();
      await tick();
      fireEvent.click(button()!);
      await tick();
      await tick();
      let sheet = screen.getByRole("dialog", { name: en.conversation.computer.title });
      expect(within(sheet).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.computer.result);
      fireEvent.click(within(sheet).getByRole("tab", { name: en.conversation.screen.tab }));
      await tick();
      await tick();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByTestId("computer-strip")).toBeInTheDocument();
      // Only the sheet counts as open on a phone.
      expect(button()).toHaveAttribute("aria-expanded", "false");
      fireEvent.click(button()!);
      await tick();
      await tick();
      sheet = screen.getByRole("dialog", { name: en.conversation.computer.title });
      expect(within(sheet).getByRole("tab", { selected: true })).toHaveAccessibleName(en.conversation.computer.result);
      expect(screen.queryByTestId("computer-strip")).toBeNull();
      expect(button()).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(button()!);
      await tick();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(button()).toHaveAttribute("aria-expanded", "false");
    });
  }

  it("the strip shut with its own ×, then the button: the sheet, not the strip", async () => {
    vi.setSystemTime(Date.parse(stamp(60)) + 60 * 60_000);
    setPhone(true);
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    fireEvent.click(button()!);
    await tick();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("tab", { name: en.conversation.screen.tab }));
    await tick();
    fireEvent.click(within(screen.getByTestId("computer-strip")).getByTestId("computer-close"));
    await tick();
    expect(screen.queryByTestId("computer-strip")).toBeNull();
    fireEvent.click(button()!);
    await tick();
    await tick();
    expect(screen.getByRole("dialog", { name: en.conversation.computer.title })).toBeInTheDocument();
    expect(screen.queryByTestId("computer-strip")).toBeNull();
  });
});

describe("the Result tab is there whenever the chat has a result", () => {
  it("after a reload (nothing remembered) and after closing, also when opened on Files", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    // As after a reload: the window opens on Files first, through the chat's menu.
    act(() => openComputer("c", "files"));
    await tick();
    const panel = screen.getByRole("complementary");
    const result = within(panel).getByRole("tab", { name: en.conversation.computer.result });
    fireEvent.click(result);
    await tick();
    await tick();
    expect(within(screen.getByRole("complementary")).getByRole("tab", { name: en.conversation.computer.result })).toHaveAttribute("aria-selected", "true");
    expect(document.querySelector('[data-region="result-view"] iframe')).not.toBeNull();
    fireEvent.click(screen.getByTestId("computer-close"));
    await tick();
    act(() => openComputer("c", "console"));
    await tick();
    expect(within(screen.getByRole("complementary")).getByRole("tab", { name: en.conversation.computer.result })).toBeInTheDocument();
  });
});
