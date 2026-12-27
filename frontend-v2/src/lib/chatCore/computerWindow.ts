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
const remember = () => {
  if (current) last.set(current.chatId, current.view);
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
export function toggleComputer(chatId: string, newest: string | null): void {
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

/** Forgets what every chat showed last (tests). */
export function forgetComputerViews(): void {
  last.clear();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useComputerWindow(chatId: string): ComputerView | null {
  return useSyncExternalStore(
    subscribe,
    () => (current && current.chatId === chatId ? current.view : null),
    () => null,
  );
}
