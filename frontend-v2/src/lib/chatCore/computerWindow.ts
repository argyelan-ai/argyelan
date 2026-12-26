"use client";

import { useSyncExternalStore } from "react";

export type ComputerTab = "screen" | "files" | "console";

interface OpenWindow {
  chatId: string;
  tab: ComputerTab;
  view: { tab: ComputerTab };
}

let current: OpenWindow | null = null;
const listeners = new Set<() => void>();

const emit = () => listeners.forEach((listener) => listener());

export function openComputer(chatId: string, tab: ComputerTab): void {
  current = { chatId, tab, view: { tab } };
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

export function useComputerWindow(chatId: string): { tab: ComputerTab } | null {
  return useSyncExternalStore(
    subscribe,
    () => (current && current.chatId === chatId ? current.view : null),
    () => null,
  );
}
