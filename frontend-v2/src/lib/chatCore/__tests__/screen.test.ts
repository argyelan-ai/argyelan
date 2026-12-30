import { describe, expect, it } from "vitest";
import { fullscreenLayout, parseFrame, parseScreenText, screenWsUrl } from "../screen";

const state = (more: Record<string, unknown> = {}) => ({
  type: "state",
  screen: "live",
  reason: null,
  width: 1280,
  height: 720,
  page: { url: "https://example.com/a", title: "Example" },
  control: "agent",
  ...more,
});

const pointer = (more: Record<string, unknown> = {}) => ({
  type: "pointer",
  x: 0.5,
  y: 1,
  click: false,
  ...more,
});

const frame = (n: number, bytes: number[]) => {
  const buf = new ArrayBuffer(4 + bytes.length);
  new DataView(buf).setUint32(0, n, false);
  new Uint8Array(buf, 4).set(bytes);
  return buf;
};

describe("parseScreenText", () => {
  it("accepts a state message and a pointer message", () => {
    expect(parseScreenText(JSON.stringify(state()))).toEqual(state());
    expect(parseScreenText(JSON.stringify(pointer()))).toEqual(pointer());
  });

  it("hears that the agent was cut off in its work; anything but `true` says nothing", () => {
    expect(parseScreenText(JSON.stringify(state({ control: "you", interrupted: true })))).toEqual(state({ control: "you", interrupted: true }));
    for (const interrupted of [false, null, "yes"]) expect(parseScreenText(JSON.stringify(state({ interrupted })))).toEqual(state());
  });

  it("accepts null page and null reason and every screen and control value", () => {
    for (const screen of ["off", "starting", "live", "failed"]) {
      expect(parseScreenText(JSON.stringify(state({ screen, page: null, reason: null })))?.type).toBe("state");
    }
    for (const control of ["agent", "you", "other"]) {
      expect(parseScreenText(JSON.stringify(state({ control })))?.type).toBe("state");
    }
  });

  it("accepts null width and height when there is no picture", () => {
    expect(parseScreenText(JSON.stringify(state({ screen: "off", width: null, height: null, page: null })))).toEqual(
      state({ screen: "off", width: null, height: null, page: null }),
    );
    expect(parseScreenText(JSON.stringify(state({ width: null })))?.type).toBe("state");
    expect(parseScreenText(JSON.stringify(state({ height: null })))?.type).toBe("state");
  });

  it("rejects invalid JSON, non-objects and unknown types", () => {
    expect(parseScreenText("{")).toBeNull();
    expect(parseScreenText("null")).toBeNull();
    expect(parseScreenText("[]")).toBeNull();
    expect(parseScreenText(JSON.stringify({ type: "other" }))).toBeNull();
  });

  it("rejects each wrong state field", () => {
    const cases: Record<string, unknown>[] = [
      { ...state(), screen: "unknown" },
      { ...state(), screen: 1 },
      { ...state(), reason: 2 },
      { ...state(), width: "1280" },
      { ...state(), width: 0 },
      { ...state(), width: -1 },
      { ...state(), width: false },
      { ...state(), height: "720" },
      { ...state(), height: 0 },
      { ...state(), height: -1 },
      { ...state(), height: false },
      { ...state(), control: "nobody" },
      { ...state(), page: { url: 1, title: "x" } },
      { ...state(), page: { url: "https://example.com", title: 2 } },
      { ...state(), page: [] },
      { ...state(), extra: true },
    ];
    for (const bad of cases) expect(parseScreenText(JSON.stringify(bad))).toBeNull();
    const missing = state();
    delete (missing as Record<string, unknown>).height;
    expect(parseScreenText(JSON.stringify(missing))).toBeNull();
  });

  it("rejects each wrong pointer field and out-of-range coordinates", () => {
    const cases: Record<string, unknown>[] = [
      { ...pointer(), x: "0.5" },
      { ...pointer(), y: null },
      { ...pointer(), x: -0.01 },
      { ...pointer(), x: 1.01 },
      { ...pointer(), y: -1 },
      { ...pointer(), y: 1.1 },
      { ...pointer(), click: "false" },
      { ...pointer(), extra: 1 },
    ];
    for (const bad of cases) expect(parseScreenText(JSON.stringify(bad))).toBeNull();
    expect(parseScreenText(JSON.stringify(pointer({ x: 0, y: 0 })))).toEqual(pointer({ x: 0, y: 0 }));
    expect(parseScreenText(JSON.stringify(pointer({ x: 1, y: 1 })))).toEqual(pointer({ x: 1, y: 1 }));
  });
});

describe("parseFrame", () => {
  it("reads the big-endian number and the JPEG blob", () => {
    const parsed = parseFrame(frame(0x01020304, [0xff, 0xd8, 0xff, 0xe0, 0x00]));
    expect(parsed?.n).toBe(0x01020304);
    expect(parsed?.jpeg.type).toBe("image/jpeg");
    expect(parsed?.jpeg.size).toBe(5);
  });

  it("rejects a truncated frame and a payload that is not a JPEG", () => {
    expect(parseFrame(new ArrayBuffer(0))).toBeNull();
    expect(parseFrame(frame(1, [0xff]))).toBeNull();
    expect(parseFrame(frame(1, []))).toBeNull();
    expect(parseFrame(frame(1, [0x89, 0x50, 0x4e, 0x47]))).toBeNull();
  });
});

describe("screenWsUrl", () => {
  it("encodes the chat and the ticket", () => {
    expect(screenWsUrl("chat/1", "t/1+x")).toBe("/api/v1/chat-record/chats/chat%2F1/computer/screen?ticket=t%2F1%2Bx");
  });
});

describe("fullscreenLayout", () => {
  it("never turns the picture on a monitor, however upright the window is", () => {
    expect(fullscreenLayout(1040, 1300, 1280, 800, false)).toEqual({ rotated: false, width: 1040, height: 650 });
  });
  it("rotates a wide picture in an upright window so it uses the long side", () => {
    expect(fullscreenLayout(390, 844, 1280, 800, true)).toEqual({ rotated: true, width: 390, height: 624 });
  });

  it("does not rotate in a landscape window", () => {
    expect(fullscreenLayout(1280, 800, 1280, 800, true)).toEqual({ rotated: false, width: 1280, height: 800 });
    expect(fullscreenLayout(844, 390, 1280, 800, true)).toEqual({ rotated: false, width: 624, height: 390 });
  });

  it("does not rotate a tall or square picture in an upright window", () => {
    expect(fullscreenLayout(390, 844, 800, 1280, true)).toEqual({ rotated: false, width: 390, height: 624 });
    expect(fullscreenLayout(390, 844, 800, 800, true)).toEqual({ rotated: false, width: 390, height: 390 });
  });

  it("does not rotate when the window is not taller than wide", () => {
    expect(fullscreenLayout(800, 800, 1280, 800, true)).toEqual({ rotated: false, width: 800, height: 500 });
  });

  it("returns null for unusable numbers", () => {
    expect(fullscreenLayout(0, 844, 1280, 800, true)).toBeNull();
    expect(fullscreenLayout(390, 844, 0, 800, true)).toBeNull();
    expect(fullscreenLayout(390, 844, Number.NaN, 800, true)).toBeNull();
  });
});
