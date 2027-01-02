import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DevicesProvider } from "../DevicesProvider";
import { DevicesSection } from "../DevicesSection";

const nav = vi.hoisted(() => ({ search: "section=devices&device=h1", push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  usePathname: () => "/settings",
  useSearchParams: () => new URLSearchParams(nav.search),
}));

type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
const raw = {
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 KEY", checkedAt: null,
  removingSince: null, openVisits: [],
};

let listCalls = 0;
function install() {
  calls = [];
  listCalls = 0;
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url, method, body });
    if (method === "GET" && url.endsWith("/api/v1/devices")) {
      listCalls++;
      return json(200, listCalls === 1 ? [raw] : []);
    }
    if (method === "DELETE" && url.endsWith("/api/v1/devices/h1")) return new Response(null, { status: 204 });
    throw new Error(`unhandled ${method} ${url}`);
  });
}

const mount = () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <DevicesProvider><DevicesSection /></DevicesProvider>
    </QueryClientProvider>,
  );
};

afterEach(() => {
  vi.restoreAllMocks();
  nav.replace.mockReset();
  nav.push.mockReset();
});

describe("a device that goes while its page is open", () => {
  it("leaves its page and shows the list", async () => {
    install();
    mount();
    await screen.findByRole("heading", { level: 2, name: "Study" });
    expect(screen.getByRole("button", { name: "Remove PC" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove PC" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    });
    await waitFor(() => expect(nav.replace).toHaveBeenCalled());
    expect(nav.replace.mock.calls[0][0]).toBe("/settings?section=devices");
    expect(calls.some((c) => c.method === "GET" && c.url.endsWith("/api/v1/devices"))).toBe(true);
  });
});
