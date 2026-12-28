"use client";

/**
 * The results of a chat: what its turns wrote themselves, and what a command
 * of theirs made in the files folder (`cp`, a script). The folder is listed
 * once per chat, once more when a turn ends and once about two seconds later;
 * listing it does not wake the computer. One reading serves the cards in the
 * conversation, the head's button and the choice in the Result tab.
 */
import { createContext, useContext, useEffect, useMemo, useRef } from "react";
import { openResult, openWindow, watchComputer } from "@/lib/chatCore/computerWindow";
import { allFolderResults, newestResults, resultsOf, shortNames, turnSpans, withListed, type TurnSpan } from "@/lib/chatCore/result";
import type { PlaceFileList } from "@/lib/chatCore/computer";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import { usePlaceFiles } from "./usePlaceFiles";

const AFTER_END_READ_MS = 2000;

export interface ChatResults {
  /** Per turn key, its files joined by a newline (see `newestResults`). */
  perTurn: Map<string, string>;
  /** Every result of the chat, newest first. */
  all: { path: string; at: string | null }[];
  /** The folder list was cut short: it does not claim to hold everything. */
  truncated: boolean;
  /** What tells each result apart: its name, or a path when names repeat. */
  names: Map<string, string>;
  /** The folder could be read: the choice holds what `all` holds. */
  listed: boolean;
  /** Files a turn wrote that a whole list, read after that turn, no longer has. */
  gone: Set<string>;
}

/** The turns as the matching sees them: what changes while an answer grows is left out. */
const signature = (spans: readonly TurnSpan[]) => spans.map((s) => `${s.key}|${s.start}|${s.end}|${s.running ? 1 : 0}|${s.files.map((f) => f.path).join(",")}`).join("\n");

export const ChatResultsContext = createContext<ChatResults | null>(null);
export const useChatResults = () => useContext(ChatResultsContext);

// "and 496 more" on a card: the choice in the Result tab opens as soon as it is
// there, however long the file takes to load. The wish belongs to that file:
// it holds while the file is open or loading in the Result tab, and is gone
// when the window closes, another file or tab opens, or the chat is left.
let ask: { chatId: string; path: string } | null = null;
const askers = new Set<() => void>();
let unwatch: (() => void) | null = null;
const stillMeant = () => {
  const now = openWindow();
  return ask !== null && now?.chatId === ask.chatId && now.view.tab === "result" && now.view.result?.path === ask.path;
};
function dropAsk() {
  ask = null;
  unwatch?.();
  unwatch = null;
}
/** Opens `path` in the Result tab and the choice above it once it is there. */
export function askChoice(chatId: string, path: string): void {
  openResult(chatId, path);
  ask = { chatId, path };
  unwatch ??= watchComputer(() => void (stillMeant() || dropAsk()));
  for (const f of askers) f();
}
/** The chat is left: a wish of it is not met later. */
export function forgetAsk(chatId: string): void {
  if (ask?.chatId === chatId) dropAsk();
}
/** Calls `open` once for each time the choice of this chat was asked for while `path` is open. */
export function useChoiceAsked(chatId: string, path: string, open: () => void): void {
  const opener = useRef(open);
  opener.current = open;
  useEffect(() => {
    const look = () => {
      if (ask?.chatId !== chatId || ask.path !== path || !stillMeant()) return;
      dropAsk();
      opener.current();
    };
    look();
    askers.add(look);
    return () => void askers.delete(look);
  }, [chatId, path]);
}

export function useChatResultsState(chatId: string, items: readonly TimelineItem[], hasPlace: boolean, turned: number): ChatResults | null {
  const { list, last, reload } = usePlaceFiles(chatId, hasPlace, turned);
  // A later read that fails takes nothing away: the last list that could be read counts.
  const known = list ?? last ?? null;
  const files = known?.files ?? null;
  const truncated = known?.truncated ?? false;
  const lastEnd = items.reduce<string | null>((last, i) => (i.type === "turn" && i.turn?.status !== "running" && (i.filesUntil ?? i.turn?.ended_at) ? (i.filesUntil ?? i.turn!.ended_at!) : last), null);
  useEffect(() => {
    if (!hasPlace || !lastEnd) return;
    const timer = setTimeout(reload, AFTER_END_READ_MS);
    return () => clearTimeout(timer);
  }, [chatId, hasPlace, lastEnd, reload]);
  // Matching hundreds of files to turns is not free: only again when the turns or the list really change.
  const spans = useRef<TurnSpan[]>([]);
  const now = turnSpans(items);
  const sig = signature(now);
  if (sig !== signature(spans.current)) spans.current = now;
  // The list there was when each turn was first seen finished: only a later one
  // can tell that a file of that turn is gone (no clocks of two machines compared).
  const seenWith = useRef(new Map<string, PlaceFileList | null>());
  for (const s of now) if (!s.running && s.end && !seenWith.current.has(s.key)) seenWith.current.set(s.key, known);
  useEffect(() => () => forgetAsk(chatId), [chatId]);
  return useMemo(() => {
    if (!hasPlace) return null;
    const all = allFolderResults(files);
    const perTurn = newestResults(withListed(spans.current, files));
    const shown = new Set([...all.map((r) => r.path), ...[...perTurn.values()].flatMap((v) => v.split("\n"))]);
    const gone = new Set<string>();
    if (known && !truncated) {
      const there = new Set(known.files.map((f) => f.path));
      for (const s of spans.current)
        if (seenWith.current.has(s.key) && seenWith.current.get(s.key) !== known)
          for (const path of resultsOf(s.files)) if (!there.has(path) && !path.split("/").some((part) => part.startsWith("."))) gone.add(path);
    }
    return { perTurn, all, truncated, names: shortNames([...shown]), listed: known !== null, gone };
    // `sig` stands for the turns: a new array of the same turns changes nothing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasPlace, sig, known, truncated]);
}
