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

const emit = () => listeners.forEach((listener) => listener());

/** Opens the chat's computer on a tab. A result opened before stays a tab of
 *  the same chat; the Result tab without a result opens the screen. */
export function openComputer(chatId: string, tab: ComputerTab): void {
  const result = current?.chatId === chatId ? current.view.result : null;
  const next: ComputerTab = tab === "result" && !result ? "screen" : tab;
  if (current?.chatId === chatId && current.view.tab === next) return;
  current = { chatId, view: { tab: next, result } };
  emit();
}

/** Opens a file the agent made in the Result tab. */
export function openResult(chatId: string, path: string): void {
  if (current?.chatId === chatId && current.view.tab === "result" && current.view.result?.path === path) return;
  current = { chatId, view: { tab: "result", result: { path } } };
  emit();
}

export function closeComputer(): void {
  if (!current) return;
  current = null;
  emit();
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
