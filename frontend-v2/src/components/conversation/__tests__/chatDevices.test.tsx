import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatDevice } from "@/lib/chatCore/types";
import { DevicesContext, type Device, type Devices } from "@/components/devices/devices";
import { DevicesProvider } from "@/components/devices/DevicesProvider";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), usePathname: () => "/chat", useSearchParams: () => new URLSearchParams() }));

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const pc: Device = { id: "h1", name: "Study", address: "192.0.2.20", account: "argyelan", setup: "ready", reach: "ok", locked: false, grants: [], visits: [] };
const end = vi.fn();
const devicesValue = (over: Partial<Devices> = {}): Devices => ({
  devices: [pc], cleanup: null, command: null, secureSite: null, link: { kind: "idle" },
  allow: vi.fn(), end, settle: vi.fn(), retry: vi.fn(), setLocked: vi.fn(), loadVisits: vi.fn(),
  add: vi.fn(), setAddress: vi.fn(), begin: vi.fn(), renew: vi.fn(), leaveSetup: vi.fn(), connect: vi.fn(), remove: vi.fn(), forget: vi.fn(),
  ...over,
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  window.localStorage.clear();
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
  end.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const view = (value: Devices | null = devicesValue(), wrap = false) => (
  <NextIntlClientProvider locale="en" messages={en}>
    {wrap
      ? <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><DevicesProvider>{value ? <DevicesContext.Provider value={value}><ConversationView chatId="c" /></DevicesContext.Provider> : <ConversationView chatId="c" />}</DevicesProvider></QueryClientProvider>
      : <DevicesContext.Provider value={value}><ConversationView chatId="c" /></DevicesContext.Provider>}
  </NextIntlClientProvider>
);

const ask: ChatDevice = {
  id: "h1", name: "pc", visit: "v", from: null, until: null, ending: null,
  ask: { visit: "v", wants: "access", why: "I want to look.", command: "Get-Service", at: null },
};

describe("devices in the conversation", () => {
  it("shows the ask at the end of the conversation from the state document", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.state = state(1, { devices: [ask] });
    render(view());
    await tick();
    const card = screen.getByRole("heading", { name: "May I use your PC “Study”?" }).closest("[data-device-ask]")!;
    const turnEnd = document.querySelector("section[data-turn]")!;
    expect(turnEnd.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText("After that, further commands run without asking.")).toBeTruthy();
  });

  it("gives the card a key with its visit, so a new ask is a new card", async () => {
    server.state = state(1, { devices: [ask] });
    render(view());
    await tick();
    const before = document.querySelector("[data-device-ask]");
    expect(before).toBeTruthy();
    const next: ChatDevice = { ...ask, visit: "v2", ask: { ...ask.ask!, visit: "v2" } };
    server.say(state(2, { devices: [next] }));
    await tick();
    const after = document.querySelector("[data-device-ask]");
    expect(after).toBeTruthy();
    expect(after).not.toBe(before);
  });

  it("takes the strip with its time and End from the same document", async () => {
    const now = Date.now();
    const windowDoc: ChatDevice = {
      id: "h1", name: "pc", visit: "v",
      from: new Date(now).toISOString(), until: new Date(now + 5 * 60_000).toISOString(),
      ending: null, ask: null,
    };
    server.state = state(1, { devices: [windowDoc] });
    render(view());
    await tick();
    const region = within(document.querySelector("[data-region=devices]")!);
    expect(region.getByRole("status").textContent).toBe("5 min left");
    fireEvent.click(screen.getByRole("button", { name: "End" }));
    expect(end).toHaveBeenCalledWith("h1", "c");
    server.say(state(2, { devices: undefined }));
    await tick();
    expect(document.querySelector("[data-device-line]")).toBeNull();
  });

  it("with devices_off the conversation looks exactly as before", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    render(view(null));
    await tick();
    const before = document.body.textContent;
    cleanup();
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/devices")) return new Response(JSON.stringify({ detail: { reason: "devices_off" } }), { status: 409 });
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(view(null, true));
    await tick(100);
    expect(document.body.textContent).toBe(before);
    expect(document.querySelector("[data-device-ask], [data-device-line], [data-region=devices]")).toBeNull();
    expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/v1/devices"))).toHaveLength(0);
  });

  it("without devices in the document asks the server nothing about devices", async () => {
    server.write("m", said("go", "x"));
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/devices")) return new Response("[]", { status: 200 });
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(view(null, true));
    await tick(100);
    expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/v1/devices"))).toHaveLength(0);
  });

  it("keeps the strip and its End when the device list fails", async () => {
    const now = Date.now();
    const windowDoc: ChatDevice = {
      id: "h1", name: "pc", visit: "v",
      from: new Date(now).toISOString(), until: new Date(now + 5 * 60_000).toISOString(),
      ending: null, ask: null,
    };
    server.state = state(1, { devices: [windowDoc] });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/devices")) return new Response("broken", { status: 500 });
      if (url.includes("/api/v1/chat-record/") && init?.method === "DELETE") return new Response(JSON.stringify({ ok: true }), { status: 200 });
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(view(null, true));
    await tick(100);
    expect(within(document.querySelector("[data-region=devices]")!).getByRole("status").textContent).toBe("5 min left");
    fireEvent.click(screen.getByRole("button", { name: "End" }));
    await tick(100);
    expect(fetchMock.mock.calls.some(([u, i]) => String(u).endsWith("/api/v1/chat-record/chats/c/devices/h1") && i?.method === "DELETE")).toBe(true);
  });
});
