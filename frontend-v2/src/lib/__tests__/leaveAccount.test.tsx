import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ts from "typescript";
import { readFileSync, readdirSync } from "node:fs";
import { join, relative } from "node:path";
import {
  AUTH_TOKEN_KEY,
  SessionExpiredError,
  USER_INFO_KEY,
  api,
  clearToken,
  request,
  requestText,
  requestWithEtag,
  signOut,
} from "@/lib/api";
import {
  DEVICE_STORAGE_KEYS,
  DEVICE_STORAGE_PREFIXES,
  PERSON_STORAGE_KEYS,
  PERSON_STORAGE_PREFIXES,
  SESSION_DEVICE_KEYS,
  SESSION_PERSON_KEYS,
  leaveAccount,
  resetLeaving,
  startSessionWatch,
} from "@/lib/leaveAccount";
import { call, callBlob } from "@/lib/chatCore/transport";
import { createOutbox } from "@/lib/chatCore/outbox";
import { saveCached } from "@/app/runtimes/queryCache";
import { rememberChat, RECENT_CHATS_KEY } from "@/lib/recentChats";
import { saveRememberedPair } from "@/lib/heads";
import { useAppStore } from "@/lib/store";

function freshStorage() {
  const store = new Map<string, string>();
  return {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, String(v)),
    removeItem: (k: string) => void store.delete(k),
    clear: () => store.clear(),
    key: (i: number) => [...store.keys()][i] ?? null,
    get length() {
      return store.size;
    },
  };
}

const admin = { id: "u-admin", email: "admin@example.test", name: "Admin", role: "admin" };
const replace = vi.fn();
const reload = vi.fn();
let fakeLocation: { pathname: string; search: string; href: string; replace: (url: string) => void; reload: () => void };
let stopWatch: (() => void) | null = null;
const realFetch = global.fetch;

beforeEach(() => {
  resetLeaving();
  vi.stubGlobal("localStorage", freshStorage());
  vi.stubGlobal("sessionStorage", freshStorage());
  replace.mockClear();
  reload.mockClear();
  fakeLocation = { pathname: "/", search: "", href: "http://localhost/", replace, reload };
  Object.defineProperty(window, "location", { value: fakeLocation, configurable: true });
  global.fetch = vi.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => ({ status: "ok" }), text: async () => "{}",
  } as unknown as Response);
  localStorage.setItem(AUTH_TOKEN_KEY, "admin-token");
  localStorage.setItem(USER_INFO_KEY, JSON.stringify(admin));
});

afterEach(() => {
  stopWatch?.();
  stopWatch = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  global.fetch = realFetch;
});

describe("leaveAccount", () => {
  it("sign-out clears every person key, keeps device prefs, and reloads /login", async () => {
    localStorage.setItem("mc_theme", "light");
    localStorage.setItem("mc_locale", "de");
    localStorage.setItem("mc.sidebar.width", "240");
    localStorage.setItem("mc-app-state", JSON.stringify({ state: { activeBoardId: "board-admin", sidebarCollapsed: true }, version: 0 }));
    localStorage.setItem("mc-recent-chats", JSON.stringify([{ kind: "agent", id: "a1" }]));
    localStorage.setItem("mc.newChat.project", JSON.stringify({ id: "p1" }));
    localStorage.setItem("mc.nav.layout.u-admin", "{}");
    localStorage.setItem("mc-runtimes-cache:runtimes", "{}");
    localStorage.setItem("chat.draft.u-admin.c1.tab", JSON.stringify({ text: "unsent", files: [], at: 1 }));
    localStorage.setItem("chat.outbox.u-admin.c1.m1", "{}");
    localStorage.setItem("chat.written..c1", "[]");
    sessionStorage.setItem("mc_locale_reload", "de");
    sessionStorage.setItem("mc-update-reloaded", "run-1");
    sessionStorage.setItem("mc.bench.w1.truncationAck", "[]");

    await signOut();

    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem("mc_theme")).toBe("light");
    expect(localStorage.getItem("mc_locale")).toBe("de");
    expect(localStorage.getItem("mc.sidebar.width")).toBe("240");
    expect(sessionStorage.getItem("mc_locale_reload")).toBe("de");
    expect(sessionStorage.getItem("mc-update-reloaded")).toBe("run-1");
    const appState = JSON.parse(localStorage.getItem("mc-app-state")!);
    expect(appState.state.activeBoardId).toBeNull();
    expect(appState.state.sidebarCollapsed).toBe(true);
    for (const key of [
      "mc-recent-chats",
      "mc.newChat.project",
      "mc.nav.layout.u-admin",
      "mc-runtimes-cache:runtimes",
      "chat.draft.u-admin.c1.tab",
      "chat.outbox.u-admin.c1.m1",
      "chat.written..c1",
      AUTH_TOKEN_KEY,
      USER_INFO_KEY,
      "mc.bench.w1.truncationAck",
    ]) {
      expect(localStorage.getItem(key) ?? sessionStorage.getItem(key)).toBeNull();
    }
    expect(localStorage.getItem("chat.forgotten")).not.toBeNull();
  });

  it("an expired session keeps drafts for the same person, clears the rest and reloads", () => {
    localStorage.setItem("mc-recent-chats", "[]");
    localStorage.setItem("mc_theme", "light");
    localStorage.setItem("chat.draft.u-admin.c1.tab", JSON.stringify({ text: "keep", files: [], at: 1 }));
    localStorage.setItem("chat.draft..legacy", "keep too");

    clearToken();

    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).not.toBeNull();
    expect(localStorage.getItem("chat.draft..legacy")).not.toBeNull();
    expect(localStorage.getItem("mc_theme")).toBe("light");
    expect(localStorage.getItem("mc-recent-chats")).toBeNull();
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
    expect(localStorage.getItem(USER_INFO_KEY)).toBeNull();
  });

  it("a 401 ends the session and reloads, but /auth/ 401s stay ordinary errors", async () => {
    localStorage.setItem("mc.newChat.project", "p1");
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      text: async () => "wrong password",
    } as unknown as Response);

    await expect(request("/api/v1/secrets")).rejects.toBeInstanceOf(SessionExpiredError);
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
    expect(localStorage.getItem("mc.newChat.project")).toBeNull();

    replace.mockClear();
    localStorage.setItem(AUTH_TOKEN_KEY, "still-token");
    localStorage.setItem(USER_INFO_KEY, JSON.stringify(admin));
    localStorage.setItem("mc.newChat.project", "p2");
    await expect(request("/api/v1/auth/step-up")).rejects.toThrow(/API 401/);
    expect(replace).not.toHaveBeenCalled();
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("still-token");
    expect(localStorage.getItem("mc.newChat.project")).toBe("p2");
  });

  it("chat transport 401 ends the session for chat paths and not /auth/ paths", async () => {
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      text: async () => JSON.stringify({ detail: { reason: "signed_out" } }),
      headers: new Headers(),
    } as unknown as Response);
    await expect(call("/api/v1/chat-record/chats/c1/entries")).rejects.toThrow(/refused/);
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();

    replace.mockClear();
    localStorage.setItem(AUTH_TOKEN_KEY, "auth-token");
    localStorage.setItem(USER_INFO_KEY, JSON.stringify(admin));
    localStorage.setItem("mc.newChat.project", "kept");
    await expect(call("/api/v1/auth/step-up")).rejects.toThrow(/refused/);
    expect(replace).not.toHaveBeenCalled();
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("auth-token");
    expect(localStorage.getItem("mc.newChat.project")).toBe("kept");
  });

  it("a fresh token for the same person from a password change clears nothing and reloads nothing", async () => {
    localStorage.setItem("mc.newChat.project", "kept");
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ ...admin, access_token: "fresh-token" }),
    } as unknown as Response);
    await api.auth.updateProfile({ new_password: "new password" });
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("fresh-token");
    expect(localStorage.getItem("mc.newChat.project")).toBe("kept");
    expect(replace).not.toHaveBeenCalled();
  });

  it("a same-person token change from another tab does nothing", () => {
    stopWatch = startSessionWatch();
    localStorage.setItem("mc.newChat.project", "kept");
    localStorage.setItem(AUTH_TOKEN_KEY, "new-token-same-person");
    window.dispatchEvent(new StorageEvent("storage", { key: AUTH_TOKEN_KEY, newValue: "new-token-same-person" }));
    expect(replace).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    expect(localStorage.getItem("mc.newChat.project")).toBe("kept");
  });

  it("an owner or role change from another tab reloads without touching localStorage", () => {
    fakeLocation.pathname = "/settings";
    fakeLocation.href = "http://localhost/settings#role";
    stopWatch = startSessionWatch();
    localStorage.setItem("mc.newChat.project", "old");
    sessionStorage.setItem("mc.bench.w1.truncationAck", "[]");
    sessionStorage.setItem("mc-update-reloaded", "run-1");
    const nextUser = JSON.stringify({ ...admin, role: "viewer" });
    localStorage.setItem(USER_INFO_KEY, nextUser);
    const setItem = vi.spyOn(localStorage, "setItem");
    const removeItem = vi.spyOn(localStorage, "removeItem");
    window.dispatchEvent(new StorageEvent("storage", { key: USER_INFO_KEY, newValue: nextUser }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(replace).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
    expect(localStorage.getItem("mc.newChat.project")).toBe("old");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("admin-token");
    expect(localStorage.getItem(USER_INFO_KEY)).toBe(nextUser);
    expect(sessionStorage.getItem("mc.bench.w1.truncationAck")).toBeNull();
    expect(sessionStorage.getItem("mc-update-reloaded")).toBe("run-1");
  });

  it("a cross-tab sign-out reloads without touching localStorage", () => {
    stopWatch = startSessionWatch();
    localStorage.setItem("mc.newChat.project", "old");
    localStorage.removeItem(AUTH_TOKEN_KEY);
    const setItem = vi.spyOn(localStorage, "setItem");
    const removeItem = vi.spyOn(localStorage, "removeItem");
    window.dispatchEvent(new StorageEvent("storage", { key: AUTH_TOKEN_KEY, newValue: null }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(replace).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
    expect(localStorage.getItem(USER_INFO_KEY)).not.toBeNull();
    expect(localStorage.getItem("mc.newChat.project")).toBe("old");
  });

  it("waits when the new token is present before the user, without touching localStorage", () => {
    stopWatch = startSessionWatch();
    localStorage.setItem("chat.draft.u-admin.c1.tab", "keep");
    localStorage.setItem("mc.newChat.project", "old");
    localStorage.removeItem(USER_INFO_KEY);
    localStorage.setItem(AUTH_TOKEN_KEY, "member-token");
    const setItem = vi.spyOn(localStorage, "setItem");
    const removeItem = vi.spyOn(localStorage, "removeItem");
    window.dispatchEvent(new StorageEvent("storage", { key: AUTH_TOKEN_KEY, newValue: "member-token" }));
    expect(reload).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).toBe("keep");

    const memberUser = JSON.stringify({ id: "u-member", email: "m@example.test", name: "Member", role: "viewer" });
    localStorage.setItem(USER_INFO_KEY, memberUser);
    setItem.mockClear();
    removeItem.mockClear();
    window.dispatchEvent(new StorageEvent("storage", { key: USER_INFO_KEY, newValue: memberUser }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(replace).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("member-token");
    expect(localStorage.getItem(USER_INFO_KEY)).toBe(memberUser);
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).toBe("keep");
  });

  it("a profile answer with another role reloads in place even with a hash, keeping drafts", async () => {
    fakeLocation.pathname = "/settings";
    fakeLocation.href = "http://localhost/settings#role";
    localStorage.setItem("mc.newChat.project", "old");
    localStorage.setItem("chat.draft.u-admin.c1.tab", "keep");
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ ...admin, role: "viewer" }),
    } as unknown as Response);
    await api.auth.me();
    expect(reload).toHaveBeenCalledTimes(1);
    expect(replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("mc.newChat.project")).toBeNull();
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).toBe("keep");
    expect(JSON.parse(localStorage.getItem(USER_INFO_KEY)!).role).toBe("viewer");
  });

  it("a profile answer for another owner reloads in place and keeps drafts", async () => {
    fakeLocation.pathname = "/settings";
    fakeLocation.href = "http://localhost/settings#profile";
    localStorage.setItem("mc.newChat.project", "old");
    localStorage.setItem("chat.draft.u-admin.c1.tab", "keep");
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ id: "u-member", email: "m@example.test", name: "Member", role: "viewer" }),
    } as unknown as Response);
    await api.auth.me();
    expect(reload).toHaveBeenCalledTimes(1);
    expect(replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("mc.newChat.project")).toBeNull();
    expect(localStorage.getItem("chat.draft.u-admin.c1.tab")).toBe("keep");
    expect(JSON.parse(localStorage.getItem(USER_INFO_KEY)!).id).toBe("u-member");
  });

  it("a late 401 for an older token is an ordinary error and keeps the newer session", async () => {
    const fresh = { id: "u-member", email: "m@example.test", name: "Member", role: "viewer" };
    const run = async (label: string, invoke: () => Promise<unknown>) => {
      localStorage.setItem(AUTH_TOKEN_KEY, "token-a");
      localStorage.setItem(USER_INFO_KEY, JSON.stringify(admin));
      localStorage.setItem("mc.newChat.project", "kept");
      const pendingFetch = Promise.withResolvers<Response>();
      global.fetch = vi.fn(() => pendingFetch.promise);
      const pending = invoke();
      localStorage.setItem(AUTH_TOKEN_KEY, "token-b");
      localStorage.setItem(USER_INFO_KEY, JSON.stringify(fresh));
      replace.mockClear();
      reload.mockClear();
      pendingFetch.resolve({ ok: false, status: 401, text: async () => "late", headers: new Headers() } as unknown as Response);
      const err = await pending.catch((e: unknown) => e);
      expect(err, label).not.toBeInstanceOf(SessionExpiredError);
      expect(localStorage.getItem(AUTH_TOKEN_KEY), label).toBe("token-b");
      expect(JSON.parse(localStorage.getItem(USER_INFO_KEY)!).id, label).toBe("u-member");
      expect(localStorage.getItem("mc.newChat.project"), label).toBe("kept");
      expect(replace, label).not.toHaveBeenCalled();
      expect(reload, label).not.toHaveBeenCalled();
    };
    await run("request", () => request("/api/v1/private"));
    await run("requestWithEtag", () => requestWithEtag("/api/v1/private"));
    await run("requestText", () => requestText("/api/v1/private"));
    await run("heads.history", () => api.heads.history("run-1"));
    await run("call", () => call("/api/v1/chat-record/chats/c1/entries"));
    await run("callBlob", () => callBlob("/api/v1/chat-record/audio"));
  });

  it("callBlob 401 with the current token ends the session", async () => {
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      text: async () => "signed out",
      headers: new Headers(),
    } as unknown as Response);
    await expect(callBlob("/api/v1/chat-record/audio")).rejects.toThrow(/refused/);
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
  });

  it("a late profile answer for an older token writes no user and does not reload", async () => {
    const fresh = { id: "u-admin", email: "admin@example.test", name: "Admin", role: "viewer" };
    const pendingFetch = Promise.withResolvers<Response>();
    global.fetch = vi.fn(() => pendingFetch.promise);
    const pending = api.auth.me();
    localStorage.setItem(AUTH_TOKEN_KEY, "token-b");
    localStorage.setItem(USER_INFO_KEY, JSON.stringify({ id: "u-member", email: "m@example.test", name: "Member", role: "viewer" }));
    pendingFetch.resolve({ ok: true, status: 200, json: async () => fresh } as unknown as Response);
    await pending;
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("token-b");
    expect(JSON.parse(localStorage.getItem(USER_INFO_KEY)!).id).toBe("u-member");
    expect(replace).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });

  it("late person-key writers stay stopped once leaving starts", () => {
    leaveAccount("/login", { keepUnsent: true });
    rememberChat({ kind: "agent", id: "a1" });
    saveCached("models", []);
    saveRememberedPair("pair");
    useAppStore.getState().setActiveBoardId("board-1");
    expect(localStorage.getItem(RECENT_CHATS_KEY)).toBeNull();
    expect(localStorage.getItem("mc-runtimes-cache:models")).toBeNull();
    expect(localStorage.getItem("mc.heads.lastPair")).toBeNull();
    expect(localStorage.getItem("mc-app-state")).toBeNull();
  });

  it("signing in still writes the new auth pair while leaving", () => {
    leaveAccount("/", { keepUnsent: true, next: { token: "token-b", user: { id: "u-member", email: "m@example.test", name: "Member", role: "viewer" } } });
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBe("token-b");
    expect(JSON.parse(localStorage.getItem(USER_INFO_KEY)!).id).toBe("u-member");
  });

  it("leaving the account deletes the last-page cookie", async () => {
    document.cookie = "mc_last_page=1%7C%2Fchat%3Fid%3Dc1; path=/";
    await signOut();
    expect(document.cookie).not.toContain("mc_last_page=");
  });

  it("sign-out asks the server to end this browser and signs out even when offline", async () => {
    global.fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
    await signOut();
    const call = (global.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(String(call[0])).toContain("/api/v1/auth/logout");
    expect(new Headers(call[1].headers).get("Authorization")).toBeNull();
    expect(JSON.parse(String(call[1].body))).toEqual({ device_only: true });
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
  });

  it("an old server answering 401 to the bearer-less device-only call signs out only this page", async () => {
    global.fetch = vi.fn().mockResolvedValue({
      ok: false, status: 401, text: async () => '{"detail":"Missing token"}',
    } as unknown as Response);
    await signOut();
    const call = (global.fetch as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(new Headers(call[1].headers).get("Authorization")).toBeNull();
    expect(JSON.parse(String(call[1].body))).toEqual({ device_only: true });
    expect(replace).toHaveBeenCalledWith("/login");
    expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
  });

  it("sign-out waits at most two seconds for the server before leaving", async () => {
    vi.useFakeTimers();
    try {
      global.fetch = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_, refuse) => {
        // Never answers, but ends when it is aborted, as a browser's fetch does.
        init?.signal?.addEventListener("abort", () => refuse(new DOMException("aborted", "AbortError")));
      }));
      let finished = false;
      const leaving = signOut().then(() => { finished = true; });
      await vi.advanceTimersByTimeAsync(1999);
      expect(replace).not.toHaveBeenCalled();
      expect(finished).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(replace).toHaveBeenCalledWith("/login");
      expect(localStorage.getItem(AUTH_TOKEN_KEY)).toBeNull();
      expect(finished).toBe(true);
      await leaving;
    } finally {
      vi.useRealTimers();
    }
  });

  const drafts = () => Array.from({ length: localStorage.length }, (_, k) => localStorage.key(k)!)
    .filter((k) => k.startsWith("chat.draft.")).map((k) => localStorage.getItem(k)).join();

  it("what is typed while an expired session leaves is kept, after a sign-out it is not", async () => {
    const expired = createOutbox("c1", localStorage, "u-admin");
    clearToken();
    expired.saveDraft({ text: "typed late", files: [] });
    expect(drafts()).toContain("typed late");

    const open = createOutbox("c1", localStorage, "u-admin");
    await signOut();
    open.saveDraft({ text: "after sign-out", files: [] });
    expect(drafts()).toBe("");
  });

  it("an expired session does not hand its page to whoever signs in next", () => {
    fakeLocation.pathname = "/chat";
    fakeLocation.search = "?id=c1";
    clearToken();
    expect(replace).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenCalledWith("/login");
  });

  it("several 401s at once leave once and all say that the session ran out", async () => {
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 401, text: async () => "{}" } as unknown as Response);
    const all = await Promise.allSettled([1, 2, 3].map(() => request("/api/v1/private")));
    expect(all.map((r) => r.status === "rejected" && r.reason instanceof SessionExpiredError)).toEqual([true, true, true]);
    expect(replace).toHaveBeenCalledTimes(1);
  });

  it("a 401 without a token during a sign-out does not navigate a second time", async () => {
    await signOut();
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 401, text: async () => "{}" } as unknown as Response);
    await expect(request("/api/v1/private")).rejects.toBeInstanceOf(SessionExpiredError);
    expect(replace).toHaveBeenCalledTimes(1);
  });

  it("Back onto a page that was left loads it anew, any other page stays", async () => {
    stopWatch = startSessionWatch();
    const back = () => window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
    back();
    expect(reload).not.toHaveBeenCalled();
    await signOut();
    back();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("does not loop on /login and survives blocked storage", async () => {
    fakeLocation.pathname = "/login";
    vi.stubGlobal("localStorage", {
      get length() { throw new Error("blocked"); },
      key: () => { throw new Error("blocked"); },
      getItem: () => { throw new Error("blocked"); },
      setItem: () => { throw new Error("blocked"); },
      removeItem: () => { throw new Error("blocked"); },
      clear: () => { throw new Error("blocked"); },
    });
    await expect(leaveAccount("/login")).resolves.toBeUndefined();
    expect(replace).not.toHaveBeenCalled();
    await expect(leaveAccount("/")).resolves.toBeUndefined();
    expect(replace).toHaveBeenCalledWith("/");
  });

  it("a backend 401 for ever reloads at most once per page on /login", async () => {
    fakeLocation.pathname = "/login";
    global.fetch = vi.fn().mockResolvedValue({ ok: false, status: 401, text: async () => "" } as unknown as Response);
    for (let i = 0; i < 3; i += 1) await request("/api/v1/private").catch(() => {});
    expect(replace).not.toHaveBeenCalled();
  });
});

interface FileInfo {
  path: string;
  rel: string;
  sf: ts.SourceFile;
  consts: Map<string, ts.Expression>;
  funcs: Map<string, ts.FunctionLikeDeclaration>;
  calls: Map<string, ts.CallExpression[]>;
}
interface GlobalExpr {
  expr: ts.Expression;
  info: FileInfo;
}
interface Scope {
  name: string;
  fn: ts.FunctionLikeDeclaration;
}
const ALLOWED_UNRESOLVED: Record<string, true> = {
  "lib/chatCore/outbox.ts": true, // storage iteration yields runtime keys
  "lib/leaveAccount.ts": true, // clearing walks every stored key
  "lib/store.ts": true, // zustand storage adapter receives the persist name
};

function unwrap(expr: ts.Expression): ts.Expression {
  let n = expr;
  for (;;) {
    if (ts.isParenthesizedExpression(n)) n = n.expression;
    else if (ts.isAsExpression(n)) n = n.expression;
    else if (ts.isSatisfiesExpression(n)) n = n.expression;
    else if (ts.isNonNullExpression(n)) n = n.expression;
    else if (ts.isTypeAssertionExpression(n)) n = n.expression;
    else return n;
  }
}

function propertyName(name: ts.PropertyName): string | null {
  if (ts.isIdentifier(name) || ts.isStringLiteral(name) || ts.isNoSubstitutionTemplateLiteral(name)) return name.text;
  return null;
}

function resolveObjectLiteral(expr: ts.Expression, info: FileInfo, globals: Map<string, GlobalExpr>, seen: Set<ts.Node>): ts.ObjectLiteralExpression | null {
  const node = unwrap(expr);
  if (seen.has(node)) return null;
  if (ts.isObjectLiteralExpression(node)) return node;
  if (ts.isIdentifier(node)) {
    const local = info.consts.get(node.text);
    if (local) return resolveObjectLiteral(local, info, globals, new Set([...seen, node]));
    const global = globals.get(node.text);
    if (global) return resolveObjectLiteral(global.expr, global.info, globals, new Set([...seen, node]));
  }
  return null;
}

function resolveFunctionReturns(fn: ts.FunctionLikeDeclaration, info: FileInfo, globals: Map<string, GlobalExpr>, seen: Set<ts.Node>, scope: Scope | null): Set<string> | null {
  if (!fn.body) return null;
  if (!ts.isBlock(fn.body)) return resolveExpression(fn.body, info, globals, new Set(seen), scope);
  const returns: ts.Expression[] = [];
  const walk = (node: ts.Node) => {
    if (node !== fn && (ts.isFunctionDeclaration(node) || ts.isFunctionExpression(node) || ts.isArrowFunction(node) || ts.isMethodDeclaration(node))) return;
    if (ts.isReturnStatement(node) && node.expression) returns.push(node.expression);
    ts.forEachChild(node, walk);
  };
  walk(fn.body);
  if (!returns.length) return null;
  const out = new Set<string>();
  for (const expr of returns) {
    const r = resolveExpression(expr, info, globals, new Set(seen), scope);
    if (!r) return null;
    for (const key of r) out.add(key);
  }
  return out;
}

function resolveWrapperParam(name: string, index: number, info: FileInfo, globals: Map<string, GlobalExpr>, seen: Set<ts.Node>): Set<string> | null {
  const calls = info.calls.get(name) ?? [];
  if (!calls.length) return null;
  const out = new Set<string>();
  for (const call of calls) {
    if (call.arguments.length <= index) return null;
    const r = resolveExpression(call.arguments[index], info, globals, new Set(seen), null);
    if (!r) return null;
    for (const key of r) out.add(key);
  }
  return out;
}

function resolveExpression(expr: ts.Expression, info: FileInfo, globals: Map<string, GlobalExpr>, seen: Set<ts.Node>, scope: Scope | null): Set<string> | null {
  const node = unwrap(expr);
  if (seen.has(node)) return null;
  const next = new Set(seen);
  next.add(node);
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) return new Set([node.text]);
  if (ts.isTemplateExpression(node)) {
    if (node.head.text) return new Set([node.head.text]);
    const first = node.templateSpans[0]?.expression;
    return first ? resolveExpression(first, info, globals, next, scope) : null;
  }
  if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken) {
    return resolveExpression(node.left, info, globals, next, scope);
  }
  if (ts.isConditionalExpression(node)) {
    const a = resolveExpression(node.whenTrue, info, globals, next, scope);
    const b = resolveExpression(node.whenFalse, info, globals, next, scope);
    if (!a || !b) return null;
    return new Set([...a, ...b]);
  }
  if (ts.isPropertyAccessExpression(node)) {
    const obj = resolveObjectLiteral(node.expression, info, globals, next);
    if (!obj) return null;
    const prop = obj.properties.find((p) => ts.isPropertyAssignment(p) && propertyName(p.name) === node.name.text);
    return prop && ts.isPropertyAssignment(prop) && prop.initializer ? resolveExpression(prop.initializer, info, globals, next, scope) : null;
  }
  if (ts.isElementAccessExpression(node)) {
    const arg = unwrap(node.argumentExpression);
    if (!ts.isStringLiteral(arg) && !ts.isNoSubstitutionTemplateLiteral(arg)) return null;
    const obj = resolveObjectLiteral(node.expression, info, globals, next);
    if (!obj) return null;
    const prop = obj.properties.find((p) => ts.isPropertyAssignment(p) && propertyName(p.name) === arg.text);
    return prop && ts.isPropertyAssignment(prop) && prop.initializer ? resolveExpression(prop.initializer, info, globals, next, scope) : null;
  }
  if (ts.isIdentifier(node)) {
    if (scope) {
      const idx = scope.fn.parameters.findIndex((p) => ts.isIdentifier(p.name) && p.name.text === node.text);
      if (idx >= 0) return resolveWrapperParam(scope.name, idx, info, globals, next);
    }
    const local = info.consts.get(node.text);
    if (local) return resolveExpression(local, info, globals, next, scope);
    const global = globals.get(node.text);
    if (global) return resolveExpression(global.expr, global.info, globals, next, null);
    return null;
  }
  if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)) {
    const fn = info.funcs.get(node.expression.text);
    return fn ? resolveFunctionReturns(fn, info, globals, next, null) : null;
  }
  return null;
}

function storageKeysInSource(): { keys: string[]; unresolved: string[] } {
  const root = join(__dirname, "../..");
  const files: string[] = [];
  const walk = (dir: string) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === "__tests__" || entry.name.includes(".test.")) continue;
      const path = join(dir, entry.name);
      if (entry.isDirectory()) walk(path);
      else if (/\.tsx?$/.test(entry.name)) files.push(path);
    }
  };
  walk(root);

  const infos: FileInfo[] = files.map((path) => {
    const text = readFileSync(path, "utf8");
    const sf = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true);
    const consts = new Map<string, ts.Expression>();
    const funcs = new Map<string, ts.FunctionLikeDeclaration>();
    const calls = new Map<string, ts.CallExpression[]>();
    const visit = (node: ts.Node) => {
      if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
        consts.set(node.name.text, node.initializer);
        if (ts.isArrowFunction(node.initializer) || ts.isFunctionExpression(node.initializer)) {
          funcs.set(node.name.text, node.initializer);
        }
      }
      if (ts.isFunctionDeclaration(node) && node.name) funcs.set(node.name.text, node);
      ts.forEachChild(node, visit);
    };
    visit(sf);
    return { path, rel: relative(root, path).replace(/\\/g, "/"), sf, consts, funcs, calls };
  });
  const globals = new Map<string, GlobalExpr>();
  for (const info of infos) {
    for (const [name, expr] of info.consts) if (/^[A-Z][A-Z0-9_]*$/.test(name)) globals.set(name, { expr, info });
  }
  for (const info of infos) {
    const visit = (node: ts.Node) => {
      if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && info.funcs.has(node.expression.text)) {
        const list = info.calls.get(node.expression.text) ?? [];
        list.push(node);
        info.calls.set(node.expression.text, list);
      }
      if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === "persist") {
        const config = node.arguments.find((arg) => ts.isObjectLiteralExpression(unwrap(arg)));
        if (config && ts.isObjectLiteralExpression(unwrap(config))) {
          const obj = unwrap(config) as ts.ObjectLiteralExpression;
          const nameProp = obj.properties.find((p) => ts.isPropertyAssignment(p) && propertyName(p.name) === "name");
          if (nameProp && ts.isPropertyAssignment(nameProp)) info.consts.set("__persist_name__", nameProp.initializer);
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(info.sf);
  }

  const found = new Set<string>();
  const unresolved: string[] = [];
  for (const info of infos) {
    if (info.consts.has("__persist_name__")) {
      const name = resolveExpression(info.consts.get("__persist_name__")!, info, globals, new Set(), null);
      if (name) for (const key of name) found.add(key);
      else unresolved.push(`${info.rel}: persist name`);
    }
    const visit = (node: ts.Node, scope: Scope | null) => {
      let nextScope = scope;
      if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer
        && (ts.isArrowFunction(node.initializer) || ts.isFunctionExpression(node.initializer))) {
        nextScope = { name: node.name.text, fn: node.initializer };
      } else if (ts.isFunctionDeclaration(node) && node.name) {
        nextScope = { name: node.name.text, fn: node };
      }
      if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)
        && ["getItem", "setItem", "removeItem"].includes(node.expression.name.text)
        && node.arguments.length) {
        const receiver = node.expression.expression.getText(info.sf);
        const storageLike = /(?:^|\.)(?:localStorage|sessionStorage)$/.test(receiver)
          || /^(?:storage|local|session|s)$/.test(receiver)
          || /^store\(/.test(receiver);
        if (storageLike) {
          const keys = resolveExpression(node.arguments[0], info, globals, new Set(), nextScope);
          if (keys && keys.size) {
            for (const key of keys) found.add(key);
          } else if (!(info.rel in ALLOWED_UNRESOLVED)) {
            const line = info.sf.getLineAndCharacterOfPosition(node.getStart()).line + 1;
            unresolved.push(`${info.rel}:${line}: ${node.arguments[0].getText(info.sf)}`);
          }
        }
      }
      ts.forEachChild(node, (child) => visit(child, nextScope));
    };
    visit(info.sf, null);
  }
  return { keys: [...found].sort(), unresolved };
}

function classified(key: string): boolean {
  const allKeys = { ...DEVICE_STORAGE_KEYS, ...PERSON_STORAGE_KEYS, ...SESSION_DEVICE_KEYS, ...SESSION_PERSON_KEYS };
  if (key in allKeys) return true;
  const prefixes = [...DEVICE_STORAGE_PREFIXES, ...PERSON_STORAGE_PREFIXES];
  return prefixes.some((p) => key === p || key.startsWith(p) || p.startsWith(key));
}

describe("storage key guard", () => {
  it("resolves every storage key expression and checks it against the lists", () => {
    const { keys, unresolved } = storageKeysInSource();
    expect(unresolved).toEqual([]);
    expect(keys).toEqual(expect.arrayContaining([
      "mc:files:view:",
      "lms-ctx-",
      "mc-runtimes-cache:",
      "mc.browserLive.showAllTabs.",
      "mc.newChat.",
      "mc.projectBranch.",
      "mc-section-",
      "mc.heads.lastPair",
      "chat.outbox.",
      "chat.draft.",
      "chat.told.",
      "mc_user",
      "mc_auth_token",
      "mc-app-state",
      "mc_locale",
      "mc_locale_reload",
      "mc_locale_none",
      "mc_locale_picked",
      "mc-update-reloaded",
      "mc-recent-chats",
      "mc-sessions-last-agent",
      "mc-sessions-last-group",
      "mc.bench.w1.truncationAck",
    ]));
    expect(keys.filter((key) => !classified(key))).toEqual([]);
  });
});
