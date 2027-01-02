"use client";

/**
 * The server's words and shapes to the words of the view. One place, pure:
 * an unknown word never throws, never looks like access and never looks like
 * nothing runs.
 */
import type { Reach, RunState, Device, DeviceRun, Grant, Visit } from "./devices";

export interface RawDevice {
  id?: unknown;
  slug?: unknown;
  name?: unknown;
  address?: unknown;
  account?: unknown;
  setup?: unknown;
  reach?: unknown;
  locked?: unknown;
  hostKey?: unknown;
  checkedAt?: unknown;
  removingSince?: unknown;
  openVisits?: unknown;
}

export interface RawVisitPage {
  visits?: unknown;
  hasMore?: unknown;
  nextBefore?: unknown;
}

export interface MapDeviceOptions {
  /** Keys `${deviceId}:${chatId}` whose stop was not confirmed a second time. */
  again?: ReadonlySet<string>;
  visits?: Device["visits"];
  nextBefore?: string | null;
  trying?: boolean;
}

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" ? v : null);
const num = (v: unknown): number | undefined => (typeof v === "number" && Number.isFinite(v) ? v : undefined);

/** An ISO time as milliseconds; `null` when it is not a time. */
export function parseTime(v: unknown): number | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v !== "string" || !v.trim()) return null;
  const ms = Date.parse(v);
  return Number.isFinite(ms) ? ms : null;
}

const SETUPS = ["none", "waiting", "ready", "removing"] as const satisfies readonly Device["setup"][];
const RUN_STATES = ["running", "ok", "failed", "stopped", "unknown"] as const satisfies readonly RunState[];

const mapSetup = (v: unknown): Device["setup"] => SETUPS.find((s) => s === v) ?? "waiting";

const mapReach = (v: unknown, trying: boolean): Reach => {
  if (trying) return "trying";
  if (v === "ok") return "ok";
  if (v === "changed") return "changed";
  // off, closed, refused, null and a word this view does not know: not reachable.
  return "unreachable";
};

/** `open` with `ending: null` is an open window; `asked` is not a grant.
 *  `running` stays running; `unsure`, a missing field and an unknown word are
 *  a stop not confirmed (never access, never "nothing runs"). */
const grantOfVisit = (raw: unknown, deviceId: string, again?: ReadonlySet<string>): Grant | null => {
  if (!isObject(raw)) return null;
  const chatId = str(raw.chatId);
  const state = str(raw.state);
  if (state === "asked" || state === "declined") return null;
  const from = parseTime(raw.openedAt ?? raw.askedAt ?? raw.createdAt) ?? 0;
  const until = parseTime(raw.until ?? raw.askUntil) ?? 0;
  const endingRaw = "ending" in raw ? raw.ending : undefined;
  let ending: Grant["ending"];
  if (state === "open" && endingRaw === null) ending = undefined;
  else if (endingRaw === "running") ending = "running";
  else ending = "unsure";
  const key = `${deviceId}:${chatId ?? ""}`;
  const unsureAgain = ending === "unsure" && !!again?.has(key);
  return {
    chatId,
    chat: str(raw.chatTitle) ?? chatId ?? "",
    from,
    until,
    ...(ending ? { ending } : {}),
    ...(unsureAgain ? { again: true } : {}),
  };
};

/** One server device as the view knows it. `null` for a malformed row. */
export function mapDevice(raw: unknown, opts: MapDeviceOptions = {}): Device | null {
  if (!isObject(raw)) return null;
  const id = str(raw.id);
  const slug = str(raw.slug) ?? str(raw.name);
  if (!id || !slug) return null;
  const visits = Array.isArray(raw.openVisits) ? raw.openVisits : [];
  const grants = visits.flatMap((v) => {
    const grant = grantOfVisit(v, id, opts.again);
    return grant ? [grant] : [];
  });
  return {
    id,
    name: str(raw.name) ?? slug,
    address: str(raw.address) ?? "",
    account: str(raw.account) ?? "",
    setup: mapSetup(raw.setup),
    reach: mapReach(raw.reach, opts.trying === true),
    locked: raw.locked === true,
    checkedAt: parseTime(raw.checkedAt),
    grants,
    visits: opts.visits ?? "loading",
    ...(opts.nextBefore !== undefined ? { nextBefore: opts.nextBefore } : {}),
  };
}

const mapRun = (raw: unknown): DeviceRun | null => {
  if (!isObject(raw)) return null;
  const id = str(raw.id);
  if (!id) return null;
  const command = str(raw.command) ?? "";
  const at = str(raw.startedAt) ?? "";
  const state = RUN_STATES.find((s) => s === raw.state) ?? "unknown";
  const exitCode = num(raw.exitCode);
  const seconds = num(raw.seconds);
  const output = typeof raw.output === "string" ? raw.output : undefined;
  return {
    id,
    at,
    command,
    state,
    ...(exitCode !== undefined ? { exitCode } : {}),
    ...(seconds !== undefined ? { seconds } : {}),
    ...(output !== undefined ? { output } : {}),
    ...(raw.cut === true ? { cut: true } : {}),
  };
};

const mapVisit = (raw: unknown): Visit | null => {
  if (!isObject(raw)) return null;
  const id = str(raw.id);
  if (!id) return null;
  const from = parseTime(raw.openedAt ?? raw.askedAt ?? raw.createdAt) ?? 0;
  const until = parseTime(raw.until ?? raw.askUntil ?? raw.endedAt) ?? from;
  const runs = (Array.isArray(raw.runs) ? raw.runs : []).flatMap((r) => {
    const run = mapRun(r);
    return run ? [run] : [];
  });
  return {
    id,
    chat: str(raw.chatTitle) ?? str(raw.chatId) ?? "",
    from,
    until,
    runs,
  };
};

/** `GET /devices/{id}/visits`: the page as the view reads it. `null` when malformed. */
export function mapVisitPage(raw: unknown): { visits: Visit[]; hasMore: boolean; nextBefore: string | null } | null {
  if (!isObject(raw)) return null;
  const visits = (Array.isArray(raw.visits) ? raw.visits : []).flatMap((v) => {
    const visit = mapVisit(v);
    return visit ? [visit] : [];
  });
  return {
    visits,
    hasMore: raw.hasMore === true && !!str(raw.nextBefore),
    nextBefore: str(raw.nextBefore),
  };
}
