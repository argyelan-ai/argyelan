import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import { FakeServer, stamp, state, thought, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";

vi.unmock("next-intl");

const hook = vi.hoisted(() => ({
  calls: [] as { chatId: string; active: boolean }[],
  frame: null as string | null,
  state: null as { screen: string; reason: null; width: number | null; height: number | null; page: null; control: null } | null,
  pointer: null as { x: number; y: number; click: boolean } | null,
}));

vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    hook.calls.push({ chatId, active });
    return { frame: hook.frame, state: hook.state, pointer: hook.pointer, connection: "open" as const };
  },
}));

vi.mock("../usePlaceFiles", () => ({
  usePlaceFiles: () => ({ status: "idle", list: null, reason: null, reload: () => {} }),
}));

let server: FakeServer;
let transport: Transport;
const clock = vi.hoisted(() => ({ off: 0 }));
const who = vi.hoisted(() => ({ admin: true }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => who.admin }));
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport, serverNow: () => Date.now() + clock.off }));

const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { closeComputer } = await import("@/lib/chatCore/computerWindow");

const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({
  state: "on",
  waiting: 0,
  full: null,
  working: null,
  disk: null,
  github: false,
  renewedAt: null,
  installing: null,
  ...more,
});

beforeEach(() => {
  closeComputer();
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
  clock.off = 0;
  who.admin = true;
  hook.calls.length = 0;
  hook.frame = "blob:live";
  hook.state = { screen: "live", reason: null, width: 1280, height: 720, page: null, control: null };
  hook.pointer = null;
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

describe("the screen card in the running turn", () => {
  it("a chat without a computer never opens a socket", async () => {
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    show();
    await tick();

    expect(hook.calls).toEqual([]);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
  });

  it("opens a socket only while the computer is on and a turn runs", async () => {
    server.state = state(1, { place: place({ state: "on" }) });
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("ended", { message: "x", ended_at: stamp(-600) }), { turn: "T" }); // long ago
    show();
    await tick();
    expect(hook.calls).toEqual([]);

    server.write("t2", turn("running", { message: "y" }), { turn: "T2" });
    await tick();
    expect(hook.calls.at(-1)).toEqual({ chatId: "c", active: true });
    cleanup();

    server.state = state(2, { place: place({ state: "off" }) });
    server.write("t2", turn("running", { message: "y" }), { turn: "T2" });
    hook.calls.length = 0;
    show();
    await tick();
    expect(hook.calls).toEqual([]);
  });

  for (const locale of ["en", "de"] as const) {
    it(`stays as a small row while the browser is open after the answer, ten minutes long (${locale})`, async () => {
      const words = (locale === "de" ? de : en).conversation.screen;
      server.state = state(1, { place: place({ state: "on" }) });
      server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
      server.write("t", turn("ended", { message: "x", ended_at: stamp(59) }), { turn: "T" });
      show(locale);
      await tick();
      const row = screen.getByTestId("screen-rest");
      expect(row).toHaveTextContent(words.rest);
      expect(row).toHaveTextContent(words.restHint);
      expect(row).toHaveAccessibleName(`${words.rest}${words.restHint}`);

      await tick(10 * 60_000);
      expect(screen.queryByTestId("screen-rest")).toBeNull();
    });
  }

  it("goes also when the clock was set back a little meanwhile", async () => {
    server.state = state(1, { place: place({ state: "on" }) });
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("ended", { message: "x", ended_at: stamp(59) }), { turn: "T" });
    show();
    await tick();
    clock.off = -5_000; // the timer rings five seconds early by the server's clock
    await tick(10 * 60_000);
    expect(screen.getByTestId("screen-rest")).toBeInTheDocument();
    await tick(6_000);
    expect(screen.queryByTestId("screen-rest")).toBeNull();
  });

  it("offers a viewer to watch, not to take over", async () => {
    who.admin = false;
    server.state = state(1, { place: place({ state: "on" }) });
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("ended", { message: "x", ended_at: stamp(59) }), { turn: "T" });
    show();
    await tick();
    expect(screen.getByTestId("screen-rest").textContent).toBe(`${en.conversation.screen.rest}${en.conversation.screen.restWatch}`);
  });

  it("counts the ten minutes with the server's clock, not the device's", async () => {
    clock.off = -30 * 60_000; // the device is half an hour fast
    vi.setSystemTime(Date.parse(stamp(60)) + 30 * 60_000);
    server.state = state(1, { place: place({ state: "on" }) });
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("ended", { message: "x", ended_at: stamp(59) }), { turn: "T" });
    show();
    await tick();
    expect(screen.getByTestId("screen-rest")).toBeInTheDocument();
  });

  it("stands after the steps and above the Working line", async () => {
    server.state = state(1, { working: "yes", place: place({ state: "on" }) });
    server.write("m", { kind: "message", role: "user", origin: "operator", text: "go", message: "x" });
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("s", thought("I look first"), { turn: "T" });
    show();
    await tick();

    const card = screen.getByRole("button", { name: en.conversation.screen.watch });
    const step = screen.getByText("I look first");
    const working = document.querySelector<HTMLElement>('[data-region="working"]');
    expect(working).not.toBeNull();
    expect(card.compareDocumentPosition(step) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
    expect(card.compareDocumentPosition(working!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  for (const locale of ["en", "de"] as const) {
    const catalog = locale === "de" ? de : en;

    it(`shows its labels in ${locale}`, async () => {
      server.state = state(1, { working: "yes", place: place({ state: "on" }) });
      server.write("t", turn("running"), { turn: "T" });
      show(locale);
      await tick();

      const card = screen.getByRole("button", { name: catalog.conversation.screen.watch });
      expect(card).toHaveTextContent(catalog.conversation.screen.live);
      expect(card).toHaveTextContent(catalog.conversation.screen.its);
    });
  }
});
