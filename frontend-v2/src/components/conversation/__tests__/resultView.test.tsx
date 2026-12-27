import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act, cleanup, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { Refused, type Transport } from "@/lib/chatCore/transport";
import type { EntryEvent } from "@/lib/chatCore/types";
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
const { closeComputer: closeResult, forgetComputerViews, openResult, useComputerWindow } = await import("@/lib/chatCore/computerWindow");

const PAGE = '<!doctype html><title>Weather</title><h1>13° on Thursday</h1><p>Dry until Friday.</p><script>parent.stolen = localStorage.getItem("mc_auth_token")</script>';
const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({ state: "paused", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null, ...more });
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
  // A wide window: the chat list stays beside conversation and panel.
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: 1440 });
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
  <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
    {node}
  </NextIntlClientProvider>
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

describe("card B under the answer", () => {
  for (const locale of ["en", "de"] as const) {
    it(`shows the newest page once, with a still and Open, and the changes one tap away (${locale})`, async () => {
      const words = (locale === "de" ? de : en).conversation;
      files.bodies.set("w/index.html", blob(PAGE));
      chatWithResults();
      render(wrap(<ConversationView chatId="c" />, locale));
      await tick();
      await tick();

      const cards = document.querySelectorAll('[data-region="result-card"]');
      expect(cards).toHaveLength(1);
      // The older turn wrote the same page: it keeps only its line changes.
      expect(screen.getByText(locale === "de" ? "1 Datei geändert" : "1 file changed")).toBeInTheDocument(); // lang-de-ok
      expect(document.querySelector("iframe")).toBeNull();
      expect(cards[0]).toHaveTextContent("13° on Thursday");
      expect(cards[0]).toHaveTextContent("notes.md");
      expect(cards[0]).toHaveTextContent(locale === "de" ? "Änderungen · 3 Dateien" : "Changes · 3 files"); // lang-de-ok
      // The still read a bounded start of the page, once.
      expect(files.reads).toEqual([{ path: "w/index.html", max: 256 * 1024 }]);
      expect((window as unknown as { stolen?: string }).stolen).toBeUndefined();

      // One title, once: the page's own; the whole card is the way to it.
      expect(cards[0].querySelectorAll("[data-card-open]")).toHaveLength(1);
      // The card clips its corners: its button's own ring would be cut off,
      // so the button wears none and the card shows the ring while it has focus.
      expect(cards[0].querySelector("[data-card-open]")!.className).toMatch(/(^|\s)ui-focus-none(\s|$)/);
      expect(cards[0].querySelector("[data-card-open]")!.className).not.toMatch(/outline-none/);
      expect(cards[0].className).toContain("has-[[data-card-open]:focus-visible]:outline-2");
      expect(cards[0].textContent!.match(/Weather/g)).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: words.result.openName.replace("{name}", "Weather, index.html") }));
      await tick();
      await tick();
      const frame = document.querySelector<HTMLIFrameElement>('[data-region="result-view"] iframe');
      expect(frame).not.toBeNull();
      expect(frame!.getAttribute("sandbox")).toBe("allow-scripts");
      expect(frame!.getAttribute("src")).toBe("/api/v1/chat-view/cv1.a.b/index.html");
      expect(files.minted).toEqual(["w/index.html"]);
    });
  }

  it("is not there for a chat without a computer: only the line changes", async () => {
    files.bodies.set("w/index.html", blob(PAGE));
    chatWithResults();
    server.state = state(1);
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();
    expect(document.querySelector('[data-region="result-card"]')).toBeNull();
    expect(files.reads).toEqual([]);
  });
});

describe("ResultView", () => {
  const view = async (path: string, more: { started?: boolean } = {}, locale: "en" | "de" = "en") => {
    render(wrap(<div style={{ height: 600 }}><ResultView chatId="c" path={path} {...more} /></div>, locale));
    await tick();
    await tick();
  };

  it("a page waits for a tap when it was not asked for", async () => {
    files.bodies.set("p.html", blob(PAGE));
    await view("p.html", { started: false });
    expect(document.querySelector("iframe")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: en.filePreview.html.run }));
    await tick();
    expect(document.querySelector("iframe")?.getAttribute("sandbox")).toBe("allow-scripts");
  });

  it("shows the source on Code; a page with a script gets the password line (it may build a field)", async () => {
    files.bodies.set("p.html", blob(PAGE));
    await view("p.html");
    expect(screen.getByText(en.conversation.result.passwordHint)).toBeInTheDocument();
    expect(screen.queryByRole("tab")).toBeNull();
    const code = screen.getByRole("button", { name: en.filePreview.html.code });
    expect(code).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(code);
    await tick();
    expect(code).toHaveAttribute("aria-pressed", "true");
    expect(document.querySelector("iframe")).toBeNull();
    expect(screen.queryByText(en.conversation.result.passwordHint)).toBeNull();
    expect(document.querySelector('[data-region="result-view"]')).toHaveTextContent("<!doctype html>");
  });

  it("says nothing about passwords on a page of words, and says it where the page asks for them", async () => {
    files.bodies.set("q.html", blob("<!doctype html><title>Weather</title><h1>13° on Thursday</h1><p>Dry.</p>"));
    await view("q.html");
    expect(document.querySelector("iframe")).not.toBeNull();
    expect(screen.queryByText(en.conversation.result.passwordHint)).toBeNull();
    cleanup();
    files.bodies.set("f.html", blob('<!doctype html><title>Sign in</title><form><input type="password"></form>'));
    await view("f.html", {}, "de");
    expect(screen.getByText(de.conversation.result.passwordHint)).toBeInTheDocument();
  });

  it("never draws a drawing, and renders Markdown without fetching its pictures", async () => {
    files.bodies.set("a.svg", blob('<svg xmlns="http://www.w3.org/2000/svg"><use href="#x"/></svg>'));
    await view("a.svg");
    expect(document.querySelector("img, iframe, svg use")).toBeNull();
    expect(screen.getByText(en.filePreview.svg.codeOnly)).toBeInTheDocument();
    cleanup();
    files.bodies.set("n.md", blob("# Sources\n\n![tracker](https://evil.example/t.png)"));
    await view("n.md");
    expect(screen.getByText("Sources")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("shows a picture from its bytes typed by its name", async () => {
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: (b: Blob) => `blob:${b.type}`, revokeObjectURL: () => {} }));
    files.bodies.set("chart.png", blob("png"));
    await view("chart.png");
    expect(document.querySelector("img")?.getAttribute("src")).toBe("blob:image/png");
  });

  for (const locale of ["en", "de"] as const) {
    it(`says why a file cannot be shown (${locale})`, async () => {
      const words = (locale === "de" ? de : en).conversation.result.trouble;
      await view("gone.html", {}, locale);
      const result = (locale === "de" ? de : en).conversation.result;
      // Quiet like the other notes of the panel, with the file's name and one way on.
      expect(screen.getByText(words.gone)).not.toHaveClass("text-ui-foreground");
      expect(screen.getByTestId("result-trouble-name")).toHaveTextContent("gone.html");
      expect(screen.getAllByRole("button")).toHaveLength(1); // nothing to switch or save
      act(() => openResult("c", "gone.html"));
      const shown = renderHook(() => useComputerWindow("c"));
      fireEvent.click(screen.getByRole("button", { name: result.toFiles }));
      expect(shown.result.current?.tab).toBe("files");
      cleanup();
      files.bodies.set("big.txt", blob("x".repeat(2 * 1024 * 1024 + 1)));
      await view("big.txt", {}, locale);
      expect(screen.getByText(words.tooLarge)).toBeInTheDocument();
      cleanup();
      files.bodies.set("p.html", new Refused(404, "chat_gone"));
      await view("p.html", {}, locale);
      expect(screen.getByText(words.noAccess)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: result.toFiles })).toBeNull(); // no access: the files are closed too
      cleanup();
      files.bodies.set("p.html", new Error("offline"));
      await view("p.html", {}, locale);
      expect(screen.getByText(words.failed)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: result.toFiles })).toBeInTheDocument();
      // The bar names it and offers the download: not a second time above.
      expect(screen.queryByTestId("result-trouble-name")).toBeNull();
      expect(screen.getAllByText("p.html")).toHaveLength(1);
      files.bodies.set("p.html", blob(PAGE));
      fireEvent.click(screen.getByRole("button", { name: (locale === "de" ? de : en).conversation.result.retry }));
      await tick();
      await tick();
      expect(document.querySelector("iframe")).not.toBeNull();
    });
  }
});

describe("a real recorded chat", () => {
  // Recorded from the harness, not made up: the whole conversation of the
  // recording the file changes are proven with. The recording wrote every folder
  // under /workspace as <cwd>; here it is the files folder, as in a chat with a
  // computer. Nothing else of it is touched.
  const frames = (JSON.parse(readFileSync(join(__dirname, "../../../lib/chatCore/__fixtures__/recorded/31-what-tools-say-about-themselves.json"), "utf8").replaceAll("<cwd>", "/workspace/files")) as {
    frames: { entry?: { key: string; ts: string; turn: string | null; event: EntryEvent } }[];
  }).frames;

  it("its write shows the card, the head button and the Result tab", async () => {
    expect(frames.some((f) => f.entry?.event.kind === "tool" && (f.entry.event as { name?: string }).name === "write")).toBe(true);
    server.state = state(1, { place: place() });
    for (const f of frames) if (f.entry) server.write(f.entry.key, f.entry.event, { ts: f.entry.ts, turn: f.entry.turn });
    files.bodies.set("new.txt", blob("a\nb\n"));
    render(wrap(<ConversationView chatId="c" />));
    await tick();
    await tick();

    const cards = document.querySelectorAll('[data-region="result-card"]');
    expect(cards).toHaveLength(1);
    expect(cards[0]).toHaveTextContent("new.txt");
    const head = screen.getByTestId("computer-toggle");
    expect(head).toHaveAccessibleName(en.conversation.computer.title);
    expect(head).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(head);
    await tick();
    await tick();
    const panel = screen.getByRole("complementary", { name: en.conversation.computer.title });
    expect(within(panel).getByRole("tab", { name: en.conversation.computer.result, selected: true })).toBeInTheDocument();
    expect(within(panel).getByText("new.txt")).toBeInTheDocument();
    // Closed and opened again: still the Result tab, on the same file.
    fireEvent.click(head);
    await tick();
    expect(screen.queryByRole("complementary")).toBeNull();
    fireEvent.click(head);
    await tick();
    expect(within(screen.getByRole("complementary", { name: en.conversation.computer.title })).getByRole("tab", { name: en.conversation.computer.result, selected: true })).toBeInTheDocument();
  });
});
