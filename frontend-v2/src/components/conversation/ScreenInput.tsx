"use client";

import { useEffect, useRef } from "react";
import {
  edgeAt,
  keyOf,
  pointAt,
  textMessages,
  wheelOf,
  type ScreenBox,
  type ScreenInputMessage,
  type ScreenMouseButton,
  type ScreenPoint,
} from "@/lib/chatCore/screenInput";

type ScreenInputProps = {
  input: (message: ScreenInputMessage) => void;
  rotated: boolean;
  width: number;
  height: number;
  label: string;
  /** Asked once, when the layer appears. */
  autoFocus?: () => boolean;
};

type TouchState = {
  id: number;
  startX: number;
  startY: number;
  lastX: number;
  lastY: number;
  startedAt: number;
  dragging: boolean;
};

/** Clicks close together in time and place count up, as the system's own do: a
 *  pointer event does not carry the count (`detail` is 0). */
const DOUBLE_MS = 500;
const DOUBLE_PX = 5;

const buttonOf = (button: number): ScreenMouseButton | null => {
  if (button === 0) return "left";
  if (button === 1) return "middle";
  if (button === 2) return "right";
  return null;
};

const pictureDelta = (
  dx: number,
  dy: number,
  box: ScreenBox,
  rotated: boolean,
  width: number,
  height: number,
) => {
  if (box.width <= 0 || box.height <= 0) return { dx: 0, dy: 0 };
  if (!rotated) {
    return { dx: (dx * width) / box.width, dy: (dy * height) / box.height };
  }
  return { dx: (dy * width) / box.height, dy: (-dx * height) / box.width };
};

/**
 * The person's hand on the picture. A field nobody sees holds the focus, so that
 * letters made of two keys, the emoji picker and pasting arrive as they do in any
 * field; `inputMode` none keeps the phone's keyboard closed.
 */
/** The bit of a button in `event.buttons`. */
const BUTTON_BIT: Record<ScreenMouseButton, number> = { left: 1, right: 2, middle: 4 };

export function ScreenInput({ input, rotated, width, height, label, autoFocus }: ScreenInputProps) {
  const ref = useRef<HTMLDivElement>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const pressed = useRef<{ button: ScreenMouseButton; point: ScreenPoint; clicks: number } | null>(null);
  const lastDown = useRef<{ button: ScreenMouseButton; x: number; y: number; at: number; clicks: number } | null>(null);
  const touchRef = useRef<TouchState | null>(null);
  const composingRef = useRef(false);
  const asked = useRef(false);

  useEffect(() => {
    if (asked.current) return; // development runs it twice
    asked.current = true;
    if (autoFocus?.()) field.current?.focus({ preventScroll: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once, when it appears: never while somebody types elsewhere
  }, []);

  const boxOf = (): ScreenBox | null => {
    const el = ref.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    return { left: rect.left, top: rect.top, width: rect.width, height: rect.height };
  };

  const pointFor = (clientX: number, clientY: number): ScreenPoint | null => {
    const box = boxOf();
    if (!box) return null;
    const point = pointAt(clientX, clientY, box, rotated);
    if (point) return point;
    const edge = edgeAt(clientX, clientY, box);
    return edge ? pointAt(edge.x, edge.y, box, rotated) : null;
  };

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const box = boxOf();
      if (!box) return;
      const point = pointAt(event.clientX, event.clientY, box, rotated);
      if (!point) return;
      const delta = wheelOf(event);
      if (!delta) return;
      const moved = pictureDelta(delta.dx, delta.dy, box, rotated, width, height);
      if (moved.dx === 0 && moved.dy === 0) return;
      input({ type: "mouse", kind: "wheel", x: point.x, y: point.y, dx: moved.dx, dy: moved.dy });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [input, rotated, width, height]);

  const release = (point?: ScreenPoint | null) => {
    const held = pressed.current;
    if (!held) return;
    pressed.current = null; // no button may stay down in the browser
    const at = point ?? held.point;
    input({ type: "mouse", kind: "up", x: at.x, y: at.y, button: held.button, clicks: held.clicks });
  };

  const onPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault(); // else the press takes the focus away again
    field.current?.focus({ preventScroll: true });
    const el = event.currentTarget;
    try {
      el.setPointerCapture?.(event.pointerId);
    } catch {
      // Pointer capture is best effort.
    }
    if (event.pointerType === "touch") {
      touchRef.current = {
        id: event.pointerId,
        startX: event.clientX,
        startY: event.clientY,
        lastX: event.clientX,
        lastY: event.clientY,
        startedAt: Date.now(),
        dragging: false,
      };
      return;
    }
    if (event.pointerType !== "mouse" && event.pointerType !== "pen") return;
    const button = buttonOf(event.button);
    const point = pointFor(event.clientX, event.clientY);
    if (!button || !point) return;
    const before = lastDown.current;
    const again = before && before.button === button && Date.now() - before.at < DOUBLE_MS && Math.hypot(event.clientX - before.x, event.clientY - before.y) <= DOUBLE_PX;
    const clicks = again ? (before.clicks % 3) + 1 : 1;
    lastDown.current = { button, x: event.clientX, y: event.clientY, at: Date.now(), clicks };
    release();
    pressed.current = { button, point, clicks };
    input({ type: "mouse", kind: "down", x: point.x, y: point.y, button, clicks });
  };

  const onPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType === "touch") {
      const touch = touchRef.current;
      if (!touch || touch.id !== event.pointerId) return;
      const distance = Math.hypot(event.clientX - touch.startX, event.clientY - touch.startY);
      if (!touch.dragging) {
        if (distance < 10) return;
        touch.dragging = true;
        touch.lastX = touch.startX;
        touch.lastY = touch.startY;
      }
      const dx = event.clientX - touch.lastX;
      const dy = event.clientY - touch.lastY;
      touch.lastX = event.clientX;
      touch.lastY = event.clientY;
      if (dx === 0 && dy === 0) return;
      const box = boxOf();
      if (!box) return;
      const point = pointFor(event.clientX, event.clientY);
      if (!point) return;
      const moved = pictureDelta(dx, dy, box, rotated, width, height);
      const wheelDx = -moved.dx;
      const wheelDy = -moved.dy;
      if (wheelDx === 0 && wheelDy === 0) return;
      input({ type: "mouse", kind: "wheel", x: point.x, y: point.y, dx: wheelDx, dy: wheelDy });
      return;
    }
    if (event.pointerType !== "mouse" && event.pointerType !== "pen") return;
    const point = pointFor(event.clientX, event.clientY);
    if (!point) return;
    if (pressed.current) {
      pressed.current.point = point;
      // With a second button down, letting go of the first one is only a move.
      if (!(event.buttons & BUTTON_BIT[pressed.current.button])) release(point);
    }
    input({ type: "mouse", kind: "move", x: point.x, y: point.y });
  };

  const onPointerUp = (event: React.PointerEvent<HTMLDivElement>) => {
    const el = event.currentTarget;
    try {
      el.releasePointerCapture?.(event.pointerId);
    } catch {
      // Pointer capture is best effort.
    }
    if (event.pointerType === "touch") {
      const touch = touchRef.current;
      if (!touch || touch.id !== event.pointerId) return;
      touchRef.current = null;
      const distance = Math.hypot(event.clientX - touch.startX, event.clientY - touch.startY);
      const elapsed = Date.now() - touch.startedAt;
      if (touch.dragging || distance >= 10 || elapsed >= 600) return;
      const down = pointFor(touch.startX, touch.startY);
      const up = pointFor(event.clientX, event.clientY);
      if (!down || !up) return;
      input({ type: "mouse", kind: "down", x: down.x, y: down.y, button: "left", clicks: 1 });
      input({ type: "mouse", kind: "up", x: up.x, y: up.y, button: "left", clicks: 1 });
      return;
    }
    if (event.pointerType !== "mouse" && event.pointerType !== "pen") return;
    release(pointFor(event.clientX, event.clientY)); // comes with the last button; nothing to do if it was pressed elsewhere
  };

  const onPointerCancel = (event: React.PointerEvent<HTMLDivElement>) => {
    if (touchRef.current?.id === event.pointerId) touchRef.current = null;
    if (event.pointerType !== "touch") release();
    try {
      event.currentTarget.releasePointerCapture?.(event.pointerId);
    } catch {
      // Pointer capture is best effort.
    }
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const native = event.nativeEvent;
    const message = keyOf({
      key: event.key,
      ctrlKey: event.ctrlKey,
      metaKey: event.metaKey,
      altKey: event.altKey,
      shiftKey: event.shiftKey,
      isComposing: composingRef.current || native.isComposing,
    });
    if (!message) return;
    event.preventDefault();
    event.stopPropagation();
    input(message);
  };

  const sendText = (text: string) => {
    for (const message of textMessages(text)) input(message);
  };

  const onPaste = (event: React.ClipboardEvent<HTMLTextAreaElement>) => {
    event.preventDefault();
    event.stopPropagation();
    sendText(event.clipboardData?.getData("text/plain") ?? "");
  };

  const onCompositionStart = () => {
    composingRef.current = true;
  };

  const empty = () => {
    if (field.current) field.current.value = "";
  };

  const onCompositionEnd = (event: React.CompositionEvent<HTMLTextAreaElement>) => {
    composingRef.current = false;
    event.stopPropagation();
    sendText(event.data ?? "");
    empty();
  };

  // What came without a key we know: the emoji picker, dictation.
  const onInput = (event: React.FormEvent<HTMLTextAreaElement>) => {
    if (composingRef.current) return;
    const text = event.currentTarget.value;
    empty();
    sendText(text);
  };

  return (
    <div
      ref={ref}
      role="application"
      aria-label={label}
      data-testid="screen-input"
      className="ui-focus-within absolute inset-0 touch-none rounded-[inherit] bg-transparent"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerCancel}
      onContextMenu={(event) => event.preventDefault()}
      onKeyDown={onKeyDown}
    >
      <textarea
        ref={field}
        aria-label={label}
        inputMode="none"
        autoComplete="off"
        autoCorrect="off"
        autoCapitalize="off"
        spellCheck={false}
        rows={1}
        className="pointer-events-none absolute top-1/2 left-1/2 size-px resize-none opacity-0"
        onPaste={onPaste}
        onCompositionStart={onCompositionStart}
        onCompositionEnd={onCompositionEnd}
        onInput={onInput}
      />
    </div>
  );
}
