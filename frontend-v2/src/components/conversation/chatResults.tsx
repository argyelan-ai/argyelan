"use client";

/**
 * The results of a chat: what its turns wrote themselves, and what a command
 * of theirs made in the files folder (`cp`, a script). The folder is listed
 * once per chat and again after each turn's end; listing it does not wake the
 * computer. One reading serves the cards in the conversation, the head's
 * button and the choice in the Result tab.
 */
import { createContext, useContext, useMemo } from "react";
import { allResults, newestResults, withListed, type TurnSpan } from "@/lib/chatCore/result";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import { usePlaceFiles } from "./usePlaceFiles";

export interface ChatResults {
  /** Per turn key, its files joined by a newline (see `newestResults`). */
  perTurn: Map<string, string>;
  /** Every result of the chat, newest first. */
  all: { path: string; at: string | null }[];
}

export const ChatResultsContext = createContext<ChatResults | null>(null);
export const useChatResults = () => useContext(ChatResultsContext);

export function useChatResultsState(chatId: string, items: readonly TimelineItem[], hasPlace: boolean, turned: number): ChatResults | null {
  const listing = usePlaceFiles(chatId, hasPlace, turned);
  const files = listing.list?.files ?? null;
  return useMemo(() => {
    if (!hasPlace) return null;
    const spans: TurnSpan[] = items.flatMap((i) =>
      i.type === "turn" && i.turn?.status !== "running" ? [{ key: i.key, start: i.turn?.ts ?? i.at.ts ?? null, end: i.turn?.ended_at ?? null, files: i.files }] : [],
    );
    return { perTurn: newestResults(withListed(spans, files)), all: allResults(spans, files) };
  }, [hasPlace, items, files]);
}
