/** Sign-in still works with the scene behind it: fields, order, refusal, busy state. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { api, clearToken } from "@/lib/api";

const replace = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));
const realLocation = window.location;
Object.defineProperty(window, "location", {
  configurable: true,
  value: {
    get pathname() { return realLocation.pathname; },
    get search() { return realLocation.search; },
    get origin() { return realLocation.origin; },
    get href() { return realLocation.href; },
    replace,
  },
});

import LoginPage from "../page";

const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

afterEach(() => vi.unstubAllGlobals());

describe("sign in", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    replace.mockClear();
    vi.spyOn(api.auth, "setupRequired").mockResolvedValue({ setup_required: false } as never);
  });

  it("the button waits for both fields", async () => {
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    expect(button).toBeDisabled();
    type(/email/i, "you@example.com");
    expect(button).toBeDisabled();
    type(/^password$/i, "secret");
    expect(button).toBeEnabled();
  });

  // The agents' browser tool signs in by these attributes
  // (docker/mc-playwright LoginSpec): do not rename them on one side only.
  it("keeps the field ids and types the agents' browser login relies on", async () => {
    const { container } = render(<LoginPage />);
    await screen.findByRole("button", { name: /^sign in$/i });
    const inputs = [...container.querySelectorAll("form input")].map((i) => [i.id, i.getAttribute("type")]);
    expect(inputs).toEqual([["email", "email"], ["password", "password"]]);
    expect(container.querySelectorAll('button[type="submit"]')).toHaveLength(1);
  });

  it("a refused sign-in says so and keeps what was typed", async () => {
    vi.spyOn(api.auth, "login").mockRejectedValue(new Error('API 401: {"detail":"server text"}'));
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "you@example.com");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Wrong email or password\.$/); // never the raw answer
    expect(screen.getByLabelText(/email/i)).toHaveValue("you@example.com");
    expect(screen.getByLabelText(/^password$/i)).toHaveValue("secret");
    await waitFor(() => expect(screen.getByRole("button", { name: /^sign in$/i })).toBeEnabled());
  });

  it("signing in over an old session clears its storage, keeps device prefs and reloads", async () => {
    localStorage.setItem("mc_auth_token", "old-admin-token");
    localStorage.setItem("mc_user", JSON.stringify({ id: "admin", email: "a@example.test", name: "Admin", role: "admin" }));
    localStorage.setItem("mc-recent-chats", "[]");
    localStorage.setItem("mc.newChat.project", "p-old");
    localStorage.setItem("chat.draft.u-admin.c1.tab", JSON.stringify({ text: "unsent", files: [], at: 1 }));
    localStorage.setItem("mc_theme", "light");
    localStorage.setItem("mc_locale", "de");
    document.cookie = "mc_last_page=1%7C%2Fchat%3Fid%3Dc1; path=/";
    const real = localStorage;
    const ops: string[] = [];
    vi.stubGlobal("localStorage", {
      get length() { return real.length; },
      key: (i: number) => real.key(i),
      getItem: (key: string) => real.getItem(key),
      clear: () => real.clear(),
      removeItem: (key: string) => { ops.push(`remove:${key}`); real.removeItem(key); },
      setItem: (key: string, value: string) => { ops.push(`set:${key}`); real.setItem(key, value); },
    });
    vi.spyOn(api.auth, "login").mockResolvedValue({ access_token: "member-token", user: { id: "member", email: "m@example.test", name: "Member", role: "viewer" } } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "m@example.test");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(localStorage.getItem("mc_auth_token")).toBe("member-token");
    expect(JSON.parse(localStorage.getItem("mc_user")!).id).toBe("member");
    expect(localStorage.getItem("mc-recent-chats")).toBeNull();
    expect(localStorage.getItem("mc.newChat.project")).toBeNull();
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).not.toBeNull();
    expect(localStorage.getItem("mc_theme")).toBe("light");
    expect(localStorage.getItem("mc_locale")).toBe("de");
    expect(document.cookie).not.toContain("mc_last_page=");
    expect(ops.indexOf("remove:mc_auth_token")).toBeGreaterThanOrEqual(0);
    expect(ops.indexOf("remove:mc_auth_token")).toBeLessThan(ops.indexOf("set:mc_auth_token"));
    expect(ops.indexOf("remove:mc_user")).toBeGreaterThanOrEqual(0);
    expect(ops.indexOf("remove:mc_user")).toBeLessThan(ops.indexOf("set:mc_user"));
  });

  it.each(["mc_auth_token", "mc_user"])("a failed sign-in storage write for %s clears both and shows the ordinary error", async (failingKey) => {
    localStorage.setItem("mc_auth_token", "old-token");
    localStorage.setItem("mc_user", JSON.stringify({ id: "admin", email: "a@example.test", name: "Admin", role: "admin" }));
    localStorage.setItem("chat.draft.u-admin.c1.tab", "keep");
    const real = localStorage;
    vi.stubGlobal("localStorage", {
      get length() { return real.length; },
      key: (i: number) => real.key(i),
      getItem: (key: string) => real.getItem(key),
      clear: () => real.clear(),
      removeItem: (key: string) => real.removeItem(key),
      setItem: (key: string, value: string) => {
        if (key === failingKey) throw new Error("quota");
        real.setItem(key, value);
      },
    });
    vi.spyOn(api.auth, "login").mockResolvedValue({ access_token: "member-token", user: { id: "member", email: "m@example.test", name: "Member", role: "viewer" } } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "m@example.test");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Connection failed\.$/);
    expect(replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("mc_auth_token")).toBeNull();
    expect(localStorage.getItem("mc_user")).toBeNull();
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).toBe("keep");
  });

  it("a draft survives an expired session and the same person's next sign-in", async () => {
    const owner = { id: "u-admin", email: "admin@example.test", name: "Admin", role: "admin" };
    window.history.replaceState(null, "", "/");
    localStorage.setItem("mc_auth_token", "old-token");
    localStorage.setItem("mc_user", JSON.stringify(owner));
    localStorage.setItem("chat.draft.u-admin.c1.tab", JSON.stringify({ text: "unsent", files: [], at: 1 }));
    clearToken();
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).not.toBeNull();

    replace.mockClear();
    vi.spyOn(api.auth, "login").mockResolvedValue({ access_token: "new-token", user: owner } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "admin@example.test");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/"));
    expect(localStorage.getItem("mc_auth_token")).toBe("new-token");
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).not.toBeNull();
  });

  it("without a token of its own, the sign-in page clears the old session cookie", async () => {
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok" }),
      text: async () => JSON.stringify({ status: "ok" }),
    } as unknown as Response);
    global.fetch = fetchSpy;
    render(<LoginPage />);
    await screen.findByRole("button", { name: /^sign in$/i });
    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([url]) => String(url).endsWith("/api/v1/auth/logout"))).toBe(true);
    });
    const call = fetchSpy.mock.calls.find(([url]) => String(url).endsWith("/api/v1/auth/logout"))!;
    expect(call[1].method).toBe("POST");
    expect(JSON.parse(String(call[1].body))).toEqual({ device_only: true });
    expect(new Headers(call[1].headers).get("Authorization")).toBeNull();
  });

  it("signing in waits for the page's clear-cookie call, and makes no second call", async () => {
    const clear = Promise.withResolvers<void>();
    const clearSpy = vi.spyOn(api.auth, "clearSessionCookie").mockReturnValue(clear.promise);
    const loginSpy = vi.spyOn(api.auth, "login").mockResolvedValue({
      access_token: "fresh", user: { id: "u", email: "u@example.test", name: "U", role: "admin" },
    } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    expect(clearSpy).toHaveBeenCalledTimes(1);
    type(/email/i, "you@example.com");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    await Promise.resolve();
    expect(loginSpy).not.toHaveBeenCalled();
    clear.resolve();
    await waitFor(() => expect(loginSpy).toHaveBeenCalledTimes(1));
    expect(clearSpy).toHaveBeenCalledTimes(1);
  });

  it("signing in waits at most two seconds for the clear-cookie call", async () => {
    vi.useFakeTimers();
    try {
      global.fetch = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_, refuse) => {
        // Never answers, but ends when it is aborted, as a browser's fetch does.
        init?.signal?.addEventListener("abort", () => refuse(new DOMException("aborted", "AbortError")));
      }));
      const loginSpy = vi.spyOn(api.auth, "login").mockResolvedValue({
        access_token: "fresh", user: { id: "u", email: "u@example.test", name: "U", role: "admin" },
      } as never);
      vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
      render(<LoginPage />);
      await act(async () => { await Promise.resolve(); });
      const button = screen.getByRole("button", { name: /^sign in$/i });
      type(/email/i, "you@example.com");
      type(/^password$/i, "secret");
      fireEvent.click(button);
      expect(loginSpy).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1999);
      expect(loginSpy).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1);
      expect(loginSpy).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("with a token of its own, the sign-in page does not clear the cookie", async () => {
    localStorage.setItem("mc_auth_token", "mine");
    const fetchSpy = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ status: "ok" }),
      text: async () => JSON.stringify({ status: "ok" }),
    } as unknown as Response);
    global.fetch = fetchSpy;
    render(<LoginPage />);
    await screen.findByRole("button", { name: /^sign in$/i });
    await Promise.resolve();
    expect(fetchSpy.mock.calls.some(([url]) => String(url).endsWith("/api/v1/auth/logout"))).toBe(false);
  });

  it("first run asks for name and the password twice", async () => {
    vi.spyOn(api.auth, "setupRequired").mockResolvedValue({ setup_required: true } as never);
    render(<LoginPage />);
    expect(await screen.findByLabelText(/^name$/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/repeat password/i)).toBeInTheDocument();
  });

  it.each([
    ["a page of this app", "/conversation?chat=a%26b", "/conversation?chat=a%26b"],
    ["another host", "//evil.example/x", "/"],
    ["another host, disguised", "/\\evil.example", "/"],
    ["a script", "javascript:alert(1)", "/"],
    ["the login page itself", "/login?next=/x", "/"],
  ])("leads back to where it was asked from: %s", async (_, next, goes) => {
    window.history.replaceState(null, "", `/login?next=${encodeURIComponent(next)}`);
    vi.spyOn(api.auth, "login").mockResolvedValue({ access_token: "t", user: { id: "1", email: "e", name: "n", role: "admin" } } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "you@example.com");
    type(/^password$/i, "secret");
    replace.mockClear();
    fireEvent.click(button);
    await waitFor(() => expect(replace).toHaveBeenCalledWith(goes));
    window.history.replaceState(null, "", "/");
  });
});
