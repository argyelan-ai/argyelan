"use client";

/**
 * The results of a chat: what its turns wrote themselves, and what a command
 * of theirs made in the files folder (`cp`, a script). The folder is listed
 * once per chat, once more when a turn ends and once about two seconds later;
 * listing it does not wake the computer. One reading serves the cards in the
 * conversation, the head's button and the choice in the Result tab.
 */
import { createContext, useContext, useEffect, useMemo } from "react";
import { allFolderResults, newestResults, withListed, type TurnSpan } from "@/lib/chatCore/result";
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
}

export const ChatResultsContext = createContext<ChatResults | null>(null);
export const useChatResults = () => useContext(ChatResultsContext);

export function useChatResultsState(chatId: string, items: readonly TimelineItem[], hasPlace: boolean, turned: number): ChatResults | null {
  const { list, last, reload } = usePlaceFiles(chatId, hasPlace, turned);
  // A later read that fails takes nothing away: the last list that could be read counts.
  const known = list ?? last ?? null;
  const files = known?.files ?? null;
  const truncated = known?.truncated ?? false;
  const lastEnd = items.reduce<string | null>((last, i) => (i.type === "turn" && i.turn?.status !== "running" && i.turn?.ended_at ? i.turn.ended_at : last), null);
  useEffect(() => {
    if (!hasPlace || !lastEnd) return;
    const timer = setTimeout(reload, AFTER_END_READ_MS);
    return () => clearTimeout(timer);
  }, [chatId, hasPlace, lastEnd, reload]);
  return useMemo(() => {
    if (!hasPlace) return null;
    const spans: TurnSpan[] = items.flatMap((i) =>
      i.type === "turn"
        ? [{ key: i.key, start: i.turn?.began ?? i.turn?.ts ?? i.at.ts ?? null, end: i.turn?.status === "running" ? null : i.turn?.ended_at ?? null, files: i.files, running: i.turn?.status === "running" }]
        : [],
    );
    return { perTurn: newestResults(withListed(spans, files)), all: allFolderResults(files), truncated };
  }, [hasPlace, items, files, truncated]);
}
