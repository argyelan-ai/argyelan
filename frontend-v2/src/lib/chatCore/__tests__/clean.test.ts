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
