"use client";

import { useCallback, useEffect, useState } from "react";
import { computerRefusal, listPlaceFiles, type PlaceFileList } from "@/lib/chatCore/computer";

export interface PlaceFilesState {
  status: "idle" | "loading" | "ready" | "failed";
  list: PlaceFileList | null;
  reason: string | null;
}

const IDLE: PlaceFilesState = { status: "idle", list: null, reason: null };
const LOADING: PlaceFilesState = { status: "loading", list: null, reason: null };

/**
 * The files of the chat's own folder (`GET …/computer/files`): read when the
 * list opens, and again when `refreshKey` changes (a turn ended while it is
 * open) or `reload()` is called. Nothing is read while it is closed.
 */
export function usePlaceFiles(chatId: string, active: boolean, refreshKey = 0) {
  const [kept, setKept] = useState<{ chatId: string; state: PlaceFilesState; last: PlaceFileList | null }>({ chatId, state: IDLE, last: null });
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  useEffect(() => {
    const setState = (next: PlaceFilesState | ((s: PlaceFilesState) => PlaceFilesState)) =>
      setKept((k) => {
        const before = k.chatId === chatId ? k.state : IDLE;
        const state = typeof next === "function" ? next(before) : next;
        return k.chatId === chatId && state === k.state ? k : { chatId, state, last: state.list ?? (k.chatId === chatId ? k.last : null) };
      });
    if (!active || !chatId) {
      setState((s) => (s.status === "idle" ? s : IDLE));
      return;
    }
    const abort = new AbortController();
    let live = true;
    setState((s) => (s.list ? { status: "ready", list: s.list, reason: null } : LOADING));
    listPlaceFiles(chatId, abort.signal).then(
      (list) => {
        if (live) setState({ status: "ready", list, reason: null });
      },
      (error) => {
        if (live) setState({ status: "failed", list: null, reason: computerRefusal(error) });
      },
    );
    return () => {
      live = false;
      abort.abort();
    };
  }, [chatId, active, refreshKey, nonce]);
  // The view stays when the chat changes: another chat's list is never this one's.
  const state = kept.chatId === chatId ? kept.state : active && chatId ? LOADING : IDLE;
  /** The newest list of this chat that could be read, also after a read that failed. */
  const last = kept.chatId === chatId ? kept.last : null;
  return { ...state, last, reload };
}
