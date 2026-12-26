"use client";

import { useEffect, useRef, useState } from "react";
import { fetchStreamTicket } from "@/lib/streamTicket";
import { parseFrame, parseScreenText, screenWsUrl, type ScreenPointer, type ScreenState } from "@/lib/chatCore/screen";

export type ScreenConnection = "connecting" | "open" | "lost" | "closed";

export interface ScreenHook {
  frame: string | null;
  state: ScreenState | null;
  pointer: ScreenPointer | null;
  connection: ScreenConnection;
}

const DELAYS_MS = [1_000, 2_000, 5_000, 10_000] as const;
const FINAL_CLOSE_CODES = new Set([1000, 4003, 4404, 4409]);

const screenPath = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/computer/screen`;

export function useScreen(chatId: string, active: boolean): ScreenHook {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState === "visible");
  const [frame, setFrame] = useState<string | null>(null);
  const [state, setState] = useState<ScreenState | null>(null);
  const [pointer, setPointer] = useState<ScreenPointer | null>(null);
  const [connection, setConnection] = useState<ScreenConnection>("connecting");
  const urlRef = useRef<string | null>(null);

  useEffect(() => {
    const onVisibility = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  useEffect(() => {
    if (!active || !visible || !chatId) {
      setFrame(null);
      setState(null);
      setPointer(null);
      setConnection("connecting");
      return;
    }

    const dropUrl = () => {
      const previous = urlRef.current;
      urlRef.current = null;
      if (previous) URL.revokeObjectURL(previous);
    };

    dropUrl();
    setFrame(null);
    setState(null);
    setPointer(null);
    setConnection("connecting");

    let stopped = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let ws: WebSocket | null = null;
    let handled: WebSocket | null = null;

    const schedule = () => {
      if (stopped) return;
      const delay = DELAYS_MS[Math.min(attempt, DELAYS_MS.length - 1)];
      attempt += 1;
      timer = setTimeout(() => {
        timer = null;
        void connect();
      }, delay);
    };

    const drop = (sock: WebSocket, code?: number) => {
      if (stopped || ws !== sock || handled === sock) return;
      handled = sock;
      ws = null;
      setPointer(null); // where it was on this line says nothing about the next one
      try {
        sock.close(1000); // also one that is still opening: nobody listens to it any more
      } catch {
        // already gone
      }
      if (code !== undefined && FINAL_CLOSE_CODES.has(code)) {
        setConnection("closed");
        return;
      }
      setConnection("lost");
      schedule();
    };

    const clearPicture = () => {
      dropUrl();
      setFrame(null);
    };

    async function connect() {
      if (stopped) return;
      let ticket: string;
      try {
        ticket = await fetchStreamTicket(screenPath(chatId));
      } catch {
        if (stopped) return;
        setConnection("lost");
        schedule();
        return;
      }
      if (stopped) return;
      const sock = new WebSocket(screenWsUrl(chatId, ticket));
      sock.binaryType = "arraybuffer";
      ws = sock;
      // Not "open" yet: until this line has said something, an older picture
      // on the screen is an old one. A kept picture waits for a frame.
      const heard = () => {
        attempt = 0;
        setConnection("open");
      };
      sock.onerror = () => drop(sock);
      sock.onclose = (event) => drop(sock, event.code);
      sock.onmessage = (event) => {
        if (stopped || ws !== sock) return;
        const data = event.data;
        if (typeof data === "string") {
          const message = parseScreenText(data);
          if (!message) return;
          attempt = 0;
          if (message.type === "pointer") {
            setPointer({ x: message.x, y: message.y, click: message.click });
            if (!urlRef.current) heard();
            return;
          }
          setState({
            screen: message.screen,
            reason: message.reason,
            width: message.width,
            height: message.height,
            page: message.page,
            control: message.control,
          });
          if (message.screen !== "live") {
            setPointer(null);
            clearPicture();
          }
          if (!urlRef.current) heard(); // no old picture that could pass for a live one
          return;
        }
        if (data instanceof ArrayBuffer) {
          const parsed = parseFrame(data);
          if (!parsed) return;
          heard();
          const next = URL.createObjectURL(parsed.jpeg);
          const previous = urlRef.current;
          urlRef.current = next;
          setFrame(next);
          if (previous) URL.revokeObjectURL(previous);
          if (sock.readyState === 1) sock.send(JSON.stringify({ type: "seen", n: parsed.n }));
        }
      };
    }

    void connect();

    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      const sock = ws;
      ws = null;
      setPointer(null); // where it was on this line says nothing about the next one
      if (sock) {
        sock.onerror = null;
        sock.onclose = null;
        sock.onmessage = null;
        try {
          sock.close(1000);
        } catch {
          // already gone
        }
      }
      dropUrl();
      setFrame(null);
    };
  }, [chatId, active, visible]);

  return { frame, state, pointer, connection };
}
