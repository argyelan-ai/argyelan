/**
 * A message sent while the agent works: into the work, or after it when asked.
 * How it looks is checked live (DESIGN.md).
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, command, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { OutgoingMessage, Transport } from "@/lib/chatCore/transport";
import type { ChatStateDoc, EntryEvent } from "@/lib/chatCore/types";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const C = en.conversation.composer;
const M = en.conversation.message;
const WORKS = { working: "yes", turn: { status: "running" } } as const;
let sent: OutgoingMessage[];
const can = (steer?: "yes" | "no"): Partial<ChatStateDoc> => ({ ...WORKS, capabilities: { cancel: "yes", queue: "adapter", messageIds: true, ...(steer ? { steer } : {}) } });

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  window.localStorage.clear();
  sent = [];
  server = new FakeServer();
  server.write("t", turn("running", { message: "x" }), { turn: "T" });
  server.write("m", said("go", "x"), { turn: "T" });
  server.write("1", command("make", "running"), { turn: "T" });
  server.state = state(1, can("yes"));
  const real = server.transport();
  transport = { ...real, send: async (m) => (sent.push(m), real.send(m)) };
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(<NextIntlClientProvider locale="en" messages={en}><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const type = (text: string) => fireEvent.change(screen.getByRole("textbox"), { target: { value: text } });
const button = (name: string) => screen.queryByRole("button", { name });

describe("a message while the agent works", () => {
  it("steers by itself, and waits when asked to, for that one message", async () => {
    await show();
    expect(button(C.waitFirst)).toBeNull();
    type("Blue instead.");
    fireEvent.click(button(C.sendSteer)!);
    await tick();
    expect(sent.at(-1)).toMatchObject({ text: "Blue instead.", deliver: "steer" });
    type("Then sum up.");
    fireEvent.click(button(C.waitFirst)!);
    fireEvent.click(button(C.sendWait)!);
    await tick();
    expect(sent.at(-1)).toMatchObject({ text: "Then sum up.", deliver: "queue" });
    type("And green.");
    expect(button(C.sendSteer)).not.toBeNull();
  });

  it("says before it is sent that a command or a file waits for a turn of its own", async () => {
    await show();
    for (const text of ["/compact", "  /compact", "Read @notes.txt first"]) {
      type(text);
      expect(button(C.sendSteer)).toBeNull();
      expect(button(C.waitFirst)).toBeNull();
      fireEvent.click(button(C.sendWait)!);
      await tick();
      expect(sent.at(-1)).toMatchObject({ text: text.trim(), deliver: "queue" });
    }
    type("Blue instead.");
    expect(button(C.sendSteer)).not.toBeNull();
    expect(button(C.waitFirst)).not.toBeNull();
  });

  it("offers no choice where the program cannot, or an older server says nothing of it", async () => {
    for (const steer of ["no", undefined] as const) {
      server.state = state(1, can(steer));
      await show();
      type("Blue instead.");
      expect(button(C.waitFirst)).toBeNull();
      expect(button(C.sendSteer)).toBeNull();
      cleanup();
      window.localStorage.clear();
    }
  });

  it("says that nothing came of it, and sends that very message again by its id", async () => {
    server.write("s", { ...said("Blue instead.", "m-2"), steered: true, unanswered: true } as EntryEvent, { turn: "T" });
    server.write("t", turn("ended", { message: "x", reason: "cancelled" }), { turn: "T" });
    server.state = state(1, { capabilities: can("yes").capabilities });
    const again = vi.fn(async () => ({ duplicate: false }));
    transport = { ...transport, again } as unknown as Transport;
    const id = "22222222-2222-4222-8222-222222222222";
    server.write("s", { ...said("Blue instead.", id), steered: true, unanswered: true } as EntryEvent, { turn: "T" });
    await show();
    expect(screen.getByText(M.unanswered)).toBeInTheDocument();
    fireEvent.click(button(M.retry)!);
    await tick();
    expect(again).toHaveBeenCalledWith(id);
    expect(sent).toHaveLength(0);
  });

  it("shows a command that works on beside the turn, never as done", async () => {
    server.write("1", command("make", "running", { background: true }), { turn: "T" });
    await show();
    expect(screen.getByText(en.conversation.step.background)).toBeInTheDocument();
    expect(document.querySelector('[data-step="command"]')).toHaveAttribute("data-status", "running");
  });
});
