import { describe, expect, it } from "vitest";
import { allResults, newestResults, withListed, type TurnSpan } from "../result";

const at = (s: number) => new Date(Date.UTC(2026, 11, 27, 19, 0, s)).toISOString();
const write = (path: string) => ({ path: `/workspace/files/${path}`, edits: [{ old: "", new: "x" }] as never });
const turn = (key: string, from: number, to: number, files: TurnSpan["files"] = []): TurnSpan => ({ key, start: at(from), end: at(to), files });

describe("results a command made", () => {
  it("a copy joins the turn that made it, next to the file it wrote itself", () => {
    const turns = [turn("t1", 0, 30, [write("wetter.html")]), turn("t2", 40, 50)];
    const listing = [{ path: "wetter.html", modified: at(10) }, { path: "wetter-kopie.html", modified: at(45) }];
    expect(newestResults(withListed(turns, listing))).toEqual(new Map([["t1", "wetter.html"], ["t2", "wetter-kopie.html"]]));
  });

  it("a written file is not counted twice", () => {
    const turns = [turn("t1", 0, 30, [write("a.html")])];
    expect(withListed(turns, [{ path: "a.html", modified: at(20) }])[0].files).toHaveLength(1);
  });

  it("just after a turn's end still its own, never the next turn's before it began", () => {
    const turns = [turn("t1", 0, 30), turn("t2", 31, 50)];
    // 30.5 s: after t1's end, before t2's start.
    const listing = [{ path: "late.png", modified: new Date(Date.parse(at(30)) + 500).toISOString() }];
    expect(newestResults(withListed(turns, listing))).toEqual(new Map([["t1", "late.png"]]));
  });

  it("after a short next turn's end: that turn's, not the one before", () => {
    const ms = (s: number) => new Date(Date.parse(at(0)) + s * 1000).toISOString();
    const turns: TurnSpan[] = [{ key: "t1", start: ms(0), end: ms(30), files: [] }, { key: "t2", start: ms(31), end: ms(31.2), files: [] }];
    expect(newestResults(withListed(turns, [{ path: "late.png", modified: ms(31.5) }]))).toEqual(new Map([["t2", "late.png"]]));
  });

  it("a file changed outside any turn, hidden, or not showable belongs to none", () => {
    const turns = [turn("t1", 0, 30)];
    const listing = [
      { path: "later.html", modified: at(59) },
      { path: ".cache/x.html", modified: at(10) },
      { path: "run.py", modified: at(10) },
      { path: "bad.html", modified: "never" },
    ];
    expect(newestResults(withListed(turns, listing)).size).toBe(0);
  });

  it("every result of the chat, newest first, with its turn's end", () => {
    const turns = [turn("t1", 0, 30, [write("a.html")]), turn("t2", 40, 50)];
    const listing = [{ path: "b.png", modified: at(45) }];
    expect(allResults(turns, listing)).toEqual([{ path: "b.png", at: at(50) }, { path: "a.html", at: at(30) }]);
  });

  it("without a listing, only what the turns wrote", () => {
    expect(allResults([turn("t1", 0, 30, [write("a.html")])], null)).toEqual([{ path: "a.html", at: at(30) }]);
  });
});
