import { expect, it } from "vitest";
import { cleanEvent } from "../clean";

it("a notice keeps plain values only: nothing nested comes through", () => {
  const data = { from: "2026-12-27T15:40:00Z", resumed: true, count: 3, run: { x: 1 }, list: ["a"], none: null, big: Infinity };
  expect(cleanEvent({ kind: "notice", code: "browser_returned", text: "", data })).toMatchObject({ data: { from: "2026-12-27T15:40:00Z", resumed: true, count: 3 } });
  expect(Object.keys((cleanEvent({ kind: "notice", code: "x", text: "", data }) as { data: object }).data)).toEqual(["from", "resumed", "count"]);
  expect(cleanEvent({ kind: "notice", code: "x", text: "", data: ["a"] })).not.toHaveProperty("data");
});
