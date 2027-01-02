import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DevicesProvider } from "../DevicesProvider";
import { useDevices, type Devices } from "../devices";
import { DeviceHistory } from "../DeviceHistory";
import { DeviceNow } from "../DeviceNow";

type Call = { url: string; method: string; body: unknown; init: RequestInit };
let calls: Call[] = [];

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
const raw = (over: Record<string, unknown> = {}) => ({
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 KEY", checkedAt: null,
  removingSince: null, openVisits: [], ...over,
});
const openVisit = (chatId: string | null, chatTitle: string | null, over: Record<string, unknown> = {}) => ({
  id: `v-${chatId}`, hostId: "h1", chatId, chatTitle, state: "open", wants: "access", why: null, command: null,
  askedAt: null, askUntil: null, span: "hour", openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z",
  endedAt: null, endedWhy: null, createdAt: "2027-01-02T10:00:00Z", ending: null, ...over,
});

function install(handler: (c: Call) => Response | undefined) {
  calls = [];
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const c: Call = { url, method, body, init: init ?? {} };
    calls.push(c);
    const res = handler(c);
    if (!res) throw new Error(`unhandled ${method} ${url}`);
    return res;
  });
}

let latest: Devices | null = null;
function Probe({ extra }: { extra?: (d: Devices) => React.ReactNode }) {
  const d = useDevices();
  latest = d;
  return <div data-testid="probe">{d ? `on:${d.devices.length}` : "off"}{d && extra ? extra(d) : null}</div>;
}

const openProvider = async (extra?: (d: Devices) => React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <DevicesProvider>
        <Probe extra={extra} />
      </DevicesProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(latest).not.toBeNull());
  return qc;
};

const list = () => json(200, [raw()]);
const paths = (method: string) => calls.filter((c) => c.method === method).map((c) => c.url);
const listWith = (current: unknown[]) => (c: Call) => {
  if (c.method === "GET" && c.url === "/api/v1/devices") return json(200, current);
  return undefined;
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  latest = null;
});

describe("the provider's gate", () => {
  it.each([
    ["devices_off", 409],
    ["forbidden", 403],
    ["missing", 404],
  ])("gives null for %s, asks once and never retries", async (reason, status) => {
    const fetchSpy = install(() => json(status, { detail: { reason } }));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: true } } });
    render(<QueryClientProvider client={qc}><DevicesProvider><Probe /></DevicesProvider></QueryClientProvider>);
    await screen.findByText("off");
    await new Promise((r) => setTimeout(r, 40));
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(latest).toBeNull();
  });

  it("asks only while something on screen reads devices", async () => {
    const fetchSpy = install((c) => (c.method === "GET" && c.url === "/api/v1/devices" ? list() : undefined));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const plain = render(<QueryClientProvider client={qc}><DevicesProvider><div>plain</div></DevicesProvider></QueryClientProvider>);
    await new Promise((r) => setTimeout(r, 20));
    expect(fetchSpy).not.toHaveBeenCalled();
    plain.rerender(<QueryClientProvider client={qc}><DevicesProvider><Probe /></DevicesProvider></QueryClientProvider>);
    await screen.findByText("on:1");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });
});

describe("the provider's actions", () => {
  it("sends exact bodies for add, lock, check, settle, setup, host-key and remove, and reads the list after each", async () => {
    let current = [raw()];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url === "/api/v1/devices") {
        const added = raw({ id: "h2", name: "Other", address: "192.0.2.30" });
        current = [...current, added];
        return json(200, added);
      }
      if (c.method === "PUT" && c.url.endsWith("/lock")) {
        current = current.map((d) => ({ ...d, locked: true }));
        return json(200, current[0]);
      }
      if (c.method === "POST" && c.url.endsWith("/check")) {
        const address = c.body && typeof (c.body as { address?: unknown }).address === "string" ? (c.body as { address: string }).address : null;
        current = current.map((d) => (address ? { ...d, address, reach: "ok" } : { ...d, reach: "off" }));
        return json(200, current[0]);
      }
      if (c.method === "POST" && c.url.endsWith("/settle")) return json(200, current[0]);
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(200, { command: "the command", setup: "waiting" });
      if (c.method === "PUT" && c.url.endsWith("/host-key")) return json(200, raw());
      if (c.method === "DELETE" && c.url === "/api/v1/devices/h1") {
        current = current.map((d) => ({ ...d, setup: "removing" }));
        return json(200, current[0]);
      }
      return undefined;
    });
    await openProvider();

    await act(async () => { expect(await latest!.add("Other", "192.0.2.30")).toBe("h2"); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await waitFor(() => expect(latest!.devices).toHaveLength(2));
    await act(async () => { await latest!.setLocked("h1", true); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await waitFor(() => expect(latest!.devices.find((d) => d.id === "h1")?.locked).toBe(true));
    await act(async () => { await latest!.setAddress("h1", "192.0.2.21"); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await act(async () => { await latest!.settle("h1", "c1"); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await act(async () => { await latest!.renew("h1"); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await waitFor(() => expect(latest!.command).toBe("the command"));
    await act(async () => { latest!.connect("h1", "ssh-ed25519 LINE"); });
    await waitFor(() => expect(latest!.link.kind).toBe("ok"));
    await waitFor(() => expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" }));
    await act(async () => { await latest!.remove("h1"); });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    await waitFor(() => expect(latest!.devices.find((d) => d.id === "h1")?.setup).toBe("removing"));

    expect(calls.filter((c) => c.method === "POST" && c.url === "/api/v1/devices").map((c) => c.body)).toEqual([{ name: "Other", address: "192.0.2.30" }]);
    expect(calls.filter((c) => c.url.endsWith("/lock")).map((c) => c.body)).toEqual([{ locked: true }]);
    expect(calls.filter((c) => c.url.endsWith("/check") && c.body && "address" in (c.body as object)).map((c) => c.body)).toEqual([{ address: "192.0.2.21" }]);
    expect(calls.filter((c) => c.url.endsWith("/settle")).map((c) => [c.body, c.init.method])).toEqual([[undefined, "POST"]]);
    expect(calls.filter((c) => c.url.endsWith("/setup")).map((c) => c.body)).toEqual([undefined]);
    expect(calls.filter((c) => c.url.endsWith("/host-key")).map((c) => c.body)).toEqual([{ line: "ssh-ed25519 LINE" }]);
    expect(calls.filter((c) => c.method === "DELETE" && c.url === "/api/v1/devices/h1").map((c) => c.body)).toEqual([undefined]);
  });

  it.each([
    ["allow", (d: Devices) => d.allow("h1", "c1", "hour"), "/api/v1/chat-record/"],
    ["end", (d: Devices) => d.end("h1", "c1"), "/api/v1/chat-record/"],
    ["settle", (d: Devices) => d.settle("h1", "c1"), "/api/v1/devices/h1/settle"],
    ["lock", (d: Devices) => d.setLocked("h1", true), "/api/v1/devices/h1/lock"],
    ["address", (d: Devices) => d.setAddress("h1", "192.0.2.21"), "/api/v1/devices/h1/check"],
    ["remove", (d: Devices) => d.remove("h1"), "/api/v1/devices/h1"],
    ["forget", (d: Devices) => d.forget("h1"), "/api/v1/devices/h1?forget=true"],
    ["add", (d: Devices) => d.add("Other", "192.0.2.30"), "/api/v1/devices"],
  ])("a %s refusal rejects and reads the list again", async (_name, action, target) => {
    install((c) => {
      const g = listWith([raw({ openVisits: [openVisit("c1", "One")] })])(c);
      if (g) return g;
      if (c.url.includes(target) && c.method !== "GET") return json(409, { detail: { reason: "busy" } });
      return undefined;
    });
    await openProvider();
    let failed = false;
    await act(async () => {
      try { await action(latest!); } catch { failed = true; }
    });
    expect(failed).toBe(true);
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
  });

  it("does not invent a grant after allow or keep one after end: the list decides", async () => {
    let current = [raw({ openVisits: [] })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "PUT" && c.url.startsWith("/api/v1/chat-record/")) return json(200, { ok: true });
      if (c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/")) return json(200, { ok: true });
      return undefined;
    });
    await openProvider();
    await act(async () => { await latest!.allow("h1", "c1", "hour"); });
    expect(latest!.devices[0].grants).toEqual([]);
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });

    current = [raw({ openVisits: [openVisit("c1", "One")] })];
    // A fresh provider sees the open visit; the chat route's small 200 body does not close it.
    cleanup();
    calls = [];
    await openProvider();
    expect(latest!.devices[0].grants).toHaveLength(1);
    await act(async () => { await latest!.end("h1", "c1"); });
    expect(latest!.devices[0].grants).toHaveLength(1);
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
  });

  it("sends no body for an address-less check and retry", async () => {
    let current = [raw()];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) {
        const address = c.body && typeof (c.body as { address?: unknown }).address === "string" ? (c.body as { address: string }).address : null;
        current = current.map((d) => (address ? { ...d, address, reach: "ok" } : { ...d, reach: "off" }));
        return json(200, current[0]);
      }
      return undefined;
    });
    await openProvider();
    await act(async () => { await latest!.retry("h1"); });
    await waitFor(() => expect(latest!.devices[0].reach).toBe("unreachable"));
    await act(async () => { latest!.connect("h1"); });
    await waitFor(() => expect(latest!.link).toEqual({ kind: "failed", why: "off" }));
    const checks = calls.filter((c) => c.url.endsWith("/check"));
    expect(checks.map((c) => c.body)).toEqual([{}, {}]);
  });

  it("allows without an ask with crypto.randomUUID directly and a double tap sends one", async () => {
    const uuid = vi.spyOn(globalThis.crypto, "randomUUID")
      .mockReturnValueOnce("11111111-1111-4111-8111-111111111111")
      .mockReturnValueOnce("22222222-2222-4222-8222-222222222222");
    install((c) => {
      const g = listWith([raw({ openVisits: [] })])(c);
      if (g) return g;
      if (c.method === "PUT" && c.url.startsWith("/api/v1/chat-record/")) return json(200, { ok: true });
      return undefined;
    });
    await openProvider();
    await act(async () => {
      await Promise.all([latest!.allow("h1", "c1", "hour"), latest!.allow("h1", "c1", "hour")]);
    });
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(1);
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.url).toBe("/api/v1/chat-record/chats/c1/devices/h1");
    const body = put.body as { visit: string; span: string; tz: string };
    expect(Object.keys(body).sort()).toEqual(["span", "tz", "visit"]);
    expect(body.visit).toBe("11111111-1111-4111-8111-111111111111");
    expect(body.span).toBe("hour");
    expect(body.tz).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
    expect(uuid).toHaveBeenCalledTimes(1);
    await act(async () => { await latest!.allow("h1", "c1", "today"); });
    const second = calls.filter((c) => c.method === "PUT")[1].body as { visit: string };
    expect(second.visit).toBe("22222222-2222-4222-8222-222222222222");
  });

  it("ends a chat's window with a DELETE and keeps the two chats apart", async () => {
    let current = [raw({ openVisits: [openVisit("c1", "One"), openVisit("c2", "Two")] })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/")) {
        current = [raw({ openVisits: [openVisit("c2", "Two")] })];
        return json(200, { ok: true });
      }
      return undefined;
    });
    await openProvider();
    expect(latest!.devices[0].grants.map((g) => g.chat)).toEqual(["One", "Two"]);
    await act(async () => { await latest!.end("h1", "c1"); });
    await waitFor(() => expect(latest!.devices[0].grants.map((g) => g.chatId)).toEqual(["c2"]));
    const del = calls.find((c) => c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/"))!;
    expect(del.url).toBe("/api/v1/chat-record/chats/c1/devices/h1");
    expect(del.body).toBeUndefined();
  });

  it("a stop that was not confirmed twice says again from the answer of the second try", async () => {
    const current = [raw({ openVisits: [openVisit("c1", "One", { ending: "unsure" })] })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/")) return json(200, { ok: true });
      return undefined;
    });
    await openProvider();
    expect(latest!.devices[0].grants[0]).toMatchObject({ chatId: "c1", ending: "unsure" });
    expect(latest!.devices[0].grants[0].again).toBeUndefined();
    await act(async () => { await latest!.end("h1", "c1"); });
    await waitFor(() => expect(latest!.devices[0].grants[0].again).toBe(true));

    cleanup();
    calls = [];
    const current2 = [raw({ openVisits: [openVisit("c1", "One")] })];
    install((c) => {
      const g = listWith(current2)(c);
      if (g) return g;
      if (c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/")) return json(200, { ok: true });
      return undefined;
    });
    await openProvider();
    expect(latest!.devices[0].grants[0].ending).toBeUndefined();
    await act(async () => { await latest!.end("h1", "c1"); });
    expect(latest!.devices[0].grants[0].ending).toBeUndefined();
    expect(latest!.devices[0].grants[0].again).toBeUndefined();
  });

  it("loads the history 20 a page and asks for the next page with before", async () => {
    const visits = (count: number, start: number) => Array.from({ length: count }, (_, i) => ({
      id: `v${start + i}`, hostId: "h1", chatId: "c1", chatTitle: "Chat", state: "open", wants: "access",
      why: null, command: null, askedAt: null, askUntil: null, span: "hour", openedAt: "2027-01-02T10:00:00Z",
      until: "2027-01-02T11:00:00Z", endedAt: null, endedWhy: null, createdAt: "2027-01-02T10:00:00Z", runs: [],
    }));
    install((c) => {
      const g = listWith([raw({ openVisits: [] })])(c);
      if (g) return g;
      if (c.method === "GET" && c.url === "/api/v1/devices/h1/visits") return json(200, { visits: visits(20, 0), hasMore: true, nextBefore: "v19" });
      if (c.method === "GET" && c.url === "/api/v1/devices/h1/visits?before=v19") return json(200, { visits: visits(1, 20), hasMore: false, nextBefore: null });
      return undefined;
    });
    await openProvider((d) => <DeviceHistory device={d.devices[0]} />);
    await waitFor(() => expect(latest!.devices[0].visits).toHaveLength(20));
    expect(latest!.devices[0].nextBefore).toBe("v19");
    screen.getByRole("button", { name: "Load older" });
    await act(async () => { screen.getByRole("button", { name: "Load older" }).click(); });
    await waitFor(() => expect(latest!.devices[0].visits).toHaveLength(21));
    expect(latest!.devices[0].nextBefore).toBeNull();
    expect(paths("GET").filter((u) => u.includes("/visits"))).toEqual([
      "/api/v1/devices/h1/visits",
      "/api/v1/devices/h1/visits?before=v19",
    ]);
  });

  it("setup none makes the access only; the command waits for the tap", async () => {
    let current = [raw({ setup: "none", hostKey: null, reach: null })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url === "/api/v1/devices") {
        expect(c.body).toEqual({ hostId: "h1", address: "192.0.2.20" });
        current = [raw({ setup: "waiting", hostKey: null, reach: null })];
        return json(200, current[0]);
      }
      if (c.method === "POST" && c.url.endsWith("/setup") && c.url.includes("/api/v1/devices/h1/")) return json(200, { command: "the command", setup: "waiting" });
      return undefined;
    });
    await openProvider();
    await act(async () => { await latest!.begin("h1", "192.0.2.20"); });
    expect(latest!.command).toBeNull();
    expect(calls.filter((c) => c.method === "POST").map((c) => `${c.method} ${c.url}`)).toEqual(["POST /api/v1/devices"]);
    await act(async () => { expect(await latest!.renew("h1")).toBe("the command"); });
    expect(latest!.command).toBe("the command");
    expect(calls.filter((c) => c.method === "POST").map((c) => `${c.method} ${c.url}`)).toEqual([
      "POST /api/v1/devices",
      "POST /api/v1/devices/h1/setup",
    ]);
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
  });

  it("a new address closes only if the answer carries it; off and changed say why", async () => {
    let current = [raw({ address: "192.0.2.20", reach: "ok" })];
    let mode: "ok" | "off" | "changed" = "off";
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) {
        current = current.map((d) => ({ ...d, reach: mode === "changed" ? "changed" : mode === "off" ? "off" : "ok", address: mode === "ok" ? "192.0.2.21" : "192.0.2.20" }));
        return json(200, current[0]);
      }
      return undefined;
    });
    await openProvider();
    await expect(latest!.setAddress("h1", "192.0.2.21")).rejects.toMatchObject({ why: "off" });
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
    mode = "changed";
    await expect(latest!.setAddress("h1", "192.0.2.21")).rejects.toMatchObject({ why: "changed" });
    mode = "ok";
    await expect(latest!.setAddress("h1", "192.0.2.21")).resolves.toBeUndefined();
    await waitFor(() => expect(latest!.devices[0].address).toBe("192.0.2.21"));
  });

  it("a setup refusal other than https_needed is failed, not being made for ever", async () => {
    install((c) => {
      const g = listWith([raw({ setup: "waiting" })])(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(409, { detail: { reason: "busy" } });
      return undefined;
    });
    await openProvider();
    let failed = false;
    await act(async () => {
      try { await latest!.renew("h1"); } catch { failed = true; }
    });
    expect(failed).toBe(true);
    expect(latest!.command).toBe("failed");
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
  });

  it("maps https_needed to insecure and host-key refusal to a link problem a person can go on from", async () => {
    install((c) => {
      const g = listWith([raw({ setup: "waiting" })])(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/setup")) return json(409, { detail: { reason: "https_needed" } });
      if (c.method === "PUT" && c.url.endsWith("/host-key")) return json(422, { detail: { reason: "bad_host_key" } });
      return undefined;
    });
    await openProvider();
    await act(async () => { await latest!.renew("h1").catch(() => {}); });
    expect(latest!.command).toBe("insecure");
    await act(async () => { latest!.connect("h1", "ssh-ed25519 BAD"); });
    await waitFor(() => expect(latest!.link.kind).toBe("failed"));
    expect(latest!.link.kind === "failed" && latest!.link.why).not.toBe("silent");
    await act(async () => { latest!.connect("h1", "ssh-ed25519 BAD2"); });
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/host-key")).length).toBe(2));
  });

  it("connected needs setup ready and reach ok; no_key differs by host key", async () => {
    let current = [raw({ setup: "waiting", reach: "ok", hostKey: "ssh-ed25519 KEY" })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) return json(200, current[0]);
      return undefined;
    });
    await openProvider();
    await act(async () => { latest!.connect("h1"); });
    await waitFor(() => expect(latest!.link.kind).toBe("failed"));

    cleanup();
    calls = [];
    current = [raw({ setup: "ready", reach: "ok", hostKey: "ssh-ed25519 KEY" })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) return json(200, current[0]);
      return undefined;
    });
    await openProvider();
    await act(async () => { latest!.connect("h1"); });
    await waitFor(() => expect(latest!.link).toEqual({ kind: "ok" }));

    cleanup();
    calls = [];
    current = [raw({ setup: "waiting", reach: null, hostKey: null })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) return json(409, { detail: { reason: "no_key" } });
      return undefined;
    });
    await openProvider();
    await act(async () => { latest!.connect("h1"); });
    await waitFor(() => expect(latest!.link).toEqual({ kind: "failed", why: "silent" }));

    cleanup();
    calls = [];
    current = [raw({ setup: "waiting", reach: null, hostKey: "ssh-ed25519 KEY" })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "POST" && c.url.endsWith("/check")) return json(409, { detail: { reason: "no_key" } });
      return undefined;
    });
    await openProvider();
    await act(async () => { latest!.connect("h1"); });
    await waitFor(() => expect(latest!.link).toEqual({ kind: "failed", why: "expired" }));
  });

  it("forget sends ?forget=true and takes the device off the list after reading it again", async () => {
    let current = [raw()];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "DELETE" && c.url === "/api/v1/devices/h1?forget=true") {
        current = [];
        return new Response(null, { status: 204 });
      }
      return undefined;
    });
    await openProvider();
    await act(async () => { await latest!.forget("h1"); });
    await waitFor(() => expect(latest!.devices).toHaveLength(0));
    expect(calls.some((c) => c.url.includes("forget=true"))).toBe(true);
    expect(calls.at(-1)).toMatchObject({ method: "GET", url: "/api/v1/devices" });
  });
});

describe("a device that goes while its page is open", () => {
  it("shows the removed device and sends a person on", async () => {
    let current = [raw({ openVisits: [openVisit("c1", "One")] })];
    install((c) => {
      const g = listWith(current)(c);
      if (g) return g;
      if (c.method === "DELETE" && c.url.startsWith("/api/v1/chat-record/")) {
        current = [raw({ openVisits: [] })];
        return json(200, { ok: true });
      }
      return undefined;
    });
    await openProvider((d) => <DeviceNow device={d.devices[0]} onPage={() => {}} />);
    expect(screen.getByText("Chat “One” has access")).toBeTruthy();
    await act(async () => { await latest!.end("h1", "c1"); });
    await waitFor(() => expect(latest!.devices[0].grants).toHaveLength(0));
    expect(screen.getByText("No chat has access")).toBeTruthy();
  });
});


describe("request time limits", () => {
  const abortable = (handler: (c: Call) => Response | Promise<Response> | undefined) => {
    calls = [];
    return vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      const c: Call = { url, method, body, init: init ?? {} };
      calls.push(c);
      const res = handler(c);
      if (res) return Promise.resolve(res);
      if (method === "DELETE" && url.startsWith("/api/v1/chat-record/")) {
        return new Promise<Response>((_ok, fail) => {
          c.init.signal?.addEventListener("abort", () => fail(new DOMException("Aborted", "AbortError")));
        });
      }
      if (method === "POST" && url.endsWith("/check")) {
        return new Promise<Response>((_ok, fail) => {
          c.init.signal?.addEventListener("abort", () => fail(new DOMException("Aborted", "AbortError")));
        });
      }
      return Promise.resolve(new Response("{}", { status: 404 }));
    });
  };

  it("15 s for End: rejects, aborts the signal, reports no answer and a second tap sends again", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    abortable((c) => (c.method === "GET" && c.url === "/api/v1/devices" ? list() : undefined));
    latest = null;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><DevicesProvider><Probe /></DevicesProvider></QueryClientProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(latest).not.toBeNull();
    let first: Promise<void> = Promise.resolve();
    await act(async () => {
      first = latest!.end("h1", "c1");
      await vi.advanceTimersByTimeAsync(14_900);
    });
    let settled = false;
    void first.then(() => (settled = true), () => (settled = true));
    expect(settled).toBe(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    await expect(first).rejects.toThrow();
    const del = calls.find((c) => c.method === "DELETE")!;
    expect(del.init.signal).toBeInstanceOf(AbortSignal);
    expect(del.init.signal?.aborted).toBe(true);
    await act(async () => {
      void latest!.end("h1", "c1").catch(() => {});
      await vi.advanceTimersByTimeAsync(15_100);
    });
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(2);
    vi.useRealTimers();
  });

  it("45 s for the setup page's check, 15 s for others", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    const handler = listWith([raw({ setup: "waiting", reach: null, hostKey: null })]);
    abortable((c) => handler(c));
    latest = null;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><DevicesProvider><Probe /></DevicesProvider></QueryClientProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    await act(async () => { latest!.connect("h1"); await vi.advanceTimersByTimeAsync(15_000); });
    expect(latest!.link.kind).toBe("running");
    await act(async () => { await vi.advanceTimersByTimeAsync(30_100); });
    const check = calls.find((c) => c.method === "POST" && c.url.endsWith("/check"))!;
    expect(check.init.signal).toBeInstanceOf(AbortSignal);
    expect(check.init.signal?.aborted).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(latest!.link.kind).toBe("failed");
    vi.useRealTimers();
  });
});
