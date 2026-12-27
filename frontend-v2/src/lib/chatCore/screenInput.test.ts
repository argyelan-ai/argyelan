import { describe, expect, it } from "vitest";
import { parseScreenText } from "./screen";
import { edgeAt, keyOf, pointAt, textMessages, wheelOf } from "./screenInput";

const box = { left: 100, top: 50, width: 200, height: 100 };

describe("pointAt", () => {
  it("maps the four corners without rotation", () => {
    expect(pointAt(100, 50, box, false)).toEqual({ x: 0, y: 0 });
    expect(pointAt(300, 50, box, false)).toEqual({ x: 1, y: 0 });
    expect(pointAt(100, 150, box, false)).toEqual({ x: 0, y: 1 });
    expect(pointAt(300, 150, box, false)).toEqual({ x: 1, y: 1 });
  });

  it("maps the four corners rotated 90 degrees clockwise", () => {
    expect(pointAt(100, 50, box, true)).toEqual({ x: 0, y: 1 });
    expect(pointAt(300, 50, box, true)).toEqual({ x: 0, y: 0 });
    expect(pointAt(100, 150, box, true)).toEqual({ x: 1, y: 1 });
    expect(pointAt(300, 150, box, true)).toEqual({ x: 1, y: 0 });
  });

  it("returns null outside the box and handles zero size", () => {
    expect(pointAt(99, 100, box, false)).toBeNull();
    expect(pointAt(301, 100, box, false)).toBeNull();
    expect(pointAt(200, 49, box, false)).toBeNull();
    expect(pointAt(200, 151, box, false)).toBeNull();
    expect(pointAt(100, 100, { left: 0, top: 0, width: 0, height: 10 }, false)).toBeNull();
  });

  it("clamps to the edge within the box", () => {
    expect(pointAt(100, 50, box, false)).toEqual({ x: 0, y: 0 });
    expect(pointAt(300, 150, box, true)).toEqual({ x: 1, y: 0 });
  });
});

describe("edgeAt", () => {
  it("clamps an outside point to the nearest edge of the box", () => {
    expect(edgeAt(99, 100, box)).toEqual({ x: 100, y: 100 });
    expect(edgeAt(301, 100, box)).toEqual({ x: 300, y: 100 });
    expect(edgeAt(200, 49, box)).toEqual({ x: 200, y: 50 });
    expect(edgeAt(200, 151, box)).toEqual({ x: 200, y: 150 });
    expect(edgeAt(500, 20, box)).toEqual({ x: 300, y: 50 });
  });

  it("returns null for invalid or zero-size boxes", () => {
    expect(edgeAt(Number.NaN, 100, box)).toBeNull();
    expect(edgeAt(200, 100, { left: 0, top: 0, width: 0, height: 10 })).toBeNull();
  });
});

const keyEvent = (key: string, extra: Partial<Parameters<typeof keyOf>[0]> = {}) => ({
  key,
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  shiftKey: false,
  isComposing: false,
  ...extra,
});

describe("keyOf", () => {
  it("a Mac's cmd keys do over there what they do here", () => {
    const cmd = { metaKey: true };
    expect(keyOf(keyEvent("ArrowLeft", cmd))).toEqual({ type: "key", key: "Home", mods: [] });
    expect(keyOf(keyEvent("ArrowDown", { ...cmd, shiftKey: true }))).toEqual({ type: "key", key: "End", mods: ["ctrl", "shift"] });
    expect(keyOf(keyEvent("Enter", cmd))).toEqual({ type: "key", key: "Enter", mods: ["ctrl"] });
    expect(keyOf(keyEvent("Escape", cmd))).toBeNull();
  });

  it("never sends a shortcut that opens the browser's own tools", () => {
    const both = { ctrlKey: true, shiftKey: true };
    for (const key of ["A", "C", "X"]) expect(keyOf(keyEvent(key, both))).toBeNull();
    expect(keyOf(keyEvent("Escape", { shiftKey: true }))).toEqual({ type: "key", key: "Escape", mods: [] });
    expect(keyOf(keyEvent("Delete", both))).toEqual({ type: "key", key: "Delete", mods: ["ctrl"] });
    expect(keyOf(keyEvent("Backspace", { shiftKey: true }))).toEqual({ type: "key", key: "Backspace", mods: [] });
    expect(keyOf(keyEvent("Enter", { shiftKey: true }))).toEqual({ type: "key", key: "Enter", mods: ["shift"] });
  });

  it("sends special keys with ctrl and shift mods", () => {
    expect(keyOf(keyEvent("Enter"))).toEqual({ type: "key", key: "Enter", mods: [] });
    expect(keyOf(keyEvent("ArrowLeft", { shiftKey: true }))).toEqual({
      type: "key",
      key: "ArrowLeft",
      mods: ["shift"],
    });
    expect(keyOf(keyEvent("Tab", { ctrlKey: true, shiftKey: true }))).toEqual({
      type: "key",
      key: "Tab",
      mods: ["ctrl", "shift"],
    });
  });

  it("sends control letters with ctrl or meta", () => {
    expect(keyOf(keyEvent("a", { ctrlKey: true }))).toEqual({ type: "key", key: "a", mods: ["ctrl"] });
    expect(keyOf(keyEvent("c", { metaKey: true }))).toEqual({ type: "key", key: "c", mods: ["ctrl"] });
    expect(keyOf(keyEvent("Z", { ctrlKey: true, shiftKey: true }))).toEqual({ type: "key", key: "z", mods: ["ctrl", "shift"] });
    expect(keyOf(keyEvent("z", { ctrlKey: true }))).toEqual({ type: "key", key: "z", mods: ["ctrl"] });
  });

  it("leaves paste to the paste event", () => {
    expect(keyOf(keyEvent("v", { ctrlKey: true }))).toBeNull();
    expect(keyOf(keyEvent("v", { metaKey: true }))).toBeNull();
    expect(keyOf(keyEvent("v", { ctrlKey: true, shiftKey: true }))).toBeNull();
  });

  it("sends printable characters as text", () => {
    expect(keyOf(keyEvent("a"))).toEqual({ type: "text", text: "a" });
    expect(keyOf(keyEvent("A", { shiftKey: true }))).toEqual({ type: "text", text: "A" });
    expect(keyOf(keyEvent(" "))).toEqual({ type: "text", text: " " });
    expect(keyOf(keyEvent("😀"))).toEqual({ type: "text", text: "😀" });
  });

  it("treats Alt and AltGr characters as text", () => {
    expect(keyOf(keyEvent("é", { altKey: true }))).toEqual({ type: "text", text: "é" });
    expect(keyOf(keyEvent("@", { ctrlKey: true, altKey: true }))).toEqual({ type: "text", text: "@" });
    expect(keyOf(keyEvent("{", { ctrlKey: true, altKey: true }))).toEqual({ type: "text", text: "{" });
  });

  it("ignores composing and unknown keys", () => {
    expect(keyOf(keyEvent("a", { isComposing: true }))).toBeNull();
    expect(keyOf(keyEvent("Enter", { isComposing: true }))).toBeNull();
    expect(keyOf(keyEvent("Dead"))).toBeNull();
    expect(keyOf(keyEvent("Control"))).toBeNull();
    expect(keyOf(keyEvent("b", { ctrlKey: true }))).toBeNull();
    expect(keyOf(keyEvent("b", { metaKey: true }))).toBeNull();
  });
});

describe("textMessages", () => {
  it("returns nothing for empty text", () => {
    expect(textMessages("")).toEqual([]);
  });

  it("normalizes CRLF line ends and keeps short text whole", () => {
    expect(textMessages("one\r\ntwo")).toEqual([{ type: "text", text: "one\ntwo" }]);
  });

  it("splits longer text at 4000 units", () => {
    const text = "a".repeat(4001);
    expect(textMessages(text)).toEqual([
      { type: "text", text: "a".repeat(4000) },
      { type: "text", text: "a" },
    ]);
  });

  it("never splits a surrogate pair at the boundary", () => {
    const long = "a".repeat(3999) + "😀" + "b";
    const messages = textMessages(long);
    expect(messages).toEqual([
      { type: "text", text: "a".repeat(3999) },
      { type: "text", text: "😀b" },
    ]);
    for (const message of messages) {
      expect(message.text).not.toMatch(/[\uD800-\uDBFF]$/);
      expect(message.text).not.toMatch(/^[\uDC00-\uDFFF]/);
      expect(message.text.length).toBeLessThanOrEqual(4000);
    }
  });
});

describe("wheelOf", () => {
  it("scales lines and pages and leaves pixels alone", () => {
    expect(wheelOf({ deltaX: 2, deltaY: -3, deltaMode: 0 })).toEqual({ dx: 2, dy: -3 });
    expect(wheelOf({ deltaX: 0, deltaY: -3, deltaMode: 1 })).toEqual({ dx: 0, dy: -48 });
    expect(wheelOf({ deltaX: 2, deltaY: 1, deltaMode: 2 })).toEqual({ dx: 1600, dy: 800 });
  });

  it("limits both deltas to +-2000 and returns null for zero", () => {
    expect(wheelOf({ deltaX: -5000, deltaY: 9000, deltaMode: 0 })).toEqual({ dx: -2000, dy: 2000 });
    expect(wheelOf({ deltaX: -3, deltaY: 0, deltaMode: 2 })).toEqual({ dx: -2000, dy: 0 });
    expect(wheelOf({ deltaX: 0, deltaY: 0, deltaMode: 0 })).toBeNull();
  });
});

describe("parseScreenText refused", () => {
  it("parses a valid refused message", () => {
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "take", reason: "other_has_control" }))).toEqual({
      type: "refused",
      op: "take",
      reason: "other_has_control",
    });
    for (const reason of ["not_allowed", "no_browser", "cut_unconfirmed", "door_taken", "too_fast", "failed"]) {
      expect(parseScreenText(JSON.stringify({ type: "refused", op: "input", reason }))).toEqual({
        type: "refused",
        op: "input",
        reason,
      });
    }
  });

  it("turns an unknown reason into failed", () => {
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "done", reason: "surprise" }))).toEqual({
      type: "refused",
      op: "done",
      reason: "failed",
    });
  });

  it("drops malformed refused messages", () => {
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "take", reason: "failed", extra: 1 }))).toBeNull();
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "jump", reason: "failed" }))).toBeNull();
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "take", reason: 4 }))).toBeNull();
    expect(parseScreenText(JSON.stringify({ type: "refused", op: "take" }))).toBeNull();
    expect(parseScreenText("{")).toBeNull();
  });
});
