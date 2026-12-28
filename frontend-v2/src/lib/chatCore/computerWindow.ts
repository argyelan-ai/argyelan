"use client";

import { useSyncExternalStore } from "react";

/** The tabs of a chat's computer. `result` is a file the agent made; it is
 *  only a tab while there is one. */
export type ComputerTab = "result" | "screen" | "files" | "console";

/** A file the agent made, shown in the Result tab. */
export interface ComputerResult {
  /** Below the chat's files folder (`/workspace/files`), as `ResultView` takes it. */
  path: string;
}

export interface ComputerView {
  tab: ComputerTab;
  /** The file of the Result tab; without one that tab is not there. */
  result: ComputerResult | null;
}

interface OpenWindow {
  chatId: string;
  view: ComputerView;
}

let current: OpenWindow | null = null;
const listeners = new Set<() => void>();
/** What each chat showed last, kept while the page lives: the head's button
 *  opens it again where the person left it. */
const last = new Map<string, ComputerView>();
/** What each chat's sheet showed last (any tab but the screen, which a phone
 *  shows as a strip above the chat, not in the sheet). */
const lastSheet = new Map<string, ComputerView>();
const remember = () => {
  if (!current) return;
  last.set(current.chatId, current.view);
  if (current.view.tab !== "screen") lastSheet.set(current.chatId, current.view);
};

const emit = () => listeners.forEach((listener) => listener());

/** Opens the chat's computer on a tab. A result opened before stays a tab of
 *  the same chat, also after closing; the Result tab without a result opens
 *  the screen. */
export function openComputer(chatId: string, tab: ComputerTab): void {
  const result = current?.chatId === chatId ? current.view.result : (last.get(chatId)?.result ?? null);
  const next: ComputerTab = tab === "result" && !result ? "screen" : tab;
  if (current?.chatId === chatId && current.view.tab === next) return;
  current = { chatId, view: { tab: next, result } };
  remember();
  emit();
}

/** Opens a file the agent made in the Result tab. */
export function openResult(chatId: string, path: string): void {
  if (current?.chatId === chatId && current.view.tab === "result" && current.view.result?.path === path) return;
  current = { chatId, view: { tab: "result", result: { path } } };
  remember();
  emit();
}

export function closeComputer(): void {
  if (!current) return;
  current = null;
  emit();
}

/**
 * The head's button: closes the chat's open window, or opens it on the tab
 * this chat showed last; never seen here yet, on its newest result
 * (`newest`, below the files folder), else on Files. It never chooses the
 * Screen tab by itself: watching keeps the computer awake.
 */
export function toggleComputer(chatId: string, newest: string | null, { phone = false }: { phone?: boolean } = {}): void {
  if (phone) return toggleSheet(chatId, newest);
  if (current?.chatId === chatId) return closeComputer();
  const before = last.get(chatId);
  if (before?.tab === "result" && before.result) return openResult(chatId, before.result.path);
  if (before && before.tab !== "result") {
    current = { chatId, view: { tab: before.tab, result: before.result } };
    remember();
    return emit();
  }
  if (newest) return openResult(chatId, newest);
  openComputer(chatId, "files");
}

/** Whether the chat's computer counts as open for the head's button: on a
 *  phone only the sheet does, not the screen strip above the chat. */
export const shownAsOpen = (view: ComputerView | null, phone: boolean): boolean => view !== null && !(phone && view.tab === "screen");

/**
 * The head's button on a phone stands for the sheet; the screen strip has its
 * own ×. An open sheet closes. Otherwise the sheet opens on the tab it showed
 * last, else on the newest result, else on Files, and a strip that was up
 * goes (one view, not two). It never brings up the strip by itself, so there
 * is always a way back to Result, Files and Console.
 */
function toggleSheet(chatId: string, newest: string | null): void {
  const open = current?.chatId === chatId ? current.view : null;
  if (open && open.tab !== "screen") return closeComputer();
  const sheet = lastSheet.get(chatId);
  const result = open?.result ?? last.get(chatId)?.result ?? null;
  if (sheet?.tab === "result" && sheet.result) return openResult(chatId, sheet.result.path);
  if (sheet && sheet.tab !== "result") {
    current = { chatId, view: { tab: sheet.tab, result } };
    remember();
    return emit();
  }
  if (newest) return openResult(chatId, newest);
  current = { chatId, view: { tab: "files", result } };
  remember();
  emit();
}

/** Forgets what every chat showed last (tests). */
export function forgetComputerViews(): void {
  last.clear();
  lastSheet.clear();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Calls `listener` whenever any chat's window changes; returns the way to stop. */
export const watchComputer = (listener: () => void): (() => void) => subscribe(listener);

/** The open window right now, of whichever chat. */
export const openWindow = (): { chatId: string; view: ComputerView } | null => current;

export function useComputerWindow(chatId: string): ComputerView | null {
  return useSyncExternalStore(
    subscribe,
    () => (current && current.chatId === chatId ? current.view : null),
    () => null,
  );
}
