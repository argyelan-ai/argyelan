import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useScreen } from "../useScreen";
import type { ScreenInputMessage } from "@/lib/chatCore/screenInput";

let ticketSeq = 0;
const fetchStreamTicket = vi.fn(async (_path: string) => `ticket-${++ticketSeq}`);
const i18n = vi.hoisted(() => ({ locale: "en" as "en" | "de" }));

vi.mock("next-intl", () => ({
  useLocale: () => i18n.locale,
}));

vi.mock("@/lib/streamTicket", () => ({
  fetchStreamTicket: (path: string) => fetchStreamTicket(path),
}));

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  url: string;
  readyState = 1;
  binaryType = "blob";
  sent: string[] = [];
  closed = false;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.closed = true;
    this.onclose?.(new CloseEvent("close", { code: 1000 }));
  }

  drop(code = 1006) {
    this.readyState = 3;
    this.onclose?.(new CloseEvent("close", { code }));
  }
}

const stateMessage = (control: "agent" | "you" | "other", extra: Record<string, unknown> = {}) =>
  JSON.stringify({
    type: "state",
    screen: "live",
    reason: null,
    width: 1280,
    height: 720,
    page: { url: "https://example.com/a", title: "Example" },
    control,
    ...extra,
  });

const flush = () => act(async () => {
  await vi.advanceTimersByTimeAsync(0);
});

const sentOf = (ws: FakeWebSocket) => ws.sent.map((line) => JSON.parse(line));

const move = (x: number, y: number): ScreenInputMessage => ({ type: "mouse", kind: "move", x, y });
const down = (x: number, y: number): ScreenInputMessage => ({
  type: "mouse",
  kind: "down",
  x,
  y,
  button: "left",
  clicks: 1,
});
const up = (x: number, y: number): ScreenInputMessage => ({
  type: "mouse",
  kind: "up",
  x,
  y,
  button: "left",
  clicks: 1,
});
const wheel = (x: number, y: number, dx: number, dy: number): ScreenInputMessage => ({
  type: "mouse",
  kind: "wheel",
  x,
  y,
  dx,
  dy,
});

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeWebSocket);
  FakeWebSocket.instances = [];
  ticketSeq = 0;
  i18n.locale = "en";
  fetchStreamTicket.mockClear();
  Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  fetchStreamTicket.mockReset();
});

const start = async () => {
  const rendered = renderHook(() => useScreen("chat-1", true));
  await flush();
  const ws = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  return { ...rendered, ws };
};

const giveControl = async (ws: FakeWebSocket, control: "agent" | "you" | "other") => {
  await act(async () => {
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage(control) }));
  });
};

describe("useScreen control", () => {
  it("starts without refused or asking and keeps function identity", async () => {
    const { result, rerender } = renderHook(({ chatId }) => useScreen(chatId, true), {
      initialProps: { chatId: "chat-1" },
    });
    await flush();
    expect(result.current.refused).toBeNull();
    expect(result.current.asking).toBeNull();
    const first = result.current.send;
    rerender({ chatId: "chat-1" });
    expect(result.current.send).toBe(first);
    expect(result.current.send.take).toBe(first.take);
    expect(result.current.send.done).toBe(first.done);
    expect(result.current.send.input).toBe(first.input);
  });

  it("sends take once until answered and clears asking on a changed control", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "agent");

    act(() => result.current.send.take());
    expect(sentOf(ws)).toEqual([{ type: "take", lang: "en" }]);
    expect(result.current.asking).toBe("take");

    act(() => result.current.send.take());
    act(() => result.current.send.done());
    expect(sentOf(ws)).toEqual([{ type: "take", lang: "en" }]);

    await giveControl(ws, "you");
    expect(result.current.asking).toBeNull();

    act(() => result.current.send.take());
    expect(sentOf(ws)).toEqual([{ type: "take", lang: "en" }, { type: "take", lang: "en" }]);
    expect(result.current.asking).toBe("take");
  });

  it("sends its UI language with take", async () => {
    i18n.locale = "de";
    const { result, ws } = await start();
    await giveControl(ws, "agent");
    act(() => result.current.send.take());
    expect(sentOf(ws)).toEqual([{ type: "take", lang: "de" }]);
  });

  it("a server that says `interrupted` hears how the browser comes back; one that does not hears `done` alone", async () => {
    const { result, ws } = await start();
    const say = (extra: Record<string, unknown>) => act(async () => ws.onmessage?.(new MessageEvent("message", { data: stateMessage("you", extra) })));
    await say({ interrupted: false });
    expect(result.current.state?.interrupted).toBe(false);
    await say({ interrupted: true });
    expect(result.current.state?.interrupted).toBe(true);
    act(() => result.current.send.done({ resume: false }));
    await giveControl(ws, "agent");
    // The next state without the field: an older server again, nothing is kept.
    expect(result.current.state).not.toHaveProperty("interrupted");
    act(() => result.current.send.done({ resume: true, note: "Take December." }));
    await giveControl(ws, "you");
    act(() => result.current.send.done());
    expect(sentOf(ws)).toEqual([{ type: "done", resume: false }, { type: "done", resume: true, note: "Take December." }, { type: "done" }]);
  });

  it("sends done once until answered", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => result.current.send.done());
    act(() => result.current.send.done());
    expect(sentOf(ws)).toEqual([{ type: "done" }]);
    expect(result.current.asking).toBe("done");

    await giveControl(ws, "agent");
    expect(result.current.asking).toBeNull();

    act(() => result.current.send.done());
    expect(sentOf(ws)).toEqual([{ type: "done" }, { type: "done" }]);
  });

  it("stores a refusal, clears asking, and clears refused on the next take/done", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "agent");

    act(() => result.current.send.take());
    expect(result.current.asking).toBe("take");

    await act(async () => {
      ws.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ type: "refused", op: "take", reason: "other_has_control" }),
        }),
      );
    });
    expect(result.current.asking).toBeNull();
    expect(result.current.refused).toEqual({ op: "take", reason: "other_has_control" });

    act(() => result.current.send.take());
    expect(result.current.refused).toBeNull();
    expect(result.current.asking).toBe("take");

    await act(async () => {
      ws.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ type: "refused", op: "input", reason: "too_fast" }),
        }),
      );
    });
    expect(result.current.refused).toEqual({ op: "input", reason: "too_fast" });
    await giveControl(ws, "you");
    act(() => result.current.send.done());
    expect(result.current.refused).toBeNull();
  });

  it("clears refused and asking when a state changes control", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "agent");

    await act(async () => {
      ws.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ type: "refused", op: "take", reason: "not_allowed" }),
        }),
      );
    });
    expect(result.current.refused).not.toBeNull();

    await giveControl(ws, "other");
    expect(result.current.refused).toBeNull();

    act(() => result.current.send.take());
    expect(result.current.asking).toBe("take");
    await giveControl(ws, "agent");
    expect(result.current.asking).toBeNull();
  });

  it("clears asking and refused when the line drops", async () => {
    const first = await start();
    await giveControl(first.ws, "you");
    act(() => first.result.current.send.done());
    expect(first.result.current.asking).toBe("done");
    await act(async () => first.ws.drop());
    expect(first.result.current.asking).toBeNull();
    first.unmount();
    cleanup();

    FakeWebSocket.instances = [];
    fetchStreamTicket.mockClear();
    const second = await start();
    await giveControl(second.ws, "agent");
    await act(async () => {
      second.ws.onmessage?.(
        new MessageEvent("message", {
          data: JSON.stringify({ type: "refused", op: "take", reason: "door_taken" }),
        }),
      );
    });
    expect(second.result.current.refused).not.toBeNull();
    await act(async () => second.ws.drop());
    expect(second.result.current.refused).toBeNull();
  });

  it("sends no input before control is you and keeps nothing for later", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "agent");
    act(() => result.current.send.input(move(0.1, 0.1)));
    act(() => result.current.send.input({ type: "text", text: "hi" }));
    expect(sentOf(ws)).toEqual([]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(sentOf(ws)).toEqual([]);

    await giveControl(ws, "you");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(sentOf(ws)).toEqual([]);
  });

  it("sends nothing on a new line until that line has said who has control", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");
    await act(async () => {
      ws.onclose?.(new CloseEvent("close", { code: 1006 }));
      await vi.advanceTimersByTimeAsync(1_000);
    });
    const again = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    expect(again).not.toBe(ws);
    act(() => result.current.send.input(down(0.5, 0.5)));
    expect(sentOf(again)).toEqual([]);
    await giveControl(again, "you");
    act(() => result.current.send.input(down(0.5, 0.5)));
    expect(sentOf(again)).toEqual([down(0.5, 0.5)]);
  });

  it("says that nobody answered instead of waiting for ever", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "agent");
    act(() => result.current.send.take());
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(result.current.asking).toBeNull();
    expect(result.current.refused).toEqual({ op: "take", reason: "failed" });
  });

  it("sends no click for an older picture that is still shown", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");
    const picture = new Uint8Array([0, 0, 0, 1, 0xff, 0xd8, 0xff, 0xe0]).buffer;
    await act(async () => {
      ws.onmessage?.(new MessageEvent("message", { data: picture }));
      ws.onclose?.(new CloseEvent("close", { code: 1006 }));
      await vi.advanceTimersByTimeAsync(1_000);
    });
    const again = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    await giveControl(again, "you");
    act(() => result.current.send.input(down(0.5, 0.5)));
    expect(again.sent.map((line) => JSON.parse(line)).filter((m) => m.type === "mouse")).toEqual([]);
    await act(async () => again.onmessage?.(new MessageEvent("message", { data: picture })));
    act(() => result.current.send.input(down(0.5, 0.5)));
    expect(again.sent.map((line) => JSON.parse(line)).filter((m) => m.type === "mouse")).toEqual([down(0.5, 0.5)]);
  });

  it("a refused input does not end the wait for an answer to done", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");
    act(() => result.current.send.done());
    await act(async () => ws.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "refused", op: "input", reason: "too_fast" }) })));
    expect(result.current.asking).toBe("done");
  });

  it("sends no input after done and nothing while the socket is not open", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => result.current.send.input({ type: "text", text: "first" }));
    act(() => result.current.send.done());
    act(() => result.current.send.input({ type: "text", text: "second" }));
    act(() => result.current.send.input(move(0.4, 0.4)));
    expect(sentOf(ws)).toEqual([
      { type: "text", text: "first" },
      { type: "done" },
    ]);

    const other = await start();
    await giveControl(other.ws, "you");
    other.ws.readyState = 3;
    act(() => other.result.current.send.input({ type: "text", text: "closed" }));
    expect(sentOf(other.ws)).toEqual([]);
  });

  it("throttles mouse moves to the newest at most one per 50 ms", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => result.current.send.input(move(0.1, 0.1)));
    expect(sentOf(ws)).toEqual([move(0.1, 0.1)]);

    act(() => {
      result.current.send.input(move(0.2, 0.2));
      result.current.send.input(move(0.3, 0.3));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(49);
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1)]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1), move(0.3, 0.3)]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1), move(0.3, 0.3)]);
  });

  it("sends a waiting move before a click", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => result.current.send.input(move(0.1, 0.1)));
    act(() => {
      result.current.send.input(move(0.2, 0.2));
      result.current.send.input(down(0.2, 0.2));
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1), move(0.2, 0.2), down(0.2, 0.2)]);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1), move(0.2, 0.2), down(0.2, 0.2)]);
  });

  it("never drops or merges down, up, keys and text", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    const key: ScreenInputMessage = { type: "key", key: "a", mods: ["ctrl"] };
    act(() => {
      result.current.send.input(down(0.2, 0.2));
      result.current.send.input(up(0.2, 0.2));
      result.current.send.input({ type: "text", text: "one" });
      result.current.send.input({ type: "text", text: "two" });
      result.current.send.input(key);
      result.current.send.input(down(0.5, 0.5));
    });
    expect(sentOf(ws)).toEqual([
      down(0.2, 0.2),
      up(0.2, 0.2),
      { type: "text", text: "one" },
      { type: "text", text: "two" },
      key,
      down(0.5, 0.5),
    ]);
  });

  it("adds wheels within 50 ms into one message and limits the sum", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => {
      result.current.send.input(wheel(0.1, 0.1, 10, -2));
      result.current.send.input(wheel(0.2, 0.2, 20, 5));
      result.current.send.input(wheel(0.3, 0.3, 5, 1));
    });
    expect(sentOf(ws)).toEqual([]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(sentOf(ws)).toEqual([wheel(0.3, 0.3, 35, 4)]);

    act(() => {
      result.current.send.input(wheel(0.1, 0.1, 1500, 0));
      result.current.send.input(wheel(0.2, 0.2, 1500, 0));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(sentOf(ws)).toEqual([wheel(0.3, 0.3, 35, 4), wheel(0.2, 0.2, 2000, 0)]);
  });

  it("sends a waiting move before a wheel, key or text", async () => {
    const { result, ws } = await start();
    await giveControl(ws, "you");

    act(() => result.current.send.input(move(0.1, 0.1)));
    act(() => {
      result.current.send.input(move(0.2, 0.2));
      result.current.send.input(wheel(0.2, 0.2, 10, 0));
    });
    expect(sentOf(ws)).toEqual([move(0.1, 0.1), move(0.2, 0.2)]);

    act(() => {
      result.current.send.input(move(0.3, 0.3));
      result.current.send.input({ type: "key", key: "Enter", mods: [] });
    });
    expect(sentOf(ws)).toEqual([
      move(0.1, 0.1),
      move(0.2, 0.2),
      move(0.3, 0.3),
      wheel(0.2, 0.2, 10, 0),
      { type: "key", key: "Enter", mods: [] },
    ]);
  });

  it("never logs typed text and keeps it out of state", async () => {
    const spies = [
      vi.spyOn(console, "log").mockImplementation(() => {}),
      vi.spyOn(console, "info").mockImplementation(() => {}),
      vi.spyOn(console, "warn").mockImplementation(() => {}),
      vi.spyOn(console, "error").mockImplementation(() => {}),
      vi.spyOn(console, "debug").mockImplementation(() => {}),
    ];
    try {
      const { result, ws } = await start();
      await giveControl(ws, "you");
      act(() => result.current.send.input({ type: "text", text: "secret-typed-text" }));
      expect(sentOf(ws)).toEqual([{ type: "text", text: "secret-typed-text" }]);
      for (const spy of spies) {
        expect(JSON.stringify(spy.mock.calls)).not.toContain("secret-typed-text");
      }
      expect(JSON.stringify(result.current.state)).not.toContain("secret-typed-text");
    } finally {
      for (const spy of spies) spy.mockRestore();
    }
  });
});
