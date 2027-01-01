import { describe, expect, it } from "vitest";
import { cleanEvent, cleanState } from "../clean";

it("a notice keeps plain values only: nothing nested comes through", () => {
  const data = { from: "2026-12-27T15:40:00Z", resumed: true, count: 3, run: { x: 1 }, list: ["a"], none: null, big: Infinity };
  expect(cleanEvent({ kind: "notice", code: "browser_returned", text: "", data })).toMatchObject({ data: { from: "2026-12-27T15:40:00Z", resumed: true, count: 3 } });
  expect(Object.keys((cleanEvent({ kind: "notice", code: "x", text: "", data }) as { data: object }).data)).toEqual(["from", "resumed", "count"]);
  expect(cleanEvent({ kind: "notice", code: "x", text: "", data: ["a"] })).not.toHaveProperty("data");
});

describe("what fills the context", () => {
  const split = (parts: unknown) => cleanState({ rev: 1, working: "no", context: { used: 100, size: 1000, breakdown: { at: null, parts } } })?.context?.breakdown;

  it("keeps only parts that carry a number above zero", () => {
    expect(split([{ id: "system", tokens: 40 }, { id: "tools" }, { id: "skills", tokens: "9" }, { id: "memory", tokens: 0 }, { tokens: 5 }, null])?.parts).toEqual([{ id: "system", label: null, tokens: 40 }]);
  });

  it("is nothing when no part is left", () => {
    expect(split([{ id: "tools" }])).toBeNull();
    expect(split("many")).toBeNull();
  });
});

describe("devices in the state document and on a tool step", () => {
  it("keeps only well-shaped devices and makes unknown words harmless", () => {
    const state = cleanState({
      rev: 1, working: "no",
      devices: [
        { id: "h", name: "pc", visit: "v", from: null, until: "2027-01-01T00:00:00+00:00", ending: "unsure",
          ask: { visit: "a", wants: "more", why: "w", command: "c", at: "2027-01-01T00:00:00+00:00" } },
        { id: "h2", name: "box", visit: "v2", from: null, until: null, ending: "nonsense", ask: "no" },
        { id: 5, name: "bad" },
        null,
      ],
    });
    expect(state?.devices).toEqual([
      { id: "h", name: "pc", visit: "v", from: null, until: "2027-01-01T00:00:00+00:00", ending: "unsure",
        ask: { visit: "a", wants: "more", why: "w", command: "c", at: "2027-01-01T00:00:00+00:00" } },
      { id: "h2", name: "box", visit: "v2", from: null, until: null, ending: null, ask: null },
    ]);
    expect(cleanState({ rev: 1, working: "no", devices: "junk" })?.devices).toBeUndefined();
    expect(cleanState({ rev: 1, working: "no" })).not.toHaveProperty("devices");
  });

  it("keeps the device slug of a tool step only when it is a text", () => {
    expect(cleanEvent({ kind: "tool", status: "done", device: "pc" })).toMatchObject({ device: "pc" });
    expect(cleanEvent({ kind: "tool", status: "done", device: 7 })).not.toHaveProperty("device");
  });
});
