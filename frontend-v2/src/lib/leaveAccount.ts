"use client";

import { AUTH_TOKEN_KEY, getToken } from "./authToken";
import { forgetPage } from "./appStart";

export const USER_INFO_KEY = "mc_user";

let leaving = false;

/** True from the moment the current page is being left until the next load. */
export function isLeaving(): boolean {
  return leaving;
}

export function markLeaving(): void {
  leaving = true;
}

export function resetLeaving(): void {
  leaving = false;
}

/** Browser preferences that belong to the device, not an account. */
export const DEVICE_STORAGE_KEYS: Record<string, true> = {
  mc_theme: true,
  mc_locale: true,
  mc_locale_auto: true,
  "mc-app-state": true,
  "mc.chat.panel": true,
  "mc.chat.detail": true,
  "mc.chat.view": true,
  "mc.chat.sidebar": true,
  "mc.chat.sidebar-mode": true,
  "mc.chat.changestab": true,
  "mc.chat.panelWidth": true,
  "mc.chat.computerPanelWidth": true,
  "mc.sidebar.width": true,
  "mc-vault-filters-open": true,
  "mc.task.mode": true,
  "mc.intake.expanded": true,
  "mc-speech-prefs": true,
  "mc:tasks:view": true,
  "chat.forgotten": true,
};
export const DEVICE_STORAGE_PREFIXES = ["mc:files:view:", "mc-section-", "lms-ctx-"];
export const SESSION_DEVICE_KEYS: Record<string, true> = {
  mc_locale_reload: true,
  mc_locale_none: true,
  mc_locale_picked: true,
  "mc-update-reloaded": true,
  "chat.tab": true,
  "mc-app-in-tab": true,
};

/** Known account keys (also used by the storage-key guard test). */
export const PERSON_STORAGE_KEYS: Record<string, true> = {
  mc_auth_token: true,
  mc_user: true,
  "mc-recent-chats": true,
  "mc-sessions-last-agent": true,
  "mc-sessions-last-group": true,
  "mc.heads.lastPair": true,
};
export const PERSON_STORAGE_PREFIXES = [
  "mc.newChat.",
  "mc.projectBranch.",
  "mc.nav.layout.",
  "mc-runtimes-cache:",
  "mc.browserLive.showAllTabs.",
  "chat.outbox.",
  "chat.draft.",
  "chat.told.",
  "chat.written.",
  "chat.stop.",
  "chat.resent.",
];
export const SESSION_PERSON_KEYS: Record<string, true> = {
  "mc.bench.w1.truncationAck": true,
};

const UNSENT_PREFIXES = [
  "chat.outbox.",
  "chat.draft.",
  "chat.told.",
  "chat.written.",
  "chat.stop.",
  "chat.resent.",
];

function safeStorage(kind: "localStorage" | "sessionStorage"): Storage | null {
  try {
    const scope = globalThis as typeof globalThis & { localStorage?: Storage; sessionStorage?: Storage };
    return scope[kind] ?? null;
  } catch {
    return null;
  }
}

function storageKeys(storage: Storage): string[] {
  const out: string[] = [];
  try {
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (key !== null) out.push(key);
    }
  } catch {
    /* blocked storage */
  }
  return out;
}

function isDeviceKey(key: string): boolean {
  return key in DEVICE_STORAGE_KEYS || DEVICE_STORAGE_PREFIXES.some((prefix) => key.startsWith(prefix));
}

function isUnsentKey(key: string): boolean {
  return UNSENT_PREFIXES.some((prefix) => key.startsWith(prefix));
}

function clearSessionTabStorage(): void {
  const session = safeStorage("sessionStorage");
  if (!session) return;
  for (const key of storageKeys(session)) {
    if (key in SESSION_DEVICE_KEYS) continue;
    try {
      session.removeItem(key);
    } catch {
      /* blocked storage */
    }
  }
}

function sanitizeAppState(storage: Storage): void {
  try {
    const raw = storage.getItem("mc-app-state");
    if (!raw) return;
    const parsed = JSON.parse(raw) as { state?: Record<string, unknown> } | null;
    if (!parsed || typeof parsed !== "object" || !parsed.state) return;
    storage.setItem(
      "mc-app-state",
      JSON.stringify({ ...parsed, state: { ...parsed.state, activeBoardId: null } }),
    );
  } catch {
    /* blocked or damaged */
  }
}

function clearPersonStorage(options: { keepUnsent?: boolean; keepAuth?: boolean }): void {
  const local = safeStorage("localStorage");
  if (local) {
    for (const key of storageKeys(local)) {
      if (key === AUTH_TOKEN_KEY || key === USER_INFO_KEY) {
        if (!options.keepAuth) {
          try {
            local.removeItem(key);
          } catch {
            /* blocked storage */
          }
        }
        continue;
      }
      if (isDeviceKey(key)) continue;
      if (options.keepUnsent && isUnsentKey(key)) continue;
      try {
        local.removeItem(key);
      } catch {
        /* blocked storage */
      }
    }
    sanitizeAppState(local);
  }
  clearSessionTabStorage();
}

function replace(where: string): void {
  if (typeof window === "undefined") return;
  try {
    const here = window.location.pathname.replace(/\/+$/, "") || "/";
    if (here === "/login" && where === "/login") return;
    window.location.replace(where);
  } catch {
    /* navigation unavailable */
  }
}

function reloadPage(): void {
  if (typeof window === "undefined") return;
  try {
    window.location.reload();
  } catch {
    /* navigation unavailable */
  }
}

/** An expired session: unsent words stay for the same person. The address of
 *  the page is not handed on, somebody else may sign in next. */
export function leaveExpiredAccount(): void {
  leaveAccount("/login", { keepUnsent: true });
}

/** A 401 ends the session only when the request's token is still current. */
export function handleUnauthorized(token: string, path: string): boolean {
  if (typeof window === "undefined" || path.includes("/auth/")) return false;
  if (leaving) return true; // the page is going already: the same end, not a second one
  if (getToken() !== token) return false;
  leaveExpiredAccount();
  return true;
}

export type LeaveWhere = string | (() => string | Promise<string>) | null;

export interface LeaveAccountOptions {
  /** Keep unsent chat messages/drafts (expired session: same person returns). */
  keepUnsent?: boolean;
  /** Keep the auth pair already in storage (role change / new token same person). */
  keepAuth?: boolean;
  /** New credentials to overwrite the old pair with (login / register). */
  next?: { token: string; user: unknown };
  /** Work that needs the new token before the reload (locale lookup). */
  beforeReplace?: () => void | Promise<void>;
}

/**
 * Clear everything that belongs to a person, then load the page anew. One
 * place for sign-out, 401, login over an old session and account changes.
 * `null` reloads the current page in place (safe with a URL hash).
 */
export async function leaveAccount(where: LeaveWhere, options: LeaveAccountOptions = {}): Promise<void> {
  markLeaving();
  try {
    if (typeof document !== "undefined") forgetPage();
  } catch {
    /* cookie unavailable: still leave */
  }
  try {
    clearPersonStorage({
      keepUnsent: options.keepUnsent,
      keepAuth: options.next ? false : options.keepAuth,
    });
  } catch {
    /* storage blocked: still clear what is reachable */
  }
  if (options.next) {
    const local = safeStorage("localStorage");
    if (!local) {
      resetLeaving();
      throw new Error("storage_unavailable");
    }
    try {
      local.setItem(AUTH_TOKEN_KEY, options.next.token);
      local.setItem(USER_INFO_KEY, JSON.stringify(options.next.user));
    } catch {
      try {
        local.removeItem(AUTH_TOKEN_KEY);
        local.removeItem(USER_INFO_KEY);
      } catch {
        /* storage blocked */
      }
      resetLeaving();
      throw new Error("storage_unavailable");
    }
  }
  const resolveWhere = async (): Promise<void> => {
    if (options.beforeReplace) {
      try {
        await options.beforeReplace();
      } catch {
        /* locale lookup failure must not prevent navigation */
      }
    }
    if (where === null) {
      reloadPage();
      return;
    }
    const target = typeof where === "string" ? where : await where();
    replace(target);
  };
  if ((typeof where === "string" || where === null) && !options.beforeReplace) {
    if (where === null) reloadPage();
    else replace(where);
    return;
  }
  await resolveWhere();
}

function readStoredUser(): { id: string; email: string; name: string; role: string } | null {
  const local = safeStorage("localStorage");
  if (!local) return null;
  try {
    const raw = local.getItem(USER_INFO_KEY);
    const value = raw ? (JSON.parse(raw) as Partial<{ id: string; email: string; name: string; role: string }> | null) : null;
    if (!value || typeof value.id !== "string" || typeof value.role !== "string") return null;
    return {
      id: value.id,
      email: typeof value.email === "string" ? value.email : "",
      name: typeof value.name === "string" ? value.name : "",
      role: value.role,
    };
  } catch {
    return null;
  }
}

interface SessionSnapshot {
  token: string;
  user: { id: string; email: string; name: string; role: string } | null;
}

/**
 * Watch another tab's sign-out or account/role change; a new token for the
 * same person is not an account change. The changing tab owns localStorage,
 * so this clears only its own tab storage and reloads — it never writes or
 * removes a local key. A token before its user is written waits for the next
 * event. Mounted once in Providers.
 */
export function startSessionWatch(): () => void {
  if (typeof window === "undefined") return () => {};
  const local = safeStorage("localStorage");
  if (!local) return () => {};
  const snapshot = (): SessionSnapshot => ({
    token: (() => {
      try {
        return local.getItem(AUTH_TOKEN_KEY) ?? "";
      } catch {
        return "";
      }
    })(),
    user: readStoredUser(),
  });
  const owner = (s: SessionSnapshot) => (s.user ? `${s.user.id}|${s.user.role}` : "");
  let seen = snapshot();
  const onStorage = (e: StorageEvent) => {
    if (e.key !== null && e.key !== AUTH_TOKEN_KEY && e.key !== USER_INFO_KEY) return;
    const next = snapshot();
    const prevOwner = owner(seen);
    const nextOwner = owner(next);
    const prevToken = seen.token;
    seen = next;
    if (next.token && !next.user) return; // login writes token first; wait for user
    if (!next.token) {
      if (prevToken) {
        markLeaving();
        clearSessionTabStorage();
        reloadPage();
      }
      return;
    }
    if (prevOwner && prevOwner === nextOwner) return; // same person, new token
    markLeaving();
    clearSessionTabStorage();
    reloadPage();
  };
  // Back can bring the old page from memory, with everything it showed.
  const onShow = (e: PageTransitionEvent) => {
    if (e.persisted && leaving) reloadPage();
  };
  window.addEventListener("storage", onStorage);
  window.addEventListener("pageshow", onShow);
  return () => {
    window.removeEventListener("storage", onStorage);
    window.removeEventListener("pageshow", onShow);
  };
}
