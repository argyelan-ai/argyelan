import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
vi.hoisted(() => { process.env.NEXT_PUBLIC_API_URL = "https://mc.example"; });

import { DevicesProvider } from "../DevicesProvider";
import { DeviceSetup } from "../DeviceSetup";
import { useDevices } from "../devices";

const clip = vi.hoisted(() => ({ texts: [] as string[], ok: true }));
vi.mock("@/lib/clipboard", () => ({ copyText: async (text: string) => (clip.texts.push(text), clip.ok) }));

type Call = { url: string; method: string; body: unknown; init: RequestInit };
let calls: Call[] = [];

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
const raw = (over: Record<string, unknown> = {}) => ({
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "waiting", reach: null, locked: false, hostKey: null, checkedAt: null,
  removingSince: null, openVisits: [], ...over,
});

function install(handler: (c: Call) => Response | Promise<Response> | undefined) {
  calls = [];
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const c: Call = { url, method, body, init: init ?? {} };
    calls.push(c);
    const res = await handler(c);
    if (!res) throw new Error(`unhandled ${method} ${url}`);
    return res;
  });
}

function Page() {
  const d = useDevices();
  return d ? <DeviceSetup device={d.devices[0]} onDone={() => {}} /> : null;
}

const mount = (handler: (c: Call) => Response | Promise<Response> | undefined) => {
  install(handler);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DevicesProvider><Page /></DevicesProvider>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue("Mozilla/5.0 (Windows NT 10.0)");
  window.localStorage.clear();
  window.sessionStorage.clear();
  clip.texts.length = 0;
  clip.ok = true;
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
afterAll(() => {
  delete process.env.NEXT_PUBLIC_API_URL;
});

describe("the setup page", () => {
  it("asks for no command when opened, asks once on Copy, is quiet while making, then copies", async () => {
    let release: (r: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => (release = resolve));
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return pending;
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    expect(calls.filter((c) => c.url.endsWith("/setup"))).toHaveLength(0);
    const button = screen.getByRole("button", { name: "Copy command" });
    fireEvent.click(button);
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/setup")).length).toBe(1));
    expect(button).toBeDisabled();
    expect(clip.texts).toEqual([]);
    await act(async () => release(json(200, { command: "the secret command", setup: "waiting" })));
    await waitFor(() => expect(clip.texts).toEqual(["the secret command"]));
    expect(calls.find((c) => c.url.endsWith("/setup"))!.body).toBeUndefined();
    expect(JSON.stringify({ ...window.localStorage, ...window.sessionStorage })).not.toContain("secret command");
    expect(window.location.href).not.toContain("secret");
  });

  it("Show command asks for the command too, and a refused copy shows it", async () => {
    clip.ok = false;
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "waiting" });
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await screen.findByRole("alert");
    expect(screen.getByRole("alert").textContent).toContain("Copying doesn't work");
    expect(screen.getByTestId("device-command").textContent).toBe("the command");
    expect(screen.getByRole("button", { name: "Connect" })).toBeTruthy();
    expect(clip.texts).toEqual(["the command"]);
  });

  it("reloading the page does not ask for a new command", async () => {
    const handler = (c: Call) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "waiting" });
      return undefined;
    };
    const first = mount(handler);
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/setup"))).toHaveLength(1));
    first.unmount();
    calls = [];
    mount(handler);
    await screen.findByRole("button", { name: "Copy command" });
    expect(calls.filter((c) => c.url.endsWith("/setup"))).toHaveLength(0);
  });

  it("the Show command button fetches before showing", async () => {
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the shown command", setup: "waiting" });
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    fireEvent.click(screen.getByRole("button", { name: "What does the command do?" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Show command" })); });
    await waitFor(() => expect(screen.getByTestId("device-command").textContent).toBe("the shown command"));
    expect(calls.filter((c) => c.url.endsWith("/setup"))).toHaveLength(1);
  });

  it("pasting the PC's answer sends the host-key route with exactly the line", async () => {
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "waiting" });
      if (c.method === "POST" && c.url.endsWith("/check")) return json(200, raw({ reach: null }));
      if (c.method === "PUT" && c.url.endsWith("/host-key")) return json(200, raw({ setup: "ready", reach: "ok", hostKey: "ssh-ed25519 KEY" }));
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await waitFor(() => expect(screen.getByRole("button", { name: "Connect" })).toBeTruthy());
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Connect" })); });
    const input = await screen.findByLabelText("Paste the PC's answer");
    fireEvent.change(input, { target: { value: " ssh-ed25519 KEY " } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Connect" })); });
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/host-key")).length).toBe(1));
    const put = calls.find((c) => c.url.endsWith("/host-key"))!;
    expect(put.method).toBe("PUT");
    expect(put.body).toEqual({ line: "ssh-ed25519 KEY" });
  });

  it.each(["refused", "closed"] as const)("Copy again after %s fetches and copies a new command", async (why) => {
    let setups = 0;
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) {
        setups++;
        return json(200, { command: `command ${setups}`, setup: "waiting" });
      }
      if (c.method === "POST" && c.url.endsWith("/check")) return json(200, raw({ reach: why, hostKey: "ssh-ed25519 KEY", setup: "waiting" }));
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await waitFor(() => expect(clip.texts).toEqual(["command 1"]));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Connect" })); });
    await waitFor(() => expect(screen.getByRole("button", { name: "Copy again" })).toBeTruthy());
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy again" })); });
    await waitFor(() => expect(setups).toBe(2));
    expect(clip.texts.at(-1)).toBe("command 2");
  });

  it("Copy again after 14 minutes fetches a new command", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2027-01-02T10:00:00Z"));
    let setups = 0;
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) {
        setups++;
        return json(200, { command: `command ${setups}`, setup: "waiting" });
      }
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await waitFor(() => expect(clip.texts).toEqual(["command 1"]));
    vi.setSystemTime(new Date("2027-01-02T10:14:00Z"));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy again" })); });
    await waitFor(() => expect(setups).toBe(2));
    expect(clip.texts.at(-1)).toBe("command 2");
  });

  it("reads the device list again every few seconds while it waits, and stops when left", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    const result = mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "waiting" });
      return undefined;
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    screen.getByRole("button", { name: "Copy command" });
    const before = calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(3_500); });
    const during = calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length;
    expect(during).toBeGreaterThan(before);
    result.unmount();
    const after = calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length).toBe(after);
  });
});

describe("setting up a device without access or with a refusal", () => {
  it("asks for a missing register address first, then creates and sets up", async () => {
    let current = [raw({ setup: "none", address: null, hostKey: null, reach: null })];
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, current);
      if (c.method === "POST" && c.url.endsWith("/api/v1/devices")) {
        current = [raw({ setup: "waiting", hostKey: null, reach: null })];
        return json(200, current[0]);
      }
      if (c.method === "POST" && c.url.endsWith("/api/v1/devices/h1/setup")) return json(200, { command: "the command", setup: "waiting" });
      return undefined;
    });
    await screen.findByLabelText("Address on your home network");
    expect(screen.queryByRole("button", { name: "Copy command" })).toBeNull();
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    fireEvent.change(screen.getByLabelText("Address on your home network"), { target: { value: " 192.0.2.30 " } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Continue" })); });
    await screen.findByRole("button", { name: "Copy command" });
    expect(calls.filter((c) => c.method === "POST").map((c) => `${new URL(c.url).pathname}:${JSON.stringify(c.body ?? null)}`)).toEqual([
      `/api/v1/devices:${JSON.stringify({ hostId: "h1", address: "192.0.2.30" })}`,
    ]);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(2));
    expect(calls.filter((c) => c.method === "POST").map((c) => `${new URL(c.url).pathname}:${JSON.stringify(c.body ?? null)}`)).toEqual([
      `/api/v1/devices:${JSON.stringify({ hostId: "h1", address: "192.0.2.30" })}`,
      `/api/v1/devices/h1/setup:null`,
    ]);
  });

  it("a setup refusal shows Try again and the control sends again", async () => {
    let tries = 0;
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/setup")) {
        tries++;
        if (tries === 1) return json(409, { detail: { reason: "busy" } });
        return json(200, { command: "the command", setup: "waiting" });
      }
      return undefined;
    });
    await screen.findByRole("button", { name: "Copy command" });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Copy command" })); });
    expect((await screen.findByRole("alert")).textContent).toBe("Couldn't make the setup command. Please try again.");
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Try again" })); });
    await screen.findByRole("button", { name: "Copy command" });
    expect(calls.filter((c) => c.method === "POST" && c.url.endsWith("/setup"))).toHaveLength(2);
  });

  it("a phone that opens the page does not void the command copied at the PC", async () => {
    vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue("Mozilla/5.0 (iPhone)");
    mount((c) => (c.method === "GET" && c.url.endsWith("/api/v1/devices") ? json(200, [raw()]) : undefined));
    await screen.findByRole("button", { name: "Got it" });
    expect(calls.filter((c) => c.method === "POST")).toEqual([]);
  });

  it("polls a formerly ready device until ready, ok and checked after the page was opened", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date("2027-01-02T10:00:00Z"));
    let current = [raw({ setup: "ready", reach: "ok", hostKey: "ssh-ed25519 KEY", checkedAt: "2027-01-02T09:00:00Z" })];
    mount((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, current);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "ready" });
      return undefined;
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(150); });
    screen.getByRole("button", { name: "Copy command" });
    expect(screen.queryByText("Connected")).toBeNull();
    current = [raw({ setup: "ready", reach: "ok", hostKey: "ssh-ed25519 KEY", checkedAt: "2027-01-02T10:00:05Z" })];
    await act(async () => { await vi.advanceTimersByTimeAsync(3_500); });
    expect(screen.getByText("Connected")).toBeTruthy();
    const doneCalls = calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(calls.filter((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices")).length).toBe(doneCalls);
  });
});
