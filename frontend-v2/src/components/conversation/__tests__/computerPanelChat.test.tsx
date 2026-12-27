import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import { FakeServer, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";

vi.unmock("next-intl");

const hook = vi.hoisted(() => ({ calls: [] as { chatId: string; active: boolean }[] }));

vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    hook.calls.push({ chatId, active });
    return {
      frame: "blob:live",
      state: { screen: "live", reason: null, width: 1280, height: 800, page: null, control: "agent" },
      pointer: null,
      connection: "open" as const,
    };
  },
}));

vi.mock("../usePlaceFiles", () => ({
  usePlaceFiles: () => ({ status: "ready", list: { files: [], truncated: false }, reason: null, reload: () => {} }),
}));

let server: FakeServer;
let transport: Transport;
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => true }));
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport, serverNow: () => Date.now() }));

const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { closeComputer, openComputer } = await import("@/lib/chatCore/computerWindow");

const place = (): ChatPlace => ({ state: "on", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null });

function setPhone(phone: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (q: string) => ({
      matches: phone && q.includes("max-width"),
      media: q,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    }),
  });
}

beforeEach(() => {
  closeComputer();
  setPhone(false);
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  // A wide window: the chat list stays beside conversation and panel.
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: 1440 });
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
  server.state = state(1, { place: place() });
  server.write("m", { kind: "message", role: "user", origin: "operator", text: "find a train", message: "x" });
  server.write("t", turn("running", { message: "x" }), { turn: "T" });
  hook.calls.length = 0;
});

afterEach(() => {
  closeComputer();
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));

function show(locale: "en" | "de" = "en") {
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
      <ConversationView chatId="c" />
    </NextIntlClientProvider>,
  );
}

const field = (locale: "en" | "de" = "en") =>
  screen.getByRole("textbox", { name: (locale === "de" ? de : en).conversation.composer.placeholder });

describe("one conversation beside the computer", () => {
  for (const locale of ["en", "de"] as const) {
    it(`desktop: the panel stands beside the same conversation; draft, field and thread stay (${locale})`, async () => {
      const words = locale === "de" ? de : en;
      show(locale);
      await tick();
      const before = field(locale);
      fireEvent.change(before, { target: { value: "half a thought" } });
      const thread = screen.getByText("find a train");

      act(() => openComputer("c", "screen"));
      await tick();
      const panel = screen.getByRole("complementary", { name: words.conversation.computer.title });
      const row = panel.parentElement!;
      expect(row).toHaveAttribute("data-conversation-row");
      // The conversation is the row's first child, the panel the second: no window over it.
      expect(row.firstElementChild).toHaveAttribute("data-conversation");
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(field(locale)).toBe(before);
      expect(field(locale)).toHaveValue("half a thought");
      expect(screen.getByText("find a train")).toBe(thread);
      // One message field, one thread: nothing is drawn twice.
      expect(screen.getAllByRole("textbox", { name: words.conversation.composer.placeholder })).toHaveLength(1);

      act(() => closeComputer());
      await tick();
      expect(screen.queryByRole("complementary")).toBeNull();
      expect(field(locale)).toBe(before);
      expect(field(locale)).toHaveValue("half a thought");
    });
  }

  it("desktop: Send works while the panel is open", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send });
    show();
    await tick();
    act(() => openComputer("c", "files"));
    await tick();
    fireEvent.change(field(), { target: { value: "and buy it" } });
    fireEvent.keyDown(field(), { key: "Enter" });
    expect(send).toHaveBeenCalledTimes(1);
    expect(field()).toHaveValue("");
    expect(screen.getByRole("complementary")).toBeInTheDocument();
  });

  it("phone: the live picture stands above the same conversation and field", async () => {
    setPhone(true);
    show();
    await tick();
    const before = field();
    fireEvent.change(before, { target: { value: "typed on the phone" } });
    act(() => openComputer("c", "screen"));
    await tick();
    const strip = screen.getByRole("region", { name: en.conversation.computer.title });
    const section = strip.closest("[data-conversation]")!;
    expect(section).not.toBeNull();
    expect(within(strip).getByRole("img", { name: en.conversation.screen.screenAlt })).toBeInTheDocument();
    // Above the thread, in the same conversation.
    expect(strip.compareDocumentPosition(screen.getByText("find a train")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(field()).toBe(before);
    expect(field()).toHaveValue("typed on the phone");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("watching asks for the screen and nothing else: no message, no wake-up", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    const openNow = vi.fn(async () => undefined);
    transport = server.transport({ send, openNow });
    show();
    await tick();
    act(() => openComputer("c", "screen"));
    await tick();
    expect(hook.calls.at(-1)).toEqual({ chatId: "c", active: true });
    expect(send).not.toHaveBeenCalled();
    expect(openNow).not.toHaveBeenCalled();
  });
});
