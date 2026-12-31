/** The real sign-out button asks the server to end THIS browser's session
 *  (device_only) without a bearer (an older server then answers 401 instead
 *  of signing out everywhere), and clears the local session either way. */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}));
vi.mock("@/lib/store", () => ({
  useAppStore: () => ({ currentUser: { name: "Op" }, sidebarCollapsed: false, toggleSidebar: vi.fn() }),
}));

import SidebarFooter from "../SidebarFooter";

function jsonResponse(body: unknown) {
  return {
    ok: true,
    status: 200,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as unknown as Response;
}

describe("sign out sends the device-only request", () => {
  let calls: Array<{ url: string; init?: RequestInit }>;

  beforeEach(() => {
    const m = new Map<string, string>([["mc_auth_token", "old-token"]]);
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => m.get(k) ?? null,
      setItem: (k: string, v: string) => void m.set(k, v),
      removeItem: (k: string) => void m.delete(k),
      clear: () => m.clear(),
      key: (i: number) => [...m.keys()][i] ?? null,
      get length() { return m.size; },
    });
    vi.stubGlobal("sessionStorage", { ...localStorage });
    vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
    calls = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), init });
      return jsonResponse({ status: "ok", components: { database: { status: "ok" }, redis: { status: "ok" } } });
    }));
  });

  it("clicking Log out POSTs /auth/logout with device_only and no bearer", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarFooter collapsed={false} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /log out/i }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/api/v1/auth/logout"))).toBe(true));
    const call = calls.find((c) => c.url.endsWith("/api/v1/auth/logout"))!;
    expect(call.init?.method).toBe("POST");
    expect(new Headers(call.init?.headers).get("Authorization")).toBeNull();
    expect(JSON.parse(String(call.init?.body))).toEqual({ device_only: true });
    await waitFor(() => expect(localStorage.getItem("mc_auth_token")).toBeNull());
  });
});
