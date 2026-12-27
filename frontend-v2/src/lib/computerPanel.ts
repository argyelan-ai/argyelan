"use client";

/**
 * The computer panel beside an open chat (side panel, package 1): its width
 * limits and memory, and when the chat list has to step aside for it.
 *
 * Order when the room is not enough: first the panel gets narrower (down to
 * its floor), then the chat list steps aside while the panel is open, and only
 * when even that leaves the conversation under its floor does the panel lie
 * over the conversation. The person's own sidebar width is never changed.
 */
import { useSyncExternalStore } from "react";
import { SIDEBAR_DEFAULT, clampSidebarWidth, loadSidebarWidth } from "./sidebarWidth";

/** Below this the tabs, the picture and the file rows break. */
export const COMPUTER_PANEL_MIN = 360;
/** The conversation keeps at least this much beside the panel. */
export const CONVERSATION_MIN = 360;
/** First width: a little more than half of the room. */
export const COMPUTER_PANEL_DEFAULT_RATIO = 0.55;
export const COMPUTER_PANEL_STEP = 16;
/** One width per device. */
export const COMPUTER_PANEL_WIDTH_KEY = "mc.chat.computerPanelWidth";

/** Room of conversation + panel (`room`) is enough for both side by side. */
export function panelFitsBeside(room: number): boolean {
  return room >= CONVERSATION_MIN + COMPUTER_PANEL_MIN;
}

export function computerPanelMax(room: number): number {
  if (room <= 0) return Number.POSITIVE_INFINITY;
  return Math.max(COMPUTER_PANEL_MIN, room - CONVERSATION_MIN);
}

/** The width drawn for a wanted width (`null` = the first width). `room` 0 =
 *  not measured yet: only the floor applies. */
export function computerPanelWidth(wanted: number | null, room: number): number {
  const width = wanted ?? (room > 0 ? room * COMPUTER_PANEL_DEFAULT_RATIO : COMPUTER_PANEL_MIN);
  return Math.round(Math.max(COMPUTER_PANEL_MIN, Math.min(width, computerPanelMax(room))));
}

/** Whether the chat list has to step aside for an open panel in a window this
 *  wide, with the list as wide as the person made it. */
export function sidebarMustYield(viewport: number, sidebar: number): boolean {
  if (viewport <= 0) return false;
  return !panelFitsBeside(viewport - sidebar);
}

/** The chat list's width as it is drawn in a window this wide. */
export function currentSidebarWidth(viewport: number): number {
  return clampSidebarWidth(loadSidebarWidth() ?? SIDEBAR_DEFAULT, viewport);
}

export function loadComputerPanelWidth(): number | null {
  try {
    const raw = localStorage.getItem(COMPUTER_PANEL_WIDTH_KEY);
    if (raw == null || raw.trim() === "") return null;
    const n = Number(raw);
    return Number.isFinite(n) && n > 0 ? n : null;
  } catch {
    return null;
  }
}

/** `null` forgets the width (double-click reset). */
export function saveComputerPanelWidth(width: number | null): void {
  try {
    if (width == null) localStorage.removeItem(COMPUTER_PANEL_WIDTH_KEY);
    else localStorage.setItem(COMPUTER_PANEL_WIDTH_KEY, String(Math.round(width)));
  } catch {
    // Blocked storage (private mode): the width simply is not remembered.
  }
}

// The chat list steps aside: only for as long as a panel asks for it.
let yielding = false;
const listeners = new Set<() => void>();

export function setSidebarYield(on: boolean): void {
  if (yielding === on) return;
  yielding = on;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useSidebarYield(): boolean {
  return useSyncExternalStore(subscribe, () => yielding, () => false);
}
