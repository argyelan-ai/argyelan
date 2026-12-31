"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useLocale } from "next-intl";
import { fetchStreamTicket } from "@/lib/streamTicket";
import {
  parseFrame,
  parseScreenText,
  screenWsUrl,
  type ScreenPointer,
  type ScreenRefused,
  type ScreenState,
} from "@/lib/chatCore/screen";
import { clampWheel, type ScreenInputMessage } from "@/lib/chatCore/screenInput";

export type ScreenConnection = "connecting" | "open" | "lost" | "closed";
export type ScreenAsking = "take" | "done" | null;

export interface GiveBack {
  /** The agent goes on; otherwise it stays where it is. */
  resume: boolean;
  /** Words for the agent: the person's own message. */
  note?: string;
}

export interface ScreenSend {
  take: () => void;
  /** Gives the browser back. `how` only to a server that knows it (`ScreenState.interrupted` is there). */
  done: (how?: GiveBack) => void;
  input: (message: ScreenInputMessage) => void;
}

export interface ScreenHook {
  frame: string | null;
  state: ScreenState | null;
  pointer: ScreenPointer | null;
  connection: ScreenConnection;
  refused: ScreenRefused | null;
  asking: ScreenAsking;
  send: ScreenSend;
}

const DELAYS_MS = [1_000, 2_000, 5_000, 10_000] as const;
const FINAL_CLOSE_CODES = new Set([1000, 4003, 4404, 4409]);
const MOVE_MS = 50;
const WHEEL_MS = 50;
/** Taking over may have to start the browser first; after this nobody answers any more. */
const ANSWER_MS = 30_000;

const screenPath = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/computer/screen`;

type MoveMessage = Extract<ScreenInputMessage, { type: "mouse"; kind: "move" }>;
type WheelMessage = Extract<ScreenInputMessage, { type: "mouse"; kind: "wheel" }>;

export function useScreen(chatId: string, active: boolean): ScreenHook {
  const lang = useLocale() === "de" ? "de" : "en";
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState === "visible");
  const [frame, setFrame] = useState<string | null>(null);
  const [state, setState] = useState<ScreenState | null>(null);
  const [pointer, setPointer] = useState<ScreenPointer | null>(null);
  const [connection, setConnection] = useState<ScreenConnection>("connecting");
  const [refused, setRefused] = useState<ScreenRefused | null>(null);
  const [asking, setAsking] = useState<ScreenAsking>(null);
  const urlRef = useRef<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const stateRef = useRef<ScreenState | null>(null);
  const askingRef = useRef<ScreenAsking>(null);
  const openRef = useRef(false); // this line has shown what is there now: a click on an older picture hits something else
  const pendingMoveRef = useRef<MoveMessage | null>(null);
  const moveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastMoveSentRef = useRef<number | null>(null);
  const pendingWheelRef = useRef<WheelMessage | null>(null);
  const wheelTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearQueue = useCallback(() => {
    if (moveTimerRef.current !== null) {
      clearTimeout(moveTimerRef.current);
      moveTimerRef.current = null;
    }
    if (wheelTimerRef.current !== null) {
      clearTimeout(wheelTimerRef.current);
      wheelTimerRef.current = null;
    }
    pendingMoveRef.current = null;
    pendingWheelRef.current = null;
    lastMoveSentRef.current = null;
  }, []);

  const socketOpen = useCallback(() => {
    const sock = wsRef.current;
    return !!sock && sock.readyState === 1;
  }, []);

  const inputAllowed = useCallback(
    () => socketOpen() && openRef.current && stateRef.current?.control === "you" && askingRef.current !== "done",
    [socketOpen],
  );

  const sendJson = useCallback((payload: unknown): boolean => {
    const sock = wsRef.current;
    if (!sock || sock.readyState !== 1) return false;
    try {
      sock.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  }, []);

  const flushMove = useCallback(() => {
    if (moveTimerRef.current !== null) {
      clearTimeout(moveTimerRef.current);
      moveTimerRef.current = null;
    }
    const pending = pendingMoveRef.current;
    if (!pending) return;
    pendingMoveRef.current = null;
    if (!inputAllowed()) return;
    if (sendJson(pending)) lastMoveSentRef.current = Date.now();
  }, [inputAllowed, sendJson]);

  const flushWheel = useCallback(() => {
    if (wheelTimerRef.current !== null) {
      clearTimeout(wheelTimerRef.current);
      wheelTimerRef.current = null;
    }
    const pending = pendingWheelRef.current;
    if (!pending) return;
    pendingWheelRef.current = null;
    if (!inputAllowed()) return;
    const dx = clampWheel(pending.dx);
    const dy = clampWheel(pending.dy);
    if (dx === 0 && dy === 0) return;
    sendJson({ type: "mouse", kind: "wheel", x: pending.x, y: pending.y, dx, dy });
  }, [inputAllowed, sendJson]);

  const queueMove = useCallback(
    (message: MoveMessage) => {
      const now = Date.now();
      pendingMoveRef.current = message;
      if (moveTimerRef.current !== null) return;
      const last = lastMoveSentRef.current;
      if (last === null || now - last >= MOVE_MS) {
        const next = pendingMoveRef.current;
        pendingMoveRef.current = null;
        if (inputAllowed() && sendJson(next)) lastMoveSentRef.current = now;
        return;
      }
      moveTimerRef.current = setTimeout(() => {
        moveTimerRef.current = null;
        flushMove();
      }, MOVE_MS - (now - last));
    },
    [flushMove, inputAllowed, sendJson],
  );

  const queueWheel = useCallback(
    (message: WheelMessage) => {
      const pending = pendingWheelRef.current;
      if (pending) {
        pendingWheelRef.current = {
          type: "mouse",
          kind: "wheel",
          x: message.x,
          y: message.y,
          dx: pending.dx + message.dx,
          dy: pending.dy + message.dy,
        };
        return;
      }
      pendingWheelRef.current = message;
      wheelTimerRef.current = setTimeout(() => {
        wheelTimerRef.current = null;
        flushWheel();
      }, WHEEL_MS);
    },
    [flushWheel],
  );

  const input = useCallback(
    (message: ScreenInputMessage) => {
      if (!inputAllowed()) return;
      if (message.type === "mouse") {
        if (message.kind === "move") {
          queueMove(message);
          return;
        }
        if (message.kind === "wheel") {
          flushMove();
          queueWheel(message);
          return;
        }
        flushMove();
        flushWheel();
        if (inputAllowed()) sendJson(message);
        return;
      }
      flushMove();
      flushWheel();
      if (inputAllowed()) sendJson(message);
    },
    [flushMove, flushWheel, inputAllowed, queueMove, queueWheel, sendJson],
  );

  const request = useCallback(
    (...[kind, how]: ["take"] | ["done", GiveBack?]) => {
      if (askingRef.current !== null) return;
      if (!socketOpen()) return;
      if (kind === "done") {
        flushMove();
        flushWheel();
      }
      const payload = kind === "take" ? { type: kind, lang } : { type: kind, ...(how && { resume: how.resume, ...(how.note ? { note: how.note } : {}) }) };
      if (!sendJson(payload)) return;
      askingRef.current = kind;
      setAsking(kind);
      setRefused(null);
    },
    [flushMove, flushWheel, lang, sendJson, socketOpen],
  );

  useEffect(() => {
    if (!asking) return;
    const timer = setTimeout(() => {
      askingRef.current = null;
      setAsking(null);
      setRefused({ op: asking, reason: "failed" });
    }, ANSWER_MS);
    return () => clearTimeout(timer);
  }, [asking]);

  const take = useCallback(() => request("take"), [request]);
  const done = useCallback((how?: GiveBack) => request("done", how), [request]);
  const send = useMemo<ScreenSend>(() => ({ take, done, input }), [take, done, input]);

  useEffect(() => {
    const onVisibility = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  useEffect(() => {
    if (!active || !visible || !chatId) {
      clearQueue();
      askingRef.current = null;
      setAsking(null);
      setRefused(null);
      openRef.current = false;
      stateRef.current = null;
      wsRef.current = null;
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
    clearQueue();
    askingRef.current = null;
    setAsking(null);
    setRefused(null);
    openRef.current = false;
    stateRef.current = null;
    wsRef.current = null;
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
      if (wsRef.current === sock) wsRef.current = null;
      openRef.current = false;
      stateRef.current = null; // who has control is said anew on the next line
      clearQueue();
      askingRef.current = null;
      setAsking(null);
      setRefused(null);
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
      wsRef.current = sock;
      // Not "open" yet: until this line has said something, an older picture
      // on the screen is an old one. A kept picture waits for a frame.
      const heard = () => {
        attempt = 0;
        openRef.current = true;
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
          if (message.type === "refused") {
            setRefused({ op: message.op, reason: message.reason });
            if (askingRef.current === message.op) {
              askingRef.current = null;
              setAsking(null);
            }
            if (!urlRef.current) heard();
            return;
          }
          const previousControl = stateRef.current?.control ?? null;
          const nextState: ScreenState = {
            screen: message.screen,
            reason: message.reason,
            width: message.width,
            height: message.height,
            page: message.page,
            control: message.control,
            ...(message.interrupted === undefined ? {} : { interrupted: message.interrupted }),
          };
          stateRef.current = nextState;
          setState(nextState);
          if (previousControl !== nextState.control) {
            setRefused(null);
            if (askingRef.current !== null) {
              askingRef.current = null;
              setAsking(null);
            }
            clearQueue();
          }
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
      if (wsRef.current === sock) wsRef.current = null;
      clearQueue();
      askingRef.current = null;
      setAsking(null);
      setRefused(null);
      stateRef.current = null;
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
  }, [chatId, active, visible, clearQueue]);

  return { frame, state, pointer, connection, refused, asking, send };
}
