import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useScreen } from "../useScreen";

let ticketSeq = 0;
const fetchStreamTicket = vi.fn(async (_path: string) => `ticket-${++ticketSeq}`);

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

const frame = (n: number, payload = [0xff, 0xd8, 0xff, 0xe0]) => {
  const buf = new ArrayBuffer(4 + payload.length);
  new DataView(buf).setUint32(0, n, false);
  new Uint8Array(buf, 4).set(payload);
  return buf;
};

const stateMessage = (screen = "live", extra: Record<string, unknown> = {}) =>
  JSON.stringify({
    type: "state",
    screen,
    reason: null,
    width: 1280,
    height: 720,
    page: { url: "https://example.com/a", title: "Example" },
    control: "agent",
    ...extra,
  });

const createObjectURL = vi.fn();
const revokeObjectURL = vi.fn();
const originalCreate = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
const originalRevoke = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");

const flush = () => act(async () => {
  await vi.advanceTimersByTimeAsync(0);
});

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeWebSocket);
  FakeWebSocket.instances = [];
  ticketSeq = 0;
  fetchStreamTicket.mockClear();
  let seq = 0;
  createObjectURL.mockReset();
  createObjectURL.mockImplementation(() => `blob:screen-${++seq}`);
  revokeObjectURL.mockReset();
  Object.defineProperty(URL, "createObjectURL", { value: createObjectURL, configurable: true, writable: true });
  Object.defineProperty(URL, "revokeObjectURL", { value: revokeObjectURL, configurable: true, writable: true });
  Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  fetchStreamTicket.mockReset();
  if (originalCreate) Object.defineProperty(URL, "createObjectURL", originalCreate);
  else delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL;
  if (originalRevoke) Object.defineProperty(URL, "revokeObjectURL", originalRevoke);
  else delete (URL as unknown as { revokeObjectURL?: unknown }).revokeObjectURL;
});

it("opens the socket with a ticket and sends seen after each frame", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();

  expect(FakeWebSocket.instances).toHaveLength(1);
  const ws = FakeWebSocket.instances[0];
  expect(ws.url).toBe("/api/v1/chat-record/chats/chat-1/computer/screen?ticket=ticket-1");
  expect(fetchStreamTicket).toHaveBeenCalledWith("/api/v1/chat-record/chats/chat-1/computer/screen");

  await act(async () => {
    ws.onopen?.(new Event("open"));
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    ws.onmessage?.(new MessageEvent("message", { data: frame(7) }));
  });
  expect(result.current.connection).toBe("open");
  expect(result.current.state?.screen).toBe("live");
  expect(result.current.frame).toBe("blob:screen-1");
  expect(ws.sent).toEqual([JSON.stringify({ type: "seen", n: 7 })]);

  await act(async () => {
    ws.onmessage?.(new MessageEvent("message", { data: frame(8) }));
  });
  expect(result.current.frame).toBe("blob:screen-2");
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:screen-1");
  expect(ws.sent).toEqual([
    JSON.stringify({ type: "seen", n: 7 }),
    JSON.stringify({ type: "seen", n: 8 }),
  ]);
});

it("updates pointer messages", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  const ws = FakeWebSocket.instances[0];
  await act(async () => {
    ws.onopen?.(new Event("open"));
    ws.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "pointer", x: 0.25, y: 0.75, click: true }) }));
  });
  expect(result.current.pointer).toEqual({ x: 0.25, y: 0.75, click: true });
});

it("reconnects after 1, 2, 5 then 10 seconds with a new ticket each time", async () => {
  renderHook(() => useScreen("chat-1", true));
  await flush();
  expect(FakeWebSocket.instances.map((ws) => ws.url)).toEqual([
    "/api/v1/chat-record/chats/chat-1/computer/screen?ticket=ticket-1",
  ]);

  for (const [index, delay] of [1000, 2000, 5000, 10000, 10000].entries()) {
    await act(async () => {
      FakeWebSocket.instances[index].drop();
    });
    expect(fetchStreamTicket).toHaveBeenCalledTimes(index + 1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(delay - 1);
    });
    expect(FakeWebSocket.instances).toHaveLength(index + 1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(index + 2);
    expect(FakeWebSocket.instances[index + 1].url).toContain(`ticket=ticket-${index + 2}`);
  }
  expect(fetchStreamTicket).toHaveBeenCalledTimes(6);
});

it("treats 1000, 4003, 4404 and 4409 as final and reconnects on every other close", async () => {
  for (const code of [1000, 4003, 4404, 4409]) {
    const { result, unmount } = renderHook(() => useScreen("chat-1", true));
    await flush();
    const ws = FakeWebSocket.instances[0];
    await act(async () => {
      ws.onopen?.(new Event("open"));
      ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
      ws.drop(code);
    });
    expect(result.current.connection).toBe("closed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
    unmount();
    cleanup();
    FakeWebSocket.instances = [];
    fetchStreamTicket.mockClear();
  }

  for (const code of [1006, 1011, 3000]) {
    const { result, unmount } = renderHook(() => useScreen("chat-1", true));
    await flush();
    const ws = FakeWebSocket.instances[0];
    await act(async () => {
      ws.onopen?.(new Event("open"));
      ws.drop(code);
    });
    expect(result.current.connection).toBe("lost");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    unmount();
    cleanup();
    FakeWebSocket.instances = [];
    fetchStreamTicket.mockClear();
  }
});

it("backs off when the server accepts and closes without a valid message", async () => {
  renderHook(() => useScreen("chat-1", true));
  await flush();

  for (const [index, delay] of [1000, 2000, 5000].entries()) {
    const ws = FakeWebSocket.instances[index];
    await act(async () => {
      ws.onopen?.(new Event("open"));
      ws.drop();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(delay - 1);
    });
    expect(FakeWebSocket.instances).toHaveLength(index + 1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(index + 2);
  }
});

it("resets the attempt counter after a valid message, not on open", async () => {
  renderHook(() => useScreen("chat-1", true));
  await flush();

  const first = FakeWebSocket.instances[0];
  await act(async () => {
    first.onopen?.(new Event("open"));
    first.drop();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1_000);
  });
  expect(FakeWebSocket.instances).toHaveLength(2);

  const second = FakeWebSocket.instances[1];
  await act(async () => {
    second.onopen?.(new Event("open"));
    second.drop();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2_000);
  });
  expect(FakeWebSocket.instances).toHaveLength(3);

  const third = FakeWebSocket.instances[2];
  await act(async () => {
    third.onopen?.(new Event("open"));
    third.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    third.drop();
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1_000);
  });
  expect(FakeWebSocket.instances).toHaveLength(4);
});

it("opens no socket while inactive or while the tab is hidden", async () => {
  const inactive = renderHook(() => useScreen("chat-1", false));
  await flush();
  expect(FakeWebSocket.instances).toHaveLength(0);
  inactive.unmount();

  Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  expect(FakeWebSocket.instances).toHaveLength(0);
  expect(result.current.frame).toBeNull();

  Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await flush();
  expect(FakeWebSocket.instances).toHaveLength(1);
});

it("forgets the old chat's picture and revokes it when chatId changes", async () => {
  const { result, rerender } = renderHook(({ chatId }) => useScreen(chatId, true), {
    initialProps: { chatId: "chat-a" },
  });
  await flush();
  const first = FakeWebSocket.instances[0];
  await act(async () => {
    first.onopen?.(new Event("open"));
    first.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    first.onmessage?.(new MessageEvent("message", { data: frame(1) }));
  });
  expect(result.current.frame).toBe("blob:screen-1");
  expect(first.closed).toBe(false);

  await act(async () => {
    rerender({ chatId: "chat-b" });
  });
  expect(first.closed).toBe(true);
  expect(result.current.frame).toBeNull();
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:screen-1");
  await flush();
  expect(FakeWebSocket.instances).toHaveLength(2);
  expect(FakeWebSocket.instances[1].url).toContain("/chats/chat-b/computer/screen");
});

it("closes the socket and revokes the picture on unmount and when inactive", async () => {
  const { result, rerender, unmount } = renderHook(({ active }) => useScreen("chat-1", active), {
    initialProps: { active: true },
  });
  await flush();
  const ws = FakeWebSocket.instances[0];
  await act(async () => {
    ws.onopen?.(new Event("open"));
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    ws.onmessage?.(new MessageEvent("message", { data: frame(2) }));
  });
  expect(result.current.frame).toBe("blob:screen-1");

  await act(async () => {
    rerender({ active: false });
  });
  expect(ws.closed).toBe(true);
  expect(result.current.frame).toBeNull();
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:screen-1");

  await act(async () => {
    rerender({ active: true });
  });
  await flush();
  const second = FakeWebSocket.instances[1];
  await act(async () => {
    second.onopen?.(new Event("open"));
    second.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    second.onmessage?.(new MessageEvent("message", { data: frame(3) }));
  });
  await act(async () => {
    unmount();
  });
  expect(second.closed).toBe(true);
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:screen-2");
});

it("closes a socket that failed while it was still opening", async () => {
  const { unmount } = renderHook(() => useScreen("c1", true));
  await flush();
  const sock = FakeWebSocket.instances[0];
  sock.readyState = 0;
  act(() => sock.onerror?.(new Event("error")));
  expect(sock.closed).toBe(true);
  unmount();
});

it("keeps the last picture when the connection is lost", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  const ws = FakeWebSocket.instances[0];
  await act(async () => {
    ws.onopen?.(new Event("open"));
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    ws.onmessage?.(new MessageEvent("message", { data: frame(5) }));
    ws.drop();
  });
  expect(result.current.connection).toBe("lost");
  expect(result.current.frame).toBe("blob:screen-1");
  expect(revokeObjectURL).not.toHaveBeenCalled();
});

it("a new line counts only once it has said something", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  await act(async () => {
    FakeWebSocket.instances[0].onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    FakeWebSocket.instances[0].onmessage?.(new MessageEvent("message", { data: frame(5) }));
    FakeWebSocket.instances[0].drop();
    await vi.advanceTimersByTimeAsync(1_000);
  });
  const again = FakeWebSocket.instances[1];
  await act(async () => again.onopen?.(new Event("open")));
  expect(result.current.connection).toBe("lost");
  await act(async () => again.onmessage?.(new MessageEvent("message", { data: stateMessage() })));
  expect(result.current.connection).toBe("lost");
  await act(async () => again.onmessage?.(new MessageEvent("message", { data: frame(6) })));
  expect(result.current.connection).toBe("open");
});

it("forgets the pointer of a lost line", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  const ws = FakeWebSocket.instances[0];
  await act(async () => {
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    ws.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "pointer", x: 0.5, y: 0.5, click: false }) }));
  });
  expect(result.current.pointer).not.toBeNull();
  await act(async () => ws.drop());
  expect(result.current.pointer).toBeNull();
});

it("a screen that went off while the line was lost is off, not lost", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  await act(async () => {
    FakeWebSocket.instances[0].onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    FakeWebSocket.instances[0].onmessage?.(new MessageEvent("message", { data: frame(5) }));
    FakeWebSocket.instances[0].drop();
    await vi.advanceTimersByTimeAsync(1_000);
  });
  await act(async () => FakeWebSocket.instances[1].onmessage?.(new MessageEvent("message", { data: stateMessage("off") })));
  expect(result.current.connection).toBe("open");
  expect(result.current.frame).toBeNull();
});

it("drops the picture when the screen goes off", async () => {
  const { result } = renderHook(() => useScreen("chat-1", true));
  await flush();
  const ws = FakeWebSocket.instances[0];
  await act(async () => {
    ws.onopen?.(new Event("open"));
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage() }));
    ws.onmessage?.(new MessageEvent("message", { data: frame(6) }));
    ws.onmessage?.(new MessageEvent("message", { data: stateMessage("off", { page: null }) }));
  });
  expect(result.current.frame).toBeNull();
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:screen-1");
});
