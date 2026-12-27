export type ScreenMod = "ctrl" | "shift";
export type ScreenMouseButton = "left" | "middle" | "right";
export type ScreenKeyName =
  | "Enter"
  | "Tab"
  | "Backspace"
  | "Delete"
  | "Escape"
  | "ArrowLeft"
  | "ArrowRight"
  | "ArrowUp"
  | "ArrowDown"
  | "Home"
  | "End"
  | "PageUp"
  | "PageDown"
  | "a"
  | "c"
  | "v"
  | "x"
  | "z";

export type ScreenKeyMessage = { type: "key"; key: ScreenKeyName; mods: ScreenMod[] };
export type ScreenTextMessage = { type: "text"; text: string };

export type ScreenInputMessage =
  | { type: "mouse"; kind: "move"; x: number; y: number }
  | { type: "mouse"; kind: "down" | "up"; x: number; y: number; button: ScreenMouseButton; clicks: number }
  | { type: "mouse"; kind: "wheel"; x: number; y: number; dx: number; dy: number }
  | ScreenKeyMessage
  | ScreenTextMessage;

export interface ScreenBox {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface ScreenPoint {
  x: number;
  y: number;
}

export interface KeyEventLike {
  key: string;
  ctrlKey: boolean;
  metaKey: boolean;
  altKey: boolean;
  shiftKey: boolean;
  isComposing: boolean;
}

export interface WheelEventLike {
  deltaX: number;
  deltaY: number;
  deltaMode: number;
}

export interface WheelDelta {
  dx: number;
  dy: number;
}

const SPECIAL_KEYS: readonly ScreenKeyName[] = [
  "Enter",
  "Tab",
  "Backspace",
  "Delete",
  "Escape",
  "ArrowLeft",
  "ArrowRight",
  "ArrowUp",
  "ArrowDown",
  "Home",
  "End",
  "PageUp",
  "PageDown",
];

const CONTROL_KEYS: readonly ScreenKeyName[] = ["a", "c", "v", "x", "z"];
const MAX_TEXT = 4000;
const MAX_WHEEL = 2000;

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value));
const clampUnit = (value: number) => clamp(value, 0, 1);
const clampWheel = (value: number) => clamp(value, -MAX_WHEEL, MAX_WHEEL);

export function pointAt(clientX: number, clientY: number, box: ScreenBox, rotated: boolean): ScreenPoint | null {
  if (![clientX, clientY, box.left, box.top, box.width, box.height].every(Number.isFinite)) return null;
  if (box.width <= 0 || box.height <= 0) return null;
  if (clientX < box.left || clientX > box.left + box.width) return null;
  if (clientY < box.top || clientY > box.top + box.height) return null;
  const sx = clampUnit((clientX - box.left) / box.width);
  const sy = clampUnit((clientY - box.top) / box.height);
  if (!rotated) return { x: sx, y: sy };
  return { x: sy, y: clampUnit(1 - sx) };
}

export function edgeAt(clientX: number, clientY: number, box: ScreenBox): ScreenPoint | null {
  if (![clientX, clientY, box.left, box.top, box.width, box.height].every(Number.isFinite)) return null;
  if (box.width <= 0 || box.height <= 0) return null;
  return {
    x: clamp(clientX, box.left, box.left + box.width),
    y: clamp(clientY, box.top, box.top + box.height),
  };
}

const SHIFT_WITH_CTRL: ReadonlySet<string> = new Set([
  "ArrowLeft",
  "ArrowRight",
  "ArrowUp",
  "ArrowDown",
  "Home",
  "End",
  "Tab",
]);
const SHIFT_ALONE: ReadonlySet<string> = new Set([...SHIFT_WITH_CTRL, "Enter", "PageUp", "PageDown"]);

const MAC_KEYS: Readonly<Record<string, { key: ScreenKeyName; mods: readonly ScreenMod[] }>> = {
  ArrowLeft: { key: "Home", mods: [] },
  ArrowRight: { key: "End", mods: [] },
  ArrowUp: { key: "Home", mods: ["ctrl"] },
  ArrowDown: { key: "End", mods: ["ctrl"] },
};

export function keyOf(event: KeyEventLike): ScreenKeyMessage | ScreenTextMessage | null {
  if (event.isComposing) return null;
  const key = event.key;
  const ctrl = event.ctrlKey || event.metaKey;

  if ((SPECIAL_KEYS as readonly string[]).includes(key)) {
    const mods: ScreenMod[] = [];
    if (event.metaKey && !event.ctrlKey) {
      // A Mac's own habits, in the words of the browser over there (Linux).
      const there = MAC_KEYS[key];
      if (there) return { type: "key", key: there.key, mods: event.shiftKey ? [...there.mods, "shift"] : [...there.mods] };
      if (["Enter", "Backspace", "Delete"].includes(key)) return { type: "key", key: key as ScreenKeyName, mods: ["ctrl"] };
      return null;
    }
    if (event.ctrlKey) mods.push("ctrl");
    // Shift only where it selects, steps back or breaks a line: with Escape or
    // Delete it opens the browser's own tools, which the server refuses.
    const shifted = event.ctrlKey ? SHIFT_WITH_CTRL : SHIFT_ALONE;
    if (event.shiftKey && shifted.has(key)) mods.push("shift");
    return { type: "key", key: key as ScreenKeyName, mods };
  }

  if (key.length === 0) return null;
  const chars = Array.from(key);
  if (chars.length !== 1) return null;
  const codePoint = key.codePointAt(0);
  if (codePoint === undefined || codePoint < 0x20 || codePoint === 0x7f) return null;

  if (ctrl && !event.altKey) {
    const lower = key.toLowerCase();
    if (lower === "v") return null;
    if (!(CONTROL_KEYS as readonly string[]).includes(lower)) return null;
    if (event.shiftKey && lower !== "z") return null; // ctrl+shift+c would open the inspector
    const mods: ScreenMod[] = ["ctrl"];
    if (event.shiftKey) mods.push("shift");
    return { type: "key", key: lower as ScreenKeyName, mods };
  }
  if (event.metaKey) return null;
  return { type: "text", text: key };
}

export function textMessages(text: string): ScreenTextMessage[] {
  const normalized = text.replace(/\r\n/g, "\n");
  if (normalized.length === 0) return [];
  const messages: ScreenTextMessage[] = [];
  let chunk = "";
  let units = 0;
  for (const char of normalized) {
    const size = char.length;
    if (units + size > MAX_TEXT && chunk.length > 0) {
      messages.push({ type: "text", text: chunk });
      chunk = "";
      units = 0;
    }
    chunk += char;
    units += size;
  }
  if (chunk.length > 0) messages.push({ type: "text", text: chunk });
  return messages;
}

export function wheelOf(event: WheelEventLike): WheelDelta | null {
  const scale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 800 : 1;
  const rawX = event.deltaX * scale;
  const rawY = event.deltaY * scale;
  if (!Number.isFinite(rawX) || !Number.isFinite(rawY)) return null;
  const dx = clampWheel(rawX);
  const dy = clampWheel(rawY);
  if (dx === 0 && dy === 0) return null;
  return { dx, dy };
}

export { clampWheel };
