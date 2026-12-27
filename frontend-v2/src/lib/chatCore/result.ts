/**
 * What a turn made that can be shown (ADR-121 §3, side panel package 2): a
 * file the agent wrote under `/workspace/files`, the chat's own folder that
 * outlives its computer. Pure functions: which files, in which order, of what
 * kind, and a still of a page that is read without being run.
 */
import type { FileChange } from "./steps";
import type { TimelineItem } from "./timeline";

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

/** A file of the chat's files folder as the folder lists it (path below it). */
export interface ListedFile {
  path: string;
  modified: string;
}

/** A finished turn with its start, its end and the files it wrote. */
export interface TurnSpan {
  key: string;
  start: string | null;
  end: string | null;
  files: readonly FileChange[];
  running?: boolean;
}

const showable = (path: string): boolean => resultKind(path) !== null && !path.split("/").some((part) => part.startsWith("."));

/** Every showable, not hidden file of the folder, newest first, path as tie-break. */
export function allFolderResults(listing: readonly ListedFile[] | null): { path: string; at: string }[] {
  if (!listing?.length) return [];
  const found: { path: string; at: string; time: number }[] = [];
  for (const file of listing) {
    if (!showable(file.path)) continue;
    const time = Date.parse(file.modified);
    if (Number.isNaN(time)) continue;
    found.push({ path: file.path, at: file.modified, time });
  }
  return found.sort((a, b) => b.time - a.time || (a.path < b.path ? -1 : a.path > b.path ? 1 : 0)).map(({ path, at }) => ({ path, at }));
}

/** The turns of a chat as spans of time, for `withListed`. A part above a
 *  steering message after which nothing came holds until its turn's end. */
export function turnSpans(items: readonly TimelineItem[]): TurnSpan[] {
  return items.flatMap((i) =>
    i.type === "turn"
      ? [{ key: i.key, start: i.turn?.began ?? i.turn?.ts ?? i.at.ts ?? null, end: i.turn?.status === "running" ? null : (i.filesUntil ?? i.turn?.ended_at ?? null), files: i.files, running: i.turn?.status === "running" }]
      : [],
  );
}

/**
 * What tells each path apart from the others: its name, or as many folders
 * before it as it takes when another path has the same name ("a/index.html").
 */
export function shortNames(paths: readonly string[]): Map<string, string> {
  const parts = paths.map((p) => p.split("/"));
  const out = new Map<string, string>();
  parts.forEach((mine, i) => {
    let depth = 1;
    const tail = (p: string[], d: number) => p.slice(-d).join("/");
    while (depth < mine.length && parts.some((other, j) => j !== i && tail(other, depth) === tail(mine, depth))) depth += 1;
    out.set(paths[i], tail(mine, depth));
  });
  return out;
}

/** How long after a turn's end a file may still be its own (a slow disk). */
const AFTER_END_MS = 2000;

/**
 * The files a turn made without writing them itself (a command: `cp`, a
 * script): each showable file of the folder joins the turn whose time holds
 * its last change, or ends just before it while the next has not begun (turns
 * can follow each other within milliseconds: never before a turn's start).
 * Files the turn wrote itself are not counted twice. A file changed later
 * outside any turn belongs to none.
 */
export function withListed(turns: readonly TurnSpan[], listing: readonly ListedFile[] | null): { key: string; files: FileChange[] }[] {
  const out = turns.filter((t) => !t.running).map((t) => ({ key: t.key, files: [...t.files] }));
  if (!listing?.length) return out;
  const spans = turns.map((t) => ({ start: t.start ? Date.parse(t.start) : NaN, end: t.end ? Date.parse(t.end) : NaN }));
  for (const file of listing) {
    if (!showable(file.path)) continue;
    const at = Date.parse(file.modified);
    if (Number.isNaN(at)) continue;
    let owner = spans.findIndex((s) => s.start <= at && at <= s.end);
    if (owner < 0) owner = spans.findIndex((s, i) => s.end < at && at <= s.end + AFTER_END_MS && !(spans[i + 1]?.start <= at));
    if (owner < 0) continue;
    const target = out.find((o) => o.key === turns[owner].key);
    if (!target) continue;
    const full = FILES_ROOT + file.path;
    if (!target.files.some((f) => filesPath(f.path) === file.path)) target.files.push({ path: full, edits: [] });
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

/** The only elements a page may have and still be known not to ask: words,
 *  lists, tables and pictures. Anything else (a field, a form, a script, a
 *  frame, an SVG, a template, a noscript the parser reads otherwise than the
 *  frame, a style sheet's link, …) cannot be judged from the source. */
const QUIET_ELEMENTS: ReadonlySet<string> = new Set(
  ("html head body title style meta h1 h2 h3 h4 h5 h6 p br hr ul ol li dl dt dd blockquote pre code em strong b i u s small sub sup " +
    "mark span div section article header footer main nav aside figure figcaption img picture source table thead tbody tfoot tr th " +
    "td caption colgroup col a abbr time").split(" "),
);
const HTML_NS = "http://www.w3.org/1999/xhtml";
/** CSS that makes any element a field, or brings in more CSS; an escape could hide either. */
const LOUD_CSS = /user-modify|@import|\\/i;

/**
 * Whether a page may ask for typed words (where a person could be tempted to
 * enter a password), read with DOMParser like `pageStill`: nothing runs. An
 * allow list, not a block list: it says no only when every element is a plain
 * HTML one from `QUIET_ELEMENTS` (a link only to a place on the page, a meta
 * that does not refresh, a style that makes nothing editable), and no
 * attribute can act (no handler, no `javascript:`, no editable spot, no
 * style that makes one). Everything else says yes: then it cannot be known.
 */
export function pageMayAsk(html: string): boolean {
  if (typeof DOMParser === "undefined") return true;
  try {
    const doc = new DOMParser().parseFromString(html, "text/html");
    for (const el of Array.from(doc.querySelectorAll("*"))) {
      const name = el.localName;
      if (el.namespaceURI !== HTML_NS || !QUIET_ELEMENTS.has(name)) return true;
      if (name === "meta" && el.hasAttribute("http-equiv")) return true;
      if (name === "a" && el.hasAttribute("href") && !el.getAttribute("href")!.startsWith("#")) return true;
      if (name === "style" && LOUD_CSS.test(el.textContent ?? "")) return true;
      for (const at of Array.from(el.attributes)) {
        if (/^on/i.test(at.name) || at.name === "contenteditable" || /^\s*javascript:/i.test(at.value)) return true;
        if (at.name === "style" && LOUD_CSS.test(at.value)) return true;
      }
    }
    return false;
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
