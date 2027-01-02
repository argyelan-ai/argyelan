import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ChatDevice } from "@/lib/chatCore/types";
import { DeviceAskCard } from "../DeviceAskCard";
import { DevicesProvider } from "../DevicesProvider";
import { DevicesContext, type Device, type Devices } from "../devices";

vi.mock("@/hooks/useSteadyTap", () => ({
  useSteadyTap: () => ({
    card: { current: null },
    wanted: { current: null },
    buttons: { current: null },
    shut: false,
    shutLight: false,
    read: true,
    long: false,
    watch: {},
    press: (_yes: boolean, then: () => void) => () => then(),
  }),
}));

const pc: Device = { id: "d", name: "Windows PC", address: "192.0.2.20", account: "argyelan", setup: "ready", reach: "ok", locked: false, grants: [], visits: [] };
const ctx = (over: Partial<Devices> = {}): Devices => ({
  devices: [pc], cleanup: null, command: null, secureSite: null, link: { kind: "idle" },
  allow: vi.fn(), end: vi.fn(), settle: vi.fn(), retry: vi.fn(), setLocked: vi.fn(), loadVisits: vi.fn(),
  add: vi.fn(), setAddress: vi.fn(), begin: vi.fn(), renew: vi.fn(), connect: vi.fn(), remove: vi.fn(), forget: vi.fn(),
  ...over,
});

const item = (over: Partial<ChatDevice["ask"]> = {}): ChatDevice => ({
  id: "d", name: "pc", visit: "v", from: null, until: null, ending: null,
  ask: { visit: "v", wants: "access", why: "I want to look.", command: "Get-Service", at: null, ...over },
});

const show = (ui: React.ReactNode, over: Partial<Devices> = {}) =>
  render(<DevicesContext.Provider value={ctx(over)}>{ui}</DevicesContext.Provider>);

const bodyOf = (call: unknown[]) => JSON.parse(String((call[1] as RequestInit).body));

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("the device ask card from the state document", () => {
  it("sends the visit the person saw, the span and this browser's time zone as one PUT", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 200 }));
    show(<DeviceAskCard chatId="c" item={item()} />);
    expect(screen.getByRole("heading", { name: "May I use your PC “Windows PC”?" })).toBeTruthy();
    expect(screen.getByText("After that, further commands run without asking.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    const call = fetchSpy.mock.calls[0];
    expect(call[0]).toBe("/api/v1/chat-record/chats/c/devices/d");
    expect((call[1] as RequestInit).method).toBe("PUT");
    expect(bodyOf(call)).toEqual({
      visit: "v",
      span: "hour",
      tz: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    });
  });

  it("uses the browser's own time zone for today", async () => {
    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({ timeZone: "America/New_York" } as Intl.ResolvedDateTimeFormatOptions);
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 200 }));
    show(<DeviceAskCard chatId="c" item={item()} />);
    fireEvent.click(screen.getByRole("button", { name: /^Yes, until / }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    expect(bodyOf(fetchSpy.mock.calls[0])).toEqual({ visit: "v", span: "today", tz: "America/New_York" });
  });

  it("No sends one decline with the visit", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 200 }));
    show(<DeviceAskCard chatId="c" item={item()} />);
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    const call = fetchSpy.mock.calls[0];
    expect(call[0]).toBe("/api/v1/chat-record/chats/c/devices/d/decline");
    expect((call[1] as RequestInit).method).toBe("POST");
    expect(bodyOf(call)).toEqual({ visit: "v" });
  });

  it("is quiet while the answer is on its way", async () => {
    let done: (r: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => (done = resolve));
    vi.spyOn(globalThis, "fetch").mockReturnValue(pending);
    show(<DeviceAskCard chatId="c" item={item()} />);
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "No" })).toBeDisabled());
    await act(async () => done(new Response("{}", { status: 200 })));
    expect(screen.getByRole("button", { name: "No" })).toBeDisabled();
  });

  it("stays and says so when the answer fails", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: { reason: "not_ready" } }), { status: 409 }));
    show(<DeviceAskCard chatId="c" item={item()} />);
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Your no may not have arrived. Without a yes this chat gets no access.");
    expect(screen.getByRole("heading", { name: "May I use your PC “Windows PC”?" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "No" })).not.toBeDisabled();
  });

  it("409 visit_over says the ask is over and never sends again by itself", async () => {
    vi.useFakeTimers();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: { reason: "visit_over" } }), { status: 409 }));
    show(<DeviceAskCard chatId="c" item={item()} />);
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    await act(async () => { await Promise.resolve(); });
    expect(screen.getByRole("alert").textContent).toBe("This request is over.");
    await act(async () => { vi.advanceTimersByTime(120_000); });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "No" })).toBeDisabled();
    vi.useRealTimers();
  });

  it("works from the state document alone when the device list is not there", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 200 }));
    render(<DeviceAskCard chatId="c" item={item()} />);
    expect(screen.getByRole("heading", { name: "May I use your PC “pc”?" })).toBeTruthy();
    expect(screen.getByText("After that, further commands run without asking.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    expect(bodyOf(fetchSpy.mock.calls[0])).toEqual({ visit: "v" });
  });

  it("reads the device list again after the card's answer", async () => {
    let gets = 0;
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/devices")) {
        gets++;
        return new Response(JSON.stringify([{ id: "d", slug: "pc", name: "Windows PC", address: "192.0.2.20", account: "argyelan", setup: "ready", reach: "ok", locked: false, hostKey: null, checkedAt: null, openVisits: [] }]), { status: 200 });
      }
      if (url.includes("/api/v1/chat-record/")) return new Response("{}", { status: 200 });
      return new Response("{}", { status: 404 });
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <DevicesProvider><DeviceAskCard chatId="c" item={item()} /></DevicesProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(gets).toBe(1));
    await screen.findByRole("heading", { name: "May I use your PC “Windows PC”?" });
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    await waitFor(() => expect(fetchSpy.mock.calls.some(([u]) => String(u).includes("/api/v1/chat-record/"))).toBe(true));
    await waitFor(() => expect(gets).toBeGreaterThanOrEqual(2));
  });

  it("finds the device by id only, never by name", () => {
    const other: Device = { ...pc, id: "other", name: "Windows PC", account: "other-account" };
    show(<DeviceAskCard chatId="c" item={{ ...item(), id: "d", name: "Windows PC" }} />, { devices: [other] });
    expect(screen.queryByText(/other-account/)).toBeNull();
    expect(screen.getByRole("heading", { name: "May I use your PC “Windows PC”?" })).toBeTruthy();
  });

  it("opens a long command with the count of the remaining lines", () => {
    const command = Array.from({ length: 88 }, (_, i) => `line ${i + 1}`).join("\n");
    show(<DeviceAskCard chatId="c" item={item({ command })} />);
    const pre = () => document.querySelector("pre")!.textContent ?? "";
    expect(pre()).toContain("line 4");
    expect(pre()).not.toContain("line 5");
    const toggle = screen.getByRole("button", { name: "Show all lines (84 more)" });
    fireEvent.click(toggle);
    expect(pre()).toContain("line 88");
    expect(screen.getByRole("button", { name: "Show less" })).toBeTruthy();
  });
});
