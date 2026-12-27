/**
 * What a turn made that can be shown (ADR-121 §3, side panel package 2): a
 * file the agent wrote under `/workspace/files`, the chat's own folder that
 * outlives its computer. Pure functions: which files, in which order, of what
 * kind, and a still of a page that is read without being run.
 */
import type { FileChange } from "./steps";

/** The files folder as the agent sees it inside its computer. */
export const FILES_ROOT = "/workspace/files/";

export type ResultKind = "html" | "svg" | "image" | "pdf" | "markdown" | "text";

const KINDS: Record<string, ResultKind> = {
  html: "html",
  htm: "html",
  svg: "svg",
  png: "image",
  jpg: "image",
  jpeg: "image",
  gif: "image",
  webp: "image",
  pdf: "pdf",
  md: "markdown",
  markdown: "markdown",
  // Text a person reads. A page's own CSS and scripts are no result of their
  // own: their line changes stay in "Changes".
  txt: "text",
  csv: "text",
  json: "text",
  log: "text",
};

/** The type a picture's bytes get before they are drawn: from the NAME, never
 *  from the server (an SVG called `chart.png` must not be drawn as an SVG). */
export const PICTURE_TYPES: Readonly<Record<string, string>> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
};

export const extensionOf = (path: string): string => {
  const name = path.slice(path.lastIndexOf("/") + 1);
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
};

export const nameOf = (path: string): string => path.slice(path.lastIndexOf("/") + 1) || path;

/** What a file is, for showing; `null`: only a download. */
export const resultKind = (path: string): ResultKind | null => KINDS[extensionOf(path)] ?? null;

/** The path below the files folder, or `null` for a file elsewhere (the
 *  agent's code, a hidden file, a name that climbs out). */
export function filesPath(path: string): string | null {
  if (!path.startsWith(FILES_ROOT)) return null;
  const rel = path.slice(FILES_ROOT.length);
  const parts = rel.split("/");
  // The server refuses these names too; a line break would split the list below.
  if (/[\u0000-\u001f\u007f\\]/.test(rel)) return null;
  if (!rel || parts.some((p) => !p || p === "." || p === ".." || p.startsWith("."))) return null;
  return rel;
}

/** Which one leads the card: a page first (`index.html` before the others),
 *  then a picture, a PDF, a text, a drawing, anything else. */
const RANK: Record<ResultKind, number> = { html: 0, image: 1, pdf: 2, markdown: 3, svg: 4, text: 5 };
const rankOf = (path: string): number => {
  const kind = resultKind(path);
  if (kind === null) return 9;
  return RANK[kind] * 2 + (kind === "html" && /^index\.html?$/i.test(nameOf(path)) ? 0 : 1);
};

/** The showable files a turn wrote under the files folder (paths below it),
 *  the main one first, the others in the order they were written. */
export function resultsOf(files: readonly FileChange[]): string[] {
  const found: string[] = [];
  for (const f of files) {
    const rel = filesPath(f.path);
    if (rel !== null && resultKind(rel) !== null && !found.includes(rel)) found.push(rel);
  }
  return found
    .map((path, i) => ({ path, i }))
    .sort((a, b) => rankOf(a.path) - rankOf(b.path) || a.i - b.i)
    .map((r) => r.path);
}

/**
 * Each file under the newest turn that wrote it: an older turn that wrote the
 * same file shows only its line changes. `turns` in the order of the chat,
 * running turns left out by the caller. Gives, per turn key, its files joined
 * by a newline (one string, so a memoised turn keeps its props).
 */
export function newestResults(turns: readonly { key: string; files: readonly FileChange[] }[]): Map<string, string> {
  const owner = new Map<string, string>();
  for (const turn of turns) for (const path of resultsOf(turn.files)) owner.set(path, turn.key);
  const out = new Map<string, string>();
  for (const turn of turns) {
    const mine = resultsOf(turn.files).filter((path) => owner.get(path) === turn.key);
    if (mine.length) out.set(turn.key, mine.join("\n"));
  }
  return out;
}

export interface PageStill {
  title: string | null;
  heading: string | null;
  text: string | null;
}

const clean = (value: string | null | undefined, max: number): string | null => {
  const text = (value ?? "").replace(/\s+/g, " ").trim();
  if (!text) return null;
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
};

/**
 * A still of a page without running it: its title, its first heading and its
 * first lines of text, read with DOMParser (an inert document: no script
 * runs, nothing loads, nothing is laid out or drawn). Pure markup can freeze
 * MC when it is drawn (`HtmlPreview`), so the card draws these words in MC's
 * own type instead of the page.
 */
export function pageStill(html: string): PageStill {
  if (typeof DOMParser === "undefined") return { title: null, heading: null, text: null };
  const doc = new DOMParser().parseFromString(html, "text/html");
  for (const gone of Array.from(doc.querySelectorAll("script, style, noscript, template, svg, math"))) gone.remove();
  const heading = doc.querySelector("h1, h2, h3");
  const title = clean(doc.querySelector("title")?.textContent, 80);
  // The first lines after the heading (a page often puts a place or a date above it).
  const lines = Array.from(doc.querySelectorAll("p, li, td, figcaption, blockquote"));
  const after = heading ? lines.filter((el) => heading.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) : [];
  let text: string | null = null;
  for (const el of [...after, ...lines]) {
    text = clean(el.textContent, 160);
    if (text) break;
  }
  return { title, heading: clean(heading?.textContent, 80), text: text ?? clean(doc.body?.textContent, 160) };
}

/** A still of a Markdown text: its first heading and first lines. */
export function markdownStill(md: string): PageStill {
  const lines = md.split("\n").map((l) => l.trim()).filter(Boolean);
  const head = lines.find((l) => /^#{1,3}\s/.test(l));
  const body = lines.find((l) => !/^(#|[-*_]{3,}|```|\|)/.test(l));
  return { title: null, heading: clean(head?.replace(/^#+\s*/, ""), 80), text: clean(body, 160) };
}

/** What can ask for typed words: a field, a form, an editable spot. */
const ASKS = "form, input:not([type=hidden]), textarea, select, [contenteditable]:not([contenteditable=false])";
/** What can change the page after it is read, or lead to another one: then
 *  nobody can tell from the source whether a field will come. A template may
 *  be a declarative shadow root the parser does not attach (its field stays
 *  unseen); a base can send even a `#` link away; any element with a link
 *  (also an image map's area and an SVG link, in any namespace) leads on, but
 *  a style sheet's link does not. */
const MOVES = "script, iframe, frame, object, embed, meta[http-equiv], template, base, [*|href]:not([href^='#']):not(link)";

/**
 * Whether a page may ask for typed words (where a person could be tempted to
 * enter a password), read with DOMParser like `pageStill`: nothing runs. A
 * field or form says yes; so does anything that can build or swap the page
 * (a script, an inline handler, a frame, a link to another page), because
 * then it cannot be known. Only a page that is plainly words and pictures
 * says no.
 */
export function pageMayAsk(html: string): boolean {
  if (typeof DOMParser === "undefined") return true;
  try {
    const doc = new DOMParser().parseFromString(html, "text/html");
    if (doc.querySelector(ASKS) || doc.querySelector(MOVES)) return true;
    return Array.from(doc.querySelectorAll("*")).some((el) => Array.from(el.attributes).some((a) => /^on/i.test(a.name) || /^\s*javascript:/i.test(a.value)));
  } catch {
    // Unreadable: nobody can say, so the line shows.
    return true;
  }
}

/** The main file of the newest finished turn that made one, or `null`. */
export function newestResult(turns: readonly { files: readonly FileChange[] }[]): string | null {
  for (let i = turns.length - 1; i >= 0; i--) {
    const [main] = resultsOf(turns[i].files);
    if (main) return main;
  }
  return null;
}
