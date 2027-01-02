import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ChatDevice } from "@/lib/chatCore/types";
import { DevicesProvider } from "../DevicesProvider";
import { DeviceAskCard } from "../DeviceAskCard";
import { DeviceLines } from "../DeviceLine";
import { DeviceNow } from "../DeviceNow";
import { ListProblem } from "../DeviceParts";
import { ChatDevices } from "../ChatDevices";
import { DevicesSection } from "../DevicesSection";
import { useDevices, useDevicesReload, type Devices } from "../devices";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/chat",
  useSearchParams: () => new URLSearchParams(),
}));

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

type Call = { url: string; method: string; body: unknown; init: RequestInit };
let calls: Call[] = [];

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
const raw = (over: Record<string, unknown> = {}) => ({
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 KEY", checkedAt: null,
  removingSince: null, openVisits: [], ...over,
});
const openVisit = (chatId: string, chatTitle: string, over: Record<string, unknown> = {}) => ({
  id: `v-${chatId}`, hostId: "h1", chatId, chatTitle, state: "open", wants: "access", why: null, command: null,
  askedAt: null, askUntil: null, span: "hour", openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z",
  endedAt: null, endedWhy: null, createdAt: "2027-01-02T10:00:00Z", ending: null, ...over,
});

let latest: Devices | null = null;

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

function mount(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DevicesProvider>{ui}</DevicesProvider>
    </QueryClientProvider>,
  );
}

function StateProbe() {
  latest = useDevices();
  return <span data-testid="grants">{latest?.devices[0]?.grants.length ?? -1}</span>;
}

function ReloadProbe() {
  const reload = useDevicesReload();
  return <button type="button" onClick={() => reload?.()}>reload list</button>;
}

function NowPage() {
  const d = useDevices();
  if (!d || !d.devices[0]) return null;
  return <DeviceNow device={d.devices[0]} onPage={() => {}} />;
}

const askItem = (): ChatDevice => ({
  id: "h1", name: "pc", visit: "v", from: null, until: null, ending: null,
  ask: { visit: "v", wants: "access", why: "I want to look.", command: "Get-Service", at: null },
});

const docWindow = (over: Partial<ChatDevice> = {}): ChatDevice => ({
  id: "h1", name: "pc", visit: "v",
  from: new Date(Date.now()).toISOString(), until: new Date(Date.now() + 50 * 60_000).toISOString(),
  ending: null, ask: null, ...over,
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  latest = null;
});

describe("repairs round 3", () => {
  it("A: keeps the page and its sentence while the retry is on its way, with the button disabled", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    let gets = 0;
    const { promise: pending, resolve: release } = Promise.withResolvers<Response>();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/devices")) {
        gets++;
        if (gets === 1) return new Response("broken", { status: 500 });
        return pending;
      }
      return new Response("{}", { status: 404 });
    });
    mount(<DevicesSection />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(screen.getByRole("heading", { level: 2, name: "Devices" })).toBeTruthy();
    expect(screen.getByText("Argyelan isn't responding.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(gets).toBe(2);
    expect(screen.getByRole("heading", { level: 2, name: "Devices" })).toBeTruthy();
    expect(screen.getByText("Argyelan isn't responding.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeDisabled();
    await act(async () => {
      release(new Response(JSON.stringify([raw()]), { status: 200 }));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(screen.getByText("Study")).toBeTruthy();
  });

  it("B: a tap after the first list read failed reads again, opens the problem sheet and keeps polling", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    let gets = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/devices")) {
        gets++;
        return new Response("broken", { status: 500 });
      }
      return new Response("{}", { status: 404 });
    });
    mount(<DeviceLines chatId="c" devices={[docWindow({ from: new Date(Date.now()).toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString() })]} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(gets).toBe(1);
    expect(screen.getByRole("status").textContent).toBe("5 min left");
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /pc/ }));
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(gets).toBeGreaterThanOrEqual(2);
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText("Argyelan isn't responding.")).toBeTruthy();
    const before = gets;
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(gets).toBeGreaterThan(before);
  });

  it("B: a list that arrives later opens no sheet nobody asked for", async () => {
    let gets = 0;
    const { promise: pending, resolve: release } = Promise.withResolvers<Response>();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/devices")) {
        gets++;
        return pending;
      }
      return new Response("{}", { status: 404 });
    });
    mount(<DeviceLines chatId="c" devices={[docWindow()]} />);
    await waitFor(() => expect(gets).toBe(1));
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(async () => { release(new Response(JSON.stringify([raw({ openVisits: [openVisit("c", "Study")] })]), { status: 200 })); });
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("50 min left"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("C: a yes without an answer says the access may be open", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) return Promise.reject(new Error("network"));
      return undefined;
    });
    mount(<DeviceAskCard chatId="c" item={askItem()} />);
    await screen.findByRole("heading", { name: "May I use your PC “Study”?" });
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    expect((await screen.findByRole("alert")).textContent).toBe("No answer. The access may be open.");
  });

  it("C: allowing without an answer says the access may be open", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) return Promise.reject(new Error("network"));
      return undefined;
    });
    mount(<ChatDevices chatId="c" />);
    await screen.findByText("Study");
    fireEvent.click(screen.getByRole("button", { name: "Allow Study" }));
    fireEvent.click(screen.getByRole("button", { name: /^Until / }));
    expect((await screen.findByRole("alert")).textContent).toBe("No answer. The access may be open.");
  });

  it("C: locking without an answer says whether chats can ask is unclear", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "PUT" && c.url.endsWith("/lock")) return Promise.reject(new Error("network"));
      return undefined;
    });
    mount(<NowPage />);
    await screen.findByText("No chat has access");
    fireEvent.click(screen.getByRole("switch", { name: "Chats can ask for access" }));
    expect((await screen.findByRole("alert")).textContent).toBe("No answer. Whether chats can ask is unclear.");
  });

  it("C: an address without an answer says the address may have changed", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      if (c.method === "POST" && c.url.endsWith("/check")) return Promise.reject(new Error("network"));
      return undefined;
    });
    mount(<NowPage />);
    await screen.findByText("No chat has access");
    fireEvent.click(screen.getByRole("button", { name: "Connection" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(dialog.querySelector("input")!, { target: { value: "192.0.2.21" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect((await screen.findByRole("alert")).textContent).toBe("No answer. The address may have changed.");
  });

  it("D: the sheet shows this chat's window from the chat's state at once", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw()]);
      return undefined;
    });
    mount(<DeviceLines chatId="c" devices={[docWindow()]} />);
    await screen.findByText("50 min left");
    await waitFor(() => expect(screen.getByRole("group", { name: "Study" })).toBeTruthy());
    fireEvent.click(within(screen.getByRole("group", { name: "Study" })).getAllByRole("button")[0]);
    const dialog = await screen.findByRole("dialog");
    // "Study" is the PC. The list does not name this chat yet.
    expect(within(dialog).getByText("Chat “this chat” has access")).toBeTruthy();
    expect(within(dialog).getByText("50 min left")).toBeTruthy();
  });

  it("D: the sheet names the chat by its title", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw({ openVisits: [openVisit("c", "Backup"), openVisit("d", "Other")] })]);
      return undefined;
    });
    mount(<DeviceLines chatId="c" devices={[docWindow()]} />);
    await waitFor(() => expect(screen.getByRole("group", { name: "Study" })).toBeTruthy());
    fireEvent.click(within(screen.getByRole("group", { name: "Study" })).getAllByRole("button")[0]);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Backup")).toBeTruthy();
    expect(within(dialog).getByText("Other")).toBeTruthy();
    expect(within(dialog).queryByText("this chat")).toBeNull();
  });

  it("B: a tap while the first list is on its way opens at once and asks nothing twice", async () => {
    let gets = 0;
    const { promise: pending, resolve: release } = Promise.withResolvers<Response>();
    install((c) => (c.method === "GET" && c.url.endsWith("/api/v1/devices") ? (gets++, pending) : undefined));
    mount(<DeviceLines chatId="c" devices={[docWindow()]} />);
    await waitFor(() => expect(gets).toBe(1));
    fireEvent.click(screen.getByRole("button", { name: /pc/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByText("Argyelan isn't responding.")).toBeNull();
    await act(async () => { release(json(200, [raw()])); });
    expect(await within(dialog).findByText("50 min left")).toBeTruthy();
    expect(gets).toBe(1);
  });

  it("D: an answer that overtakes the first read is no failure of the server", async () => {
    let gets = 0;
    const seen: unknown[] = [];
    const Watch = () => { seen.push(useDevices()?.listError?.kind); return null; };
    const { promise: second, resolve: release } = Promise.withResolvers<Response>();
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return ++gets === 1 ? new Promise<Response>(() => {}) : second;
      return c.method === "PUT" ? json(200, { visit: "v" }) : undefined;
    });
    mount(<><DeviceAskCard chatId="c" item={askItem()} /><Watch /></>);
    await waitFor(() => expect(gets).toBe(1));
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    await waitFor(() => expect(gets).toBe(2));
    await act(async () => { release(json(200, [raw()])); });
    expect(seen).not.toContain("failed");
  });

  it.each([
    ["no answer", () => Promise.reject(new Error("network")), "No answer. The access may be open."],
    ["a proxy's 504", () => new Response("<html>", { status: 504 }), "No answer. The access may be open."],
    ["locked", () => json(409, { detail: { reason: "locked" } }), null],
  ])("options: %s is said, and goes when a newer list knows", async (_name, answer, says) => {
    let open = false;
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw(open ? { openVisits: [openVisit("c", "Backup", { until: new Date(Date.now() + 50 * 60_000).toISOString() })] } : {})]);
      return c.method === "PUT" ? answer() : undefined;
    });
    mount(<><ChatDevices chatId="c" /><ReloadProbe /></>);
    fireEvent.click(await screen.findByRole("button", { name: /^Allow/ }));
    fireEvent.click(screen.getByRole("button", { name: "1 hour" }));
    if (says) expect((await screen.findByRole("alert")).textContent).toBe(says);
    await new Promise((r) => setTimeout(r, 20));
    open = true;
    fireEvent.click(screen.getByRole("button", { name: "reload list" }));
    await screen.findByText(/min left/);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("an old list counts nothing down: until when, no light, and a way to try again", async () => {
    let gets = 0;
    const until = new Date(Date.now() + 42 * 60_000);
    install((c) => (c.method === "GET" && c.url.endsWith("/api/v1/devices")
      ? ++gets === 1 ? json(200, [raw({ openVisits: [openVisit("c", "Backup", { until: until.toISOString() })] })]) : json(502, {})
      : undefined));
    mount(<><DevicesSection /><ReloadProbe /></>);
    expect(await screen.findByText("42 min left")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "reload list" }));
    expect(await screen.findByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.queryByText(/min left/)).toBeNull();
    expect(screen.getByText(/^until \d\d:\d\d$/)).toBeTruthy();
  });

  it.each([
    [[9, 0], "Yes, until 24:00"],
    [[23, 0], "Yes, until 24:00"],
    [[23, 30], "Yes, until 00:30"], // never less than an hour, as the server counts
  ])("the longer yes names its end at %j", ([hour, minute], says) => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2027, 0, 2, hour, minute));
    install(() => json(200, [raw()]));
    mount(<DeviceAskCard chatId="c" item={askItem()} />);
    expect(screen.getByRole("button", { name: says })).toBeTruthy();
  });

  it.each([["unreachable", ["Check connection", "Stop it again"]], ["ok", ["Stop it again"]]])(
    "an end that is not confirmed, PC %s: first what can work", async (reach, order) => {
      install(() => json(200, [raw({ reach: reach === "ok" ? "ok" : "off", openVisits: [openVisit("c", "Backup", { state: "ended", ending: "unsure" })] })]));
      mount(<NowPage />);
      await screen.findByText("Something may still be running");
      const names = screen.getAllByRole("button").map((b) => b.textContent);
      expect(names.slice(0, order.length)).toEqual(order);
    });

  it("a yes that would mean another day than it says is not sent, only said anew", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2027, 0, 2, 23, 59, 40));
    install((c) => c.method === "GET" ? json(200, [raw()]) : json(200, { visit: "v" }));
    mount(<DeviceAskCard chatId="c" item={askItem()} />);
    vi.setSystemTime(new Date(2027, 0, 3, 0, 0, 5));
    fireEvent.click(screen.getByRole("button", { name: "Yes, until 00:59" }));
    const puts = () => calls.filter((c) => c.method === "PUT").length;
    expect(puts()).toBe(0);
    vi.setSystemTime(new Date(2027, 0, 3, 0, 0, 50));
    fireEvent.click(screen.getByRole("button", { name: "Yes, until 24:00" }));
    await waitFor(() => expect(puts()).toBe(1));
  });

  it("switched off on the server: the strip opens no empty sheet", async () => {
    install(() => json(409, { detail: { reason: "devices_off" } }));
    mount(<DeviceLines chatId="c" devices={[docWindow()]} />);
    fireEvent.click(screen.getByRole("button", { name: /pc/ }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await new Promise((r) => setTimeout(r, 30));
    fireEvent.click(screen.getByRole("button", { name: /pc/ }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a name that is taken is said at the name, not below the address", async () => {
    install((c) => c.method === "GET" ? json(200, []) : json(409, { detail: { reason: "name_taken" } }));
    mount(<DevicesSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Add a PC" }));
    const dialog = await screen.findByRole("dialog");
    const [name, address] = within(dialog).getAllByRole("textbox");
    fireEvent.change(name, { target: { value: "Study" } });
    fireEvent.change(address, { target: { value: "192.0.2.9" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Continue" }));
    const alert = await within(dialog).findByRole("alert");
    expect(name.compareDocumentPosition(alert) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(alert.compareDocumentPosition(address) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(name.getAttribute("aria-invalid")).toBe("true");
  });

  it("a tap on Try again does not break off a read that is on its way", async () => {
    const retry = vi.fn();
    mount(<ListProblem error={{ kind: "failed" }} onRetry={retry} />);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(retry.mock.calls).toEqual([[]]);
  });

  it("D: after an answer an older list read does not count", async () => {
    let gets = 0;
    const { promise: older, resolve: releaseOld } = Promise.withResolvers<Response>();
    const stale = () => json(200, [raw()]);
    const fresh = () => json(200, [raw({ openVisits: [openVisit("c", "Study")] })]);
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) {
        gets++;
        if (gets === 1) return stale();
        if (gets === 2) return older;
        return fresh();
      }
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) return json(200, { ok: true });
      return undefined;
    });
    mount(<><DeviceAskCard chatId="c" item={askItem()} /><ReloadProbe /><StateProbe /></>);
    await screen.findByRole("heading", { name: "May I use your PC “Study”?" });
    fireEvent.click(screen.getByRole("button", { name: "reload list" }));
    await waitFor(() => expect(gets).toBe(2));
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    await waitFor(() => expect(gets).toBe(3));
    await act(async () => { releaseOld(stale()); });
    await waitFor(() => expect(screen.getByTestId("grants").textContent).toBe("1"));
    expect(screen.getByTestId("grants").textContent).toBe("1");
  });

  it("E: a locked yes says the device is locked, not try again", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw({ locked: true })]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) return json(409, { detail: { reason: "locked" } });
      return undefined;
    });
    mount(<DeviceAskCard chatId="c" item={askItem()} />);
    await screen.findByRole("heading", { name: "May I use your PC “Study”?" });
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("All chats locked out");
    expect(alert.textContent).not.toMatch(/try again/i);
  });

  it("E: a not ready yes says the state of the device, not try again", async () => {
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw({ setup: "waiting", reach: null, hostKey: null })]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) return json(409, { detail: { reason: "not_ready" } });
      return undefined;
    });
    mount(<DeviceAskCard chatId="c" item={askItem()} />);
    await screen.findByRole("heading", { name: "May I use your PC “Study”?" });
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("One step left on the PC");
    expect(alert.textContent).not.toMatch(/try again/i);
  });

  it("E: locked and not_ready yes answers in the chat options say the device state", async () => {
    let locked = false;
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw({ locked })]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) {
        locked = true;
        return json(409, { detail: { reason: "locked" } });
      }
      return undefined;
    });
    mount(<ChatDevices chatId="c" />);
    await screen.findByText("Study");
    fireEvent.click(screen.getByRole("button", { name: "Allow Study" }));
    fireEvent.click(screen.getByRole("button", { name: /^Until / }));
    await screen.findByText("All chats locked out"); // once, in the row
    expect(screen.queryByRole("alert")).toBeNull();
    cleanup();
    let setup = "ready";
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, [raw({ setup, reach: setup === "ready" ? "ok" : null, hostKey: setup === "ready" ? "ssh-ed25519 KEY" : null })]);
      if (c.method === "PUT" && c.url.includes("/api/v1/chat-record/")) {
        setup = "waiting";
        return json(409, { detail: { reason: "not_ready" } });
      }
      return undefined;
    });
    mount(<ChatDevices chatId="c" />);
    await screen.findByText("Study");
    fireEvent.click(screen.getByRole("button", { name: "Allow Study" }));
    fireEvent.click(screen.getByRole("button", { name: /^Until / }));
    expect((await screen.findByRole("alert")).textContent).toBe("One step left on the PC");
  });

  it("G: ending a chat whose stop is only unconfirmed and refused does not say the access is open", async () => {
    const current = [raw({ openVisits: [openVisit("c1", "One", { ending: "unsure" }), openVisit("c2", "Two")] })];
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, current);
      if (c.method === "DELETE" && c.url.includes("/api/v1/chat-record/")) return json(409, { detail: { reason: "busy" } });
      return undefined;
    });
    mount(<NowPage />);
    await screen.findByRole("button", { name: "End access: One" });
    fireEvent.click(screen.getByRole("button", { name: "End access: One" }));
    expect((await screen.findByRole("alert")).textContent).toBe("That didn't work. Please try again.");
  });

  it("G: after the second unconfirmed stop, several chats offer I restarted the PC", async () => {
    const current = [raw({ openVisits: [openVisit("c1", "One", { ending: "unsure" }), openVisit("c2", "Two")] })];
    install((c) => {
      if (c.method === "GET" && c.url.endsWith("/api/v1/devices")) return json(200, current);
      if (c.method === "DELETE" && c.url.includes("/api/v1/chat-record/")) return json(200, { ok: true });
      if (c.method === "POST" && c.url.endsWith("/settle")) return json(200, current[0]);
      return undefined;
    });
    mount(<NowPage />);
    await screen.findByRole("button", { name: "End access: One" });
    fireEvent.click(screen.getByRole("button", { name: "End access: One" }));
    const settle = await screen.findByRole("button", { name: "I restarted the PC" });
    fireEvent.click(settle);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/settle"))).toBe(true));
  });
});
