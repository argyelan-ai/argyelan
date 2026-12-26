import { describe, expect, it } from "vitest";
import { commandsOf } from "./console";
import { terminalText, testSummary, type Step } from "./steps";
import type { TimelineItem } from "./timeline";

const step = (key: string, extra: Partial<Step> = {}): Step => ({
  key,
  kind: "command",
  status: "done",
  began: null,
  object: `echo ${key}`,
  ...extra,
});

const turn = (steps: Step[]): TimelineItem =>
  ({
    type: "turn",
    key: `turn:${steps.map((s) => s.key).join(",")}`,
    at: { ts: null, seq: 0 },
    turn: null,
    turnId: null,
    steps,
    waiting: [],
    answers: [],
    files: [],
  }) as TimelineItem;

describe("commandsOf", () => {
  it("keeps commands in the order they ran, oldest first", () => {
    const items = [turn([step("a"), step("b")]), turn([step("c")])];
    expect(commandsOf(items).commands.map((c) => c.key)).toEqual(["a", "b", "c"]);
  });

  it("keeps only commands", () => {
    const items = [
      turn([
        { key: "think", kind: "think", status: "done", began: null, text: "hmm" },
        step("cmd"),
        { key: "read", kind: "read", status: "done", began: null, object: "file.ts" },
        { key: "note", kind: "note", status: "done", began: null, note: { kind: "notice", code: "x", text: "note" } },
      ]),
    ];
    expect(commandsOf(items).commands.map((c) => c.key)).toEqual(["cmd"]);
  });

  it("keeps the last 200 and says when more were cut", () => {
    const all = Array.from({ length: 205 }, (_, i) => step(`c${i}`));
    const result = commandsOf([turn(all)]);
    expect(result.cut).toBe(true);
    expect(result.commands).toHaveLength(200);
    expect(result.commands[0].key).toBe("c5");
    expect(result.commands.at(-1)?.key).toBe("c204");
    const exact = commandsOf([turn(all.slice(0, 200))]);
    expect(exact.cut).toBe(false);
    expect(exact.commands).toHaveLength(200);
  });

  it("removes colour codes and other control sequences", () => {
    const result = commandsOf([
      turn([step("c", { output: "\u001b[31mred\u001b[0m \u001b]0;title\u0007done\u001b[2K" })]),
    ]);
    expect(result.commands[0].output).toBe("red done");
    expect(terminalText("\u001b[1;32mok\u001b[0m")).toBe("ok");
    expect(testSummary("\u001b[31m1 passed in 0.10s\u001b[0m")).toEqual({ passed: 1, total: 1 });
  });

  it("shows only the last state of a line rewritten with a carriage return", () => {
    const result = commandsOf([
      turn([step("c", { output: "10%\r50%\r100%\r\nnext\rlast" })]),
    ]);
    expect(result.commands[0].output).toBe("100%\nlast");
  });

  it("leaves unknown fields out", () => {
    const result = commandsOf([turn([step("c")])]);
    expect(result.commands[0]).toEqual({ key: "c", command: "echo c", status: "done" });
    expect("output" in result.commands[0]).toBe(false);
    expect("exitCode" in result.commands[0]).toBe(false);
    expect("began" in result.commands[0]).toBe(false);
    expect("ended" in result.commands[0]).toBe(false);
  });

  it("keeps recorded fields as they are", () => {
    const result = commandsOf([
      turn([step("c", { status: "failed", exitCode: 2, began: "2026-01-01T00:00:00Z", ended: "2026-01-01T00:00:01Z", output: "bad" })]),
    ]);
    expect(result.commands[0]).toEqual({
      key: "c",
      command: "echo c",
      status: "failed",
      exitCode: 2,
      began: "2026-01-01T00:00:00Z",
      ended: "2026-01-01T00:00:01Z",
      output: "bad",
    });
  });
});
