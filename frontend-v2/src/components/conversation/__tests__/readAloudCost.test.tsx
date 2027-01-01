/**
 * What the earlier answers of a read-aloud request cost and hold: nothing is
 * drawn again for them in a long chat, and they are read at the tap.
 */
import { act, cleanup, fireEvent, render, within } from "@testing-library/react";
import { memo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, stamp, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const seen = vi.hoisted(() => ({ turns: 0, speaks: [] as { text: string; earlier?: string[] }[] }));
vi.mock("../Turn", async (real) => {
  const m = await real<typeof import("../Turn")>();
  const inner = (m.Turn as unknown as { type: (p: object) => React.ReactNode }).type;
  return { ...m, Turn: memo((p: object) => (seen.turns++, inner(p))) };
});
vi.mock("../readAloudPlatform", () => ({
  browserSpeech: {
    unlock: () => ({ play: () => new Promise(() => {}), stop() {}, time: () => ({ current: 0, duration: 0 }), release() {} }),
    speak: (text: string, o: { earlier?: string[] }) => (seen.speaks.push({ text, earlier: o.earlier }), new Promise(() => {})),
  },
}));

vi.unmock("next-intl");
const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { earlierAnswers, stopSpeaking } = await import("../readAloud");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  window.localStorage.clear();
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
  seen.turns = 0;
  seen.speaks.length = 0;
});
afterEach(() => {
  stopSpeaking();
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(
    <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
      <ConversationView chatId="c" />
    </NextIntlClientProvider>,
  );
  await tick();
};
const finished = (n: number, ...texts: string[]) => {
  server.write(`m${n}`, said("q", `m${n}`));
  server.write(`t${n}`, turn("ended", { message: `m${n}` }), { turn: `T${n}` });
  texts.forEach((text, i) => server.write(`a${n}_${i}`, answer(text), { turn: `T${n}` }));
};
const turns = () => [...document.querySelectorAll<HTMLElement>("section[data-turn]")];
const read = async (at: number) => {
  const button = within(turns().at(at)!).getByRole("button", { name: en.conversation.actions.read, hidden: true });
  await act(async () => void fireEvent.click(button));
  await tick();
  return seen.speaks.at(-1)!;
};
/** "Load older" until the beginning is there. */
const older = async () => {
  const button = () => [...document.querySelectorAll("button")].find((b) => b.textContent === en.conversation.loadOlder);
  expect(button()).toBeDefined();
  for (let i = 0; i < 20 && button(); i++) {
    await act(async () => void fireEvent.click(button()!));
    await tick();
  }
  expect(button()).toBeUndefined();
};
/** How many turns one step draws again. */
const drawnBy = async (step: () => void) => {
  seen.turns = 0;
  step();
  await tick(100);
  return seen.turns;
};

describe("the earlier answers sent with a read-aloud request", () => {
  it("are the ones before the tapped turn only, newest first, at most five", async () => {
    for (let n = 1; n <= 8; n++) finished(n, `A${n}`, `B${n}`);
    await show();
    expect((await read(5)).earlier).toEqual(["B5", "A5", "B4", "A4", "B3"]);
    expect((await read(0)).earlier).toEqual([]);
  });

  it("include what was loaded since the turn was drawn", async () => {
    for (let n = 1; n <= 6; n++) finished(n, `A${n}`);
    server.pageSize = 8;
    await show();
    const shown = turns().length;
    await older();
    expect(turns().length).toBeGreaterThan(shown);
    expect((await read(-1)).earlier).toEqual(["A5", "A4", "A3", "A2", "A1"]);
  });

  it("hold an answer that grew after the next turn was there as a whole", async () => {
    finished(1, "first");
    await show();
    server.write("m2", said("q", "m2"));
    server.write("t2", turn("running", { message: "m2" }), { turn: "T2" });
    server.write("a2", answer("D"), { turn: "T2" });
    await tick();
    server.write("a2", answer("Done and whole"), { turn: "T2" });
    server.write("t2", turn("ended", { message: "m2" }), { turn: "T2" });
    finished(3, "last");
    await tick(200);
    expect((await read(-1)).earlier).toEqual(["Done and whole", "first"]);
  });

  it("are cut to what the route takes, and empty for a turn that is not there", () => {
    const items = [
      { type: "turn", key: "one", answers: [{ text: "x".repeat(5_000) }] },
      { type: "note", key: "n" },
      { type: "turn", key: "two", answers: [{ text: "own" }] },
    ];
    expect(earlierAnswers(items, "two")).toEqual(["x".repeat(4_000)]);
    expect(earlierAnswers(items, "gone")).toEqual([]);
  });
});

describe("a long chat", () => {
  const steps = async () => ({
    message: await drawnBy(() => server.write("mx", said("q", "mx"))),
    turn: await drawnBy(() => server.write("tx", turn("running", { message: "mx" }), { turn: "TX" })),
    answer: await drawnBy(() => server.write("ax", answer("D"), { turn: "TX" })),
    grows: await drawnBy(() => server.write("ax", answer("Done"), { turn: "TX" })),
    second: await drawnBy(() => server.write("ay", answer("E"), { turn: "TX" })),
  });
  // A sent message draws no turn; what comes after draws its own turn (and once
  // the one before it, which stops being the newest).
  const few = (cost: Awaited<ReturnType<typeof steps>>) => {
    expect(cost.message).toBe(0);
    for (const n of [cost.turn, cost.answer, cost.grows, cost.second]) expect(n).toBeLessThanOrEqual(2);
  };

  it("draws no old turn again for a new message, turn or answer", async () => {
    for (let n = 1; n <= 30; n++) finished(n, "ready");
    await show();
    few(await steps());
  });

  it("nor after older turns were loaded", async () => {
    for (let n = 1; n <= 30; n++) finished(n, "ready");
    server.pageSize = 40;
    await show();
    await older();
    few(await steps());
  });
});
