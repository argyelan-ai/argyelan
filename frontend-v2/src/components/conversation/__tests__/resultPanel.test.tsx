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
vi.mock("../useScreen", () => ({ useScreen: () => ({ frame: null, state: null, pointer: null, connection: "open" as const }) }));
vi.mock("../usePlaceFiles", () => ({ usePlaceFiles: () => ({ status: "idle", list: null, reason: null, reload: () => {} }) }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => true }));

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { ResultView } = await import("../ResultView");
const { closeComputer: closeResult } = await import("@/lib/chatCore/computerWindow");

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

      fireEvent.click(screen.getByRole("button", { name: openName(words, "index.html") }));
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
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "index.html") }));
    await tick();
    await tick();
    const sheet = screen.getByRole("dialog", { name: en.conversation.computer.title });
    expect(within(sheet).getByRole("tab", { name: en.conversation.computer.result })).toHaveAttribute("aria-selected", "true");
    const view = sheet.querySelector('[data-region="result-view"]')!;
    expect(view.querySelector("iframe")).not.toBeNull();
    expect(view.closest('[role="tabpanel"]')!.className).toContain("h-[calc(100dvh-13rem)]");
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
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "index.html") }));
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
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "index.html") }));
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
    fireEvent.click(screen.getByRole("button", { name: openName(en.conversation, "index.html") }));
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
