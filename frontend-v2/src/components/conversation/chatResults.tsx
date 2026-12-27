"use client";

/**
 * The results of a chat: what its turns wrote themselves, and what a command
 * of theirs made in the files folder (`cp`, a script). The folder is listed
 * once per chat, once more when a turn ends and once about two seconds later;
 * listing it does not wake the computer. One reading serves the cards in the
 * conversation, the head's button and the choice in the Result tab.
 */
import { createContext, useContext, useEffect, useMemo, useRef } from "react";
import { allFolderResults, newestResults, shortNames, turnSpans, withListed, type TurnSpan } from "@/lib/chatCore/result";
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
}

/** The turns as the matching sees them: what changes while an answer grows is left out. */
const signature = (spans: readonly TurnSpan[]) => spans.map((s) => `${s.key}|${s.start}|${s.end}|${s.running ? 1 : 0}|${s.files.map((f) => f.path).join(",")}`).join("\n");

export const ChatResultsContext = createContext<ChatResults | null>(null);
export const useChatResults = () => useContext(ChatResultsContext);

// "and 496 more" on a card: the choice in the Result tab opens as soon as it is there.
// A wish nobody could meet soon is dropped: the choice never opens unasked later.
const ASK_MS = 2000;
const asked = new Map<string, number>();
const askers = new Set<() => void>();
export function askChoice(chatId: string): void {
  asked.set(chatId, Date.now());
  for (const f of askers) f();
}
/** Calls `open` once for each time the choice of this chat was asked for. */
export function useChoiceAsked(chatId: string, open: () => void): void {
  const opener = useRef(open);
  opener.current = open;
  useEffect(() => {
    const look = () => {
      const at = asked.get(chatId);
      if (at === undefined) return;
      asked.delete(chatId);
      if (Date.now() - at <= ASK_MS) opener.current();
    };
    look();
    askers.add(look);
    return () => void askers.delete(look);
  }, [chatId]);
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
  return useMemo(() => {
    if (!hasPlace) return null;
    const all = allFolderResults(files);
    const perTurn = newestResults(withListed(spans.current, files));
    const shown = new Set([...all.map((r) => r.path), ...[...perTurn.values()].flatMap((v) => v.split("\n"))]);
    return { perTurn, all, truncated, names: shortNames([...shown]) };
    // `sig` stands for the turns: a new array of the same turns changes nothing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasPlace, sig, files, truncated]);
}
