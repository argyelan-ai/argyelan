"use client";

/**
 * Where an opened result shows: one function for every "Open" in the chat.
 * For now it opens `ResultView` in a dialog (`ResultDialog`, one per chat
 * view); the side panel takes this over later, and only this module changes.
 */
import { useSyncExternalStore } from "react";

export interface OpenResult {
  chatId: string;
  /** Below the chat's files folder (`/workspace/files`). */
  path: string;
}

let current: OpenResult | null = null;
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((listener) => listener());

/** Shows the file `path` of the chat's files folder. */
export function openResult(chatId: string, path: string): void {
  current = { chatId, path };
  emit();
}

export function closeResult(): void {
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

/** The result open for this chat, or `null`. */
export function useOpenResult(chatId: string): OpenResult | null {
  return useSyncExternalStore(
    subscribe,
    () => (current && current.chatId === chatId ? current : null),
    () => null,
  );
}
