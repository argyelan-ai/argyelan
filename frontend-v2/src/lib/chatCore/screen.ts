import { BASE_URL } from "../authToken";

export type ScreenPhase = "off" | "starting" | "live" | "failed";
export type ScreenControl = "agent" | "you" | "other";

export interface ScreenPage {
  url: string;
  title: string;
}

export interface ScreenState {
  screen: ScreenPhase;
  reason: string | null;
  width: number | null;
  height: number | null;
  page: ScreenPage | null;
  control: ScreenControl;
  /** Taking over cut the agent off in the middle of its work: it goes on by
   *  itself when the browser comes back. Missing = not known, so the person is asked. */
  interrupted?: boolean;
}

export interface ScreenPointer {
  x: number;
  y: number;
  click: boolean;
}

export type ScreenRefusedOp = "take" | "done" | "input";
export type ScreenRefusedReason =
  | "not_allowed"
  | "other_has_control"
  | "no_browser"
  | "cut_unconfirmed"
  | "door_taken"
  | "too_fast"
  | "failed";

export interface ScreenRefused {
  op: ScreenRefusedOp;
  reason: ScreenRefusedReason;
}

export type ScreenMessage =
  | ({ type: "state" } & ScreenState)
  | ({ type: "pointer" } & ScreenPointer)
  | ({ type: "refused" } & ScreenRefused);

const PHASES: readonly ScreenPhase[] = ["off", "starting", "live", "failed"];
const CONTROLS: readonly ScreenControl[] = ["agent", "you", "other"];
const REFUSED_OPS: readonly ScreenRefusedOp[] = ["take", "done", "input"];
const REFUSED_REASONS: readonly ScreenRefusedReason[] = [
  "not_allowed",
  "other_has_control",
  "no_browser",
  "cut_unconfirmed",
  "door_taken",
  "too_fast",
  "failed",
];

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const exactKeys = (value: Record<string, unknown>, keys: readonly string[]) => {
  const own = Object.keys(value);
  return own.length === keys.length && keys.every((key) => Object.prototype.hasOwnProperty.call(value, key));
};

const isFiniteNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
const isOptionalSize = (value: unknown): value is number | null =>
  value === null || (isFiniteNumber(value) && value > 0);

const validState = ({ interrupted: cut, ...value }: Record<string, unknown>): ScreenState | null => {
  const interrupted = cut === true ? { interrupted: true } : {};
  if (!exactKeys(value, ["type", "screen", "reason", "width", "height", "page", "control"])) return null;
  const { screen, reason, width, height, page, control } = value;
  if (typeof screen !== "string" || !PHASES.includes(screen as ScreenPhase)) return null;
  if (reason !== null && typeof reason !== "string") return null;
  if (!isOptionalSize(width)) return null;
  if (!isOptionalSize(height)) return null;
  if (typeof control !== "string" || !CONTROLS.includes(control as ScreenControl)) return null;
  if (page === null) return { screen: screen as ScreenPhase, reason, width, height, page: null, control: control as ScreenControl, ...interrupted };
  if (!isObject(page) || !exactKeys(page, ["url", "title"])) return null;
  if (typeof page.url !== "string" || typeof page.title !== "string") return null;
  return {
    screen: screen as ScreenPhase,
    reason,
    width,
    height,
    page: { url: page.url, title: page.title },
    control: control as ScreenControl,
    ...interrupted,
  };
};

const validPointer = (value: Record<string, unknown>): ScreenPointer | null => {
  if (!exactKeys(value, ["type", "x", "y", "click"])) return null;
  const { x, y, click } = value;
  if (!isFiniteNumber(x) || x < 0 || x > 1) return null;
  if (!isFiniteNumber(y) || y < 0 || y > 1) return null;
  if (typeof click !== "boolean") return null;
  return { x, y, click };
};

const validRefused = (value: Record<string, unknown>): ScreenRefused | null => {
  if (!exactKeys(value, ["type", "op", "reason"])) return null;
  const { op, reason } = value;
  if (typeof op !== "string" || !REFUSED_OPS.includes(op as ScreenRefusedOp)) return null;
  if (typeof reason !== "string") return null;
  const known = REFUSED_REASONS.includes(reason as ScreenRefusedReason)
    ? (reason as ScreenRefusedReason)
    : "failed";
  return { op: op as ScreenRefusedOp, reason: known };
};

export function parseScreenText(raw: string): ScreenMessage | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isObject(parsed)) return null;
  if (parsed.type === "state") {
    const state = validState(parsed);
    return state ? { type: "state", ...state } : null;
  }
  if (parsed.type === "pointer") {
    const pointer = validPointer(parsed);
    return pointer ? { type: "pointer", ...pointer } : null;
  }
  if (parsed.type === "refused") {
    const refused = validRefused(parsed);
    return refused ? { type: "refused", ...refused } : null;
  }
  return null;
}

export function parseFrame(buf: ArrayBuffer): { n: number; jpeg: Blob } | null {
  if (!(buf instanceof ArrayBuffer) || buf.byteLength < 6) return null;
  const view = new DataView(buf);
  const n = view.getUint32(0, false);
  const bytes = new Uint8Array(buf, 4, 2);
  if (bytes[0] !== 0xff || bytes[1] !== 0xd8) return null;
  return { n, jpeg: new Blob([buf.slice(4)], { type: "image/jpeg" }) };
}

export function screenWsUrl(chatId: string, ticket: string): string {
  const base = BASE_URL.replace(/^http/, "ws");
  return `${base}/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/computer/screen?ticket=${encodeURIComponent(ticket)}`;
}

export interface FullscreenLayout {
  rotated: boolean;
  width: number;
  height: number;
}

/**
 * Fits a picture into a full-screen window. On a device held in the hand
 * (`turnable`) a wide picture in an upright window is rotated by 90°, so it
 * uses the long side; nobody turns a monitor, there it stays upright.
 */
export function fullscreenLayout(
  windowWidth: number,
  windowHeight: number,
  pictureWidth: number,
  pictureHeight: number,
  turnable: boolean,
): FullscreenLayout | null {
  if (![windowWidth, windowHeight, pictureWidth, pictureHeight].every((n) => Number.isFinite(n) && n > 0)) return null;
  const rotated = turnable && windowHeight > windowWidth && pictureWidth > pictureHeight;
  const contentWidth = rotated ? pictureHeight : pictureWidth;
  const contentHeight = rotated ? pictureWidth : pictureHeight;
  const scale = Math.min(windowWidth / contentWidth, windowHeight / contentHeight);
  return { rotated, width: contentWidth * scale, height: contentHeight * scale };
}
