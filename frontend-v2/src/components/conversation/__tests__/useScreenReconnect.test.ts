// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "@testing-library/react";

vi.mock("@/lib/streamTicket", () => ({ fetchStreamTicket: async () => "ticket" }));
vi.mock("@/lib/chatCore/screen", () => ({
  parseFrame: (data: ArrayBuffer) => ({ jpeg: new Blob([data]), n: 1 }),
  parseScreenText: (raw: string) => JSON.parse(raw),
  screenWsUrl: (chatId: string) => `ws://test/${chatId}`,
}));

import { useScreen } from "../useScreen";

class FakeSocket {
  static instances: FakeSocket[] = [];
  binaryType = "";
  readyState = 1;
  onerror: (() => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  constructor(public url: string) {
    FakeSocket.instances.push(this);
  }
  send() {}
  close() {}
  emit(data: unknown) {
    this.onmessage?.({ data });
  }
  drop(code = 1006) {
    this.onclose?.({ code });
  }
}

let blob = 0;
const flush = async () => {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
};

beforeEach(() => {
  vi.useFakeTimers();
  FakeSocket.instances = [];
  blob = 0;
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: () => `blob:${(blob += 1)}` });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: () => {} });
  vi.stubGlobal("WebSocket", FakeSocket);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("useScreen reconnect", () => {
  it("waits for a frame of the new line when an old picture was kept", async () => {
    const { result } = renderHook(() => useScreen("chat", true));
    await flush();
    expect(FakeSocket.instances).toHaveLength(1);

    await act(async () => {
      FakeSocket.instances[0].emit(new ArrayBuffer(1));
    });
    expect(result.current.connection).toBe("open");
    expect(result.current.frame).toBe("blob:1");

    await act(async () => {
      FakeSocket.instances[0].drop();
    });
    expect(result.current.connection).toBe("lost");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(FakeSocket.instances).toHaveLength(2);

    await act(async () => {
      FakeSocket.instances[1].emit(JSON.stringify({ type: "state", screen: "live", width: 100, height: 100 }));
    });
    expect(result.current.connection).toBe("lost");

    await act(async () => {
      FakeSocket.instances[1].emit(new ArrayBuffer(2));
    });
    expect(result.current.connection).toBe("open");
  });

  it("opens at the first valid message when no picture was kept", async () => {
    const { result } = renderHook(() => useScreen("chat", true));
    await flush();
    expect(FakeSocket.instances).toHaveLength(1);

    await act(async () => {
      FakeSocket.instances[0].drop();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(FakeSocket.instances).toHaveLength(2);
    expect(result.current.frame).toBeNull();

    await act(async () => {
      FakeSocket.instances[1].emit(JSON.stringify({ type: "state", screen: "live", width: 100, height: 100 }));
    });
    expect(result.current.connection).toBe("open");
  });
});
