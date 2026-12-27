/**
 * The Files and Computer menu of a chat with a computer of its own (ADR-121):
 * its files folder (`/workspace/files`), turning it off and the GitHub switch.
 * Every refusal carries a code of `docs/specs/chat-commands.md`.
 */
import { BASE_URL, getToken } from "@/lib/authToken";
import { call, callBlob, Refused, Unreachable } from "./transport";

export interface PlaceFile {
  path: string;
  size: number;
  modified: string;
}

export interface PlaceFileList {
  files: PlaceFile[];
  truncated: boolean;
}

const chatPath = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}`;
const DOWNLOAD_TIMEOUT_MS = 120_000;
/** The GitHub switch answers when the new computer is up: at most two tries of 30 s, and Docker's own time. */
const SWITCH_TIMEOUT_MS = 90_000;

/** Where one file of the chat's own folder is read; every part of the path is
 *  encoded on its own (`a b/é#?.txt` stays two parts and loses nothing). */
export const placeFileUrl = (chatId: string, path: string): string =>
  `${chatPath(chatId)}/computer/files/${path.split("/").map(encodeURIComponent).join("/")}`;

const cleanList = (raw: unknown): PlaceFileList => {
  const body = (raw ?? {}) as { files?: unknown; truncated?: unknown };
  const files = (Array.isArray(body.files) ? body.files : []).flatMap((entry): PlaceFile[] => {
    const file = entry as { path?: unknown; size?: unknown; modified?: unknown } | null;
    if (!file || typeof file.path !== "string" || typeof file.modified !== "string" || typeof file.size !== "number") return [];
    return [{ path: file.path, size: file.size, modified: file.modified }];
  });
  return { files, truncated: body.truncated === true };
};

export const listPlaceFiles = (chatId: string, signal?: AbortSignal): Promise<PlaceFileList> =>
  call<unknown>(`${chatPath(chatId)}/computer/files`, { signal }).then(cleanList);

/** **Turn off now**: stops this chat's computer at once; files and chat stay. */
export const turnOffComputer = (chatId: string): Promise<void> =>
  call<unknown>(`${chatPath(chatId)}/computer/off`, { method: "POST" }, SWITCH_TIMEOUT_MS).then(() => undefined);

/** The chat's GitHub access switch; changing it renews the computer at once. */
export const setGithubAccess = (chatId: string, on: boolean): Promise<{ on: boolean }> =>
  call<unknown>(`${chatPath(chatId)}/computer/github`, { method: "POST", body: JSON.stringify({ on }) }, SWITCH_TIMEOUT_MS).then((raw) => {
    const answer = (raw ?? {}) as { on?: unknown };
    return { on: typeof answer.on === "boolean" ? answer.on : on };
  });

/** Saves one file of the folder under its own name (the last part of the path). */
export async function downloadPlaceFile(chatId: string, path: string): Promise<void> {
  const blob = await callBlob(placeFileUrl(chatId, path), {}, DOWNLOAD_TIMEOUT_MS);
  const url = URL.createObjectURL(blob);
  const name = path.slice(path.lastIndexOf("/") + 1);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

const PICTURE_MIME: Record<string, string> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
};

/** Only what a browser draws as a picture and nothing else; SVG and HTML are downloads. */
export function pictureMime(path: string): string | null {
  const name = path.slice(path.lastIndexOf("/") + 1);
  const dot = name.lastIndexOf(".");
  if (dot < 0) return null;
  return PICTURE_MIME[name.slice(dot + 1).toLowerCase()] ?? null;
}

/** The signed page route of a chat's files folder (backend routers/chat_result_view.py). */
export const RESULT_VIEW_PREFIX = "/api/v1/chat-view/";

/** A short-lived URL that shows an HTML page of the folder with the files next
 *  to it, for the sandboxed frame only (`POST …/computer/view-url`). */
export async function resultViewUrl(chatId: string, path: string, signal?: AbortSignal): Promise<string> {
  const raw = await call<unknown>(`${chatPath(chatId)}/computer/view-url`, { method: "POST", body: JSON.stringify({ path }), signal });
  const url = (raw as { url?: unknown } | null)?.url;
  if (typeof url !== "string" || !url.startsWith(RESULT_VIEW_PREFIX)) throw new Unreachable("unexpected view URL");
  return `${BASE_URL}${url}`;
}

/**
 * One file of the folder, at most `maxBytes` of it: a larger file is refused
 * with `too_large` before its bytes are read (by its length when the server
 * says it, else once more than that has come). A "no" carries the server's
 * code, as `call` does it; no answer is `Unreachable`.
 */
export async function readPlaceFile(chatId: string, path: string, maxBytes: number, signal?: AbortSignal): Promise<Blob> {
  let res: Response;
  try {
    res = await fetch(`${BASE_URL}${placeFileUrl(chatId, path)}`, {
      cache: "no-store",
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS)]) : AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS),
      headers: { Authorization: `Bearer ${getToken()}` },
    });
  } catch (e) {
    throw new Unreachable(String(e));
  }
  if (res.status >= 500) throw new Unreachable(`HTTP ${res.status}`);
  if (!res.ok) {
    let reason = res.status === 401 ? "signed_out" : res.status === 403 ? "not_allowed" : "failed";
    try {
      const detail = ((await res.json()) as { detail?: { reason?: unknown } }).detail;
      if (typeof detail?.reason === "string") reason = detail.reason;
    } catch {
      // no code with it: the status says enough
    }
    throw new Refused(res.status, reason);
  }
  const told = Number(res.headers.get("content-length"));
  if (Number.isFinite(told) && told > maxBytes) {
    res.body?.cancel().catch(() => undefined);
    throw new Refused(413, "too_large");
  }
  const reader = res.body?.getReader();
  if (!reader) {
    const blob = await res.blob();
    if (blob.size > maxBytes) throw new Refused(413, "too_large");
    return blob;
  }
  const parts: Uint8Array[] = [];
  let read = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      read += value.byteLength;
      if (read > maxBytes) {
        reader.cancel().catch(() => undefined);
        throw new Refused(413, "too_large");
      }
      parts.push(value);
    }
  } catch (e) {
    if (e instanceof Refused) throw e;
    throw new Unreachable(String(e));
  }
  return new Blob(parts as BlobPart[]);
}

/** Why a command of the computer was refused: the code of the answer, or none because it did not arrive. */
export const computerRefusal = (error: unknown): string =>
  error instanceof Refused ? error.reason : error instanceof Unreachable ? "no_connection" : "failed";
