import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DevicesProvider } from "../DevicesProvider";
import { DevicesSection } from "../DevicesSection";
import { DeviceSheet } from "../DeviceSheet";
import { ChatDevices } from "../ChatDevices";
import { useDevices } from "../devices";

const nav = vi.hoisted(() => ({ search: "section=devices", push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  usePathname: () => "/settings",
  useSearchParams: () => new URLSearchParams(nav.search),
}));

let getCalls = 0;
let status = 200;
let body: unknown = [];
const rawDevice = {
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 KEY", checkedAt: null,
  removingSince: null, openVisits: [],
};
const response = () => new Response(JSON.stringify(body), { status });

let visible = true;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
  getCalls = 0;
  status = 200;
  body = [];
  visible = true;
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (visible ? "visible" : "hidden") });
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = String(input);
    if (url.endsWith("/api/v1/devices")) {
      getCalls++;
      return response();
    }
    return new Response("{}", { status: 404 });
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  delete (document as unknown as Record<string, unknown>).visibilityState;
});

const mount = () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DevicesProvider><DevicesSection /></DevicesProvider>
    </QueryClientProvider>,
  );
};

const mountWith = (ui: React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}><DevicesProvider>{ui}</DevicesProvider></QueryClientProvider>);
};

describe("the list in the devices section", () => {
  it("reads every 15 s while visible, pauses hidden and reads at once when the page comes back", async () => {
    const view = mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    screen.getByRole("heading", { level: 2, name: "Devices" });
    expect(getCalls).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(getCalls).toBe(2);
    visible = false;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(31_000);
    });
    expect(getCalls).toBe(2);
    visible = true;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(getCalls).toBe(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(getCalls).toBe(4);
    view.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(getCalls).toBe(4);
  });

  it("does not poll when the server answered devices_off", async () => {
    status = 409;
    body = { detail: { reason: "devices_off" } };
    const view = mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(getCalls).toBe(1);
    view.unmount();
  });

  it("keeps an old list on failure, one line on top, and goes on trying", async () => {
    vi.setSystemTime(new Date("2027-01-02T14:00:00Z"));
    status = 200;
    body = [rawDevice];
    mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBe(1);
    screen.getByText("Study");
    status = 500;
    body = {};
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getCalls).toBe(2);
    expect(screen.getByText(/^As of \d\d:\d\d\. Argyelan isn't responding\.$/)).toBeTruthy();
    expect(screen.getByText("Study")).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getCalls).toBe(3);
    status = 200;
    body = [rawDevice];
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getCalls).toBe(4);
    expect(screen.queryByText(/isn't responding/)).toBeNull();
  });

  it("without an old list shows one sentence and Try again, and keeps trying", async () => {
    status = 500;
    body = {};
    mount();
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBe(1);
    expect(screen.getByText("Argyelan isn't responding.")).toBeTruthy();
    expect(screen.queryByText("No PC yet")).toBeNull();
    const again = screen.getByRole("button", { name: "Try again" });
    await act(async () => { fireEvent.click(again); await vi.advanceTimersByTimeAsync(50); });
    expect(getCalls).toBe(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(getCalls).toBe(3);
  });
});


function SheetHost() {
  const d = useDevices();
  const [open, setOpen] = useState(false);
  if (!d) return null;
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Open sheet</button>
      {open ? <DeviceSheet device={d.devices[0]} open onOpenChange={setOpen} /> : null}
    </>
  );
}

describe("the sheet and the computer options are on the screen", () => {
  it("opening the sheet reads the list, polls every 15 s, and stops when left", async () => {
    body = [rawDevice];
    const view = mountWith(<SheetHost />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBe(1);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Open sheet" })); await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBeGreaterThanOrEqual(2);
    const opened = getCalls;
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(getCalls).toBe(opened + 1);
    view.unmount();
    const done = getCalls;
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(getCalls).toBe(done);
  });

  it("opening the computer options reads the list, polls, and stops when closed", async () => {
    body = [rawDevice];
    const view = mountWith(<ChatDevices chatId="c" />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(getCalls).toBe(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(getCalls).toBe(2);
    view.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(getCalls).toBe(2);
  });
});
