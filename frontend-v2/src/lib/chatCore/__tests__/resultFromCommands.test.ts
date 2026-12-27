import { describe, expect, it } from "vitest";
import { allFolderResults, newestResults, withListed, type TurnSpan } from "../result";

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

  it("a running next turn is the boundary: a file changed after it began does not fall to the turn before", () => {
    const ms = (s: number) => new Date(Date.parse(at(0)) + s * 1000).toISOString();
    const turns: TurnSpan[] = [{ key: "t1", start: ms(0), end: ms(30), files: [] }, { key: "t2", start: ms(30.014), end: null, files: [], running: true }];
    expect(newestResults(withListed(turns, [{ path: "x.png", modified: ms(30.5) }])).size).toBe(0);
    expect(newestResults(withListed(turns, [{ path: "late.png", modified: ms(30.005) }]))).toEqual(new Map([["t1", "late.png"]]));
  });

  it("every showable, not hidden file of the folder, newest first, with its own time", () => {
    const listing = [
      { path: "old.html", modified: at(10) },
      { path: "same-b.html", modified: at(20) },
      { path: "same-a.html", modified: at(20) },
      { path: ".cache/seen.html", modified: at(30) },
      { path: "run.py", modified: at(40) },
      { path: "bad.html", modified: "never" },
    ];
    expect(allFolderResults(listing)).toEqual([
      { path: "same-a.html", at: at(20) },
      { path: "same-b.html", at: at(20) },
      { path: "old.html", at: at(10) },
    ]);
    expect(allFolderResults(null)).toEqual([]);
  });
});

describe("names that tell results apart", () => {
  it("a name that occurs once stays the name; twice, the shortest path that tells them apart", async () => {
    const { shortNames } = await import("../result");
    const names = shortNames(["a/index.html", "b/index.html", "x/a/page.html", "y/a/page.html", "chart.png"]);
    expect(names.get("a/index.html")).toBe("a/index.html");
    expect(names.get("b/index.html")).toBe("b/index.html");
    expect(names.get("x/a/page.html")).toBe("x/a/page.html");
    expect(names.get("y/a/page.html")).toBe("y/a/page.html");
    expect(names.get("chart.png")).toBe("chart.png");
  });

  it("only as deep as needed", async () => {
    const { shortNames } = await import("../result");
    const names = shortNames(["site/a/index.html", "site/b/index.html", "index.html"]);
    expect([...names.values()]).toEqual(["a/index.html", "b/index.html", "index.html"]);
  });
});

describe("a steered turn that ended without a further step", () => {
  it("a file made after the steering message still belongs to the turn", async () => {
    const { buildTimeline } = await import("../timeline");
    const { EMPTY, reduce } = await import("../store");
    const { FakeServer, state, turn: turnEv, stamp } = await import("./fakeServer");
    const { turnSpans } = await import("../result");
    const server = new FakeServer();
    server.write("turn:t", turnEv("ended", { message: "m1", ended_at: stamp(40) }), { turn: "t", ts: stamp(1) });
    server.write("msg:m1", { kind: "message", role: "user", origin: "operator", record: "mc", text: "Run it", message: "m1" } as never, { turn: "t", ts: stamp(1) });
    server.write("c1", { kind: "tool", name: "bash", tool_kind: "execute", status: "done", title: "$ python make.py" } as never, { turn: "t", ts: stamp(2) });
    server.write("msg:m2", { kind: "message", role: "user", origin: "operator", record: "mc", text: "Also a chart", message: "m2", steered: true } as never, { turn: "t", ts: stamp(10) });
    server.say(state(server.nextRev));
    const items = buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items;
    const owned = newestResults(withListed(turnSpans(items), [{ path: "chart.png", modified: stamp(30) }]));
    expect([...owned.values()]).toEqual(["chart.png"]);
  });
});
