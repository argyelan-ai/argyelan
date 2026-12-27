"use client";

import { useLayoutEffect, useState } from "react";

/** Space between a notice and what it stands above (px). */
const GAP = 12;
/** What a notice needs at the top of the window (px): a very tall field never pushes it out. */
const ROOM = 64;

/** Where a notice stands so that it leaves the controls at the bottom free. */
export interface BottomDock {
  /** Distance from the bottom of the window (px). */
  bottom: number;
  /** Their column (px). */
  left: number;
  width: number;
}

const same = (a: BottomDock | null, b: BottomDock | null) =>
  a === b || (!!a && !!b && a.bottom === b.bottom && a.left === b.left && a.width === b.width);

function read(): BottomDock | null {
  let top = Infinity;
  let left = Infinity;
  let right = -Infinity;
  for (const el of document.querySelectorAll("[data-bottom-dock]")) {
    const r = el.getBoundingClientRect();
    // Hidden (the other layout) or outside the window: nothing to keep free.
    if (r.width === 0 || r.height === 0 || r.bottom <= 0 || r.top >= window.innerHeight || r.right <= 0 || r.left >= window.innerWidth) continue;
    top = Math.min(top, r.top);
    left = Math.min(left, r.left);
    right = Math.max(right, r.right);
  }
  if (top === Infinity) return null;
  return { bottom: Math.min(Math.round(window.innerHeight - top) + GAP, window.innerHeight - ROOM), left: Math.round(left), width: Math.round(right - left) };
}

/**
 * The place right above what a page holds at its bottom, or null on a page
 * without it: the message field with the line above it (Stop), the two fixed
 * rows of the phone overview. Each of these carries `data-bottom-dock`. Read on every frame, but only while a
 * notice is up: the field grows with the text, moves with the keyboard, and is
 * another one after a deleted chat was left.
 */
export function useBottomDock(active: boolean): BottomDock | null {
  const [dock, setDock] = useState<BottomDock | null>(null);
  // Before the first paint: a new notice never shows at the last one's place.
  // After the end the place is kept, the notice still fades out there.
  useLayoutEffect(() => {
    if (!active) return;
    let frame = 0;
    const tick = () => {
      const next = read();
      setDock((old) => (same(old, next) ? old : next));
      frame = requestAnimationFrame(tick);
    };
    tick();
    return () => cancelAnimationFrame(frame);
  }, [active]);
  return dock;
}
