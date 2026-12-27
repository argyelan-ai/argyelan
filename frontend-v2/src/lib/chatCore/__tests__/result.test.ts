import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { lineDiff } from "../lineDiff";
import { toolStep } from "../steps";
import { EMPTY, reduce } from "../store";
import { buildTimeline, type TurnItem } from "../timeline";
import type { EntryEvent, ToolEvent } from "../types";
import { FakeServer, turn } from "./fakeServer";
import { filesPath, markdownStill, newestResult, newestResults, pageMayAsk, pageStill, resultKind, resultsOf } from "../result";

const f = (path: string) => ({ path, edits: [] });

describe("what a turn made in the files folder", () => {
  it("takes only showable files below /workspace/files", () => {
    expect(filesPath("/workspace/files/site/index.html")).toBe("site/index.html");
    for (const bad of ["/workspace/src/a.html", "/workspace/files/", "/workspace/files/../x.html", "/workspace/files/.env", "/workspace/files/a/.git/x", "/workspace/files//a.html", "/workspace/filesX/a.html", "files/a.html", "/workspace/files/a\nb.html", "/workspace/files/a\\b.html"])
      expect(filesPath(bad), bad).toBeNull();
    expect(resultKind("a.HTML")).toBe("html");
    expect(resultKind("style.css")).toBeNull();
    expect(resultKind("Makefile")).toBeNull();
  });

  it("puts the page first, index.html before other pages, then pictures, PDF, text", () => {
    const files = ["notes.md", "a.pdf", "chart.png", "about.html", "index.html", "logo.svg", "data.csv", "style.css"].map((n) => f(`/workspace/files/${n}`));
    expect(resultsOf(files)).toEqual(["index.html", "about.html", "chart.png", "a.pdf", "notes.md", "logo.svg", "data.csv"]);
  });

  it("shows each file only under the newest turn that wrote it", () => {
    const got = newestResults([
      { key: "t1", files: [f("/workspace/files/w/index.html"), f("/workspace/files/w/old.md")] },
      { key: "t2", files: [f("/workspace/src/x.ts")] },
      { key: "t3", files: [f("/workspace/files/w/index.html"), f("/workspace/files/w/pic.png")] },
    ]);
    expect([...got]).toEqual([
      ["t1", "w/old.md"],
      ["t3", "w/index.html\nw/pic.png"],
    ]);
  });
});

describe("the still of a page", () => {
  it("reads title, heading and the line after it without running or loading anything", () => {
    (window as unknown as { ran?: boolean }).ran = false;
    const still = pageStill(`<!doctype html><title>Weather</title><p>Zurich</p><h1>13° on Thursday</h1><p>Dry until Friday.</p>
      <script>window.ran = true</script><img src="x" onerror="window.ran = true"><svg><use href="#a"/></svg>`);
    expect(still).toEqual({ title: "Weather", heading: "13° on Thursday", text: "Dry until Friday." });
    expect((window as unknown as { ran?: boolean }).ran).toBe(false);
  });

  it("cuts long words and lives with a page without any", () => {
    expect(pageStill(`<h1>${"a".repeat(200)}</h1>`).heading).toHaveLength(80);
    expect(pageStill("")).toEqual({ title: null, heading: null, text: null });
  });

  it("reads a Markdown text's first heading and line", () => {
    expect(markdownStill("# Sources\n\n---\nMeteo, rounded.\n- a")).toEqual({ title: null, heading: "Sources", text: "Meteo, rounded." });
  });
});

/** Runs events of one turn through the store and gives what the turn changed. */
const changed = (...events: EntryEvent[]) => {
  const server = new FakeServer();
  server.write("turn:t", turn("ended"), { turn: "t" });
  events.forEach((event, i) => server.write(`s${i}`, event, { turn: "t" }));
  const item = buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items.find((i): i is TurnItem => i.type === "turn");
  return item!.files;
};
const wrote = (more: object): EntryEvent => ({ kind: "tool", name: "write", tool_kind: "edit", status: "done", ...more }) as EntryEvent;

describe("a file the agent wrote whole", () => {
  // Recorded from the harness, not made up: a write has a path and a text, never a diff.
  const file = join(__dirname, "../__fixtures__/recorded/31-what-tools-say-about-themselves.json");
  const recorded = (JSON.parse(readFileSync(file, "utf8")) as { frames: { entry?: { event: EntryEvent & { name?: string; status?: string; diffs?: unknown } } }[] }).frames
    .flatMap((f) => (f.entry?.event.name === "write" && f.entry.event.status === "done" ? [f.entry.event] : []));

  it("counts as changed in a real recording, although it carries no diff", () => {
    expect(recorded.length).toBeGreaterThan(0);
    expect(recorded.every((e) => !e.diffs)).toBe(true);
    const files = changed(recorded.at(-1)!);
    expect(files.map((f) => f.path)).toEqual(["<cwd>/new.txt"]);
    expect(files[0].edits[0].newText).toBeTruthy();
  });

  it("is a result when it lies in the files folder", () => {
    const path = "/workspace/files/weather.html";
    expect(resultsOf(changed(wrote({ locations: [path], input: { path, content: "<h1>Weather</h1>" } })))).toEqual(["weather.html"]);
    expect(resultsOf(changed(wrote({ locations: [], input: { path, content: "<h1>Weather</h1>" } })))).toEqual(["weather.html"]);
  });

  it("is none when it failed, is no file, or says nothing of its text", () => {
    const path = "/workspace/files/weather.html";
    expect(changed(wrote({ status: "failed", locations: [path], input: { path, content: "x" } }))).toEqual([]);
    expect(changed(wrote({ locations: [], input: { path: "proc://preview", content: "" } }))).toEqual([]);
    expect(changed(wrote({ locations: [path], input: { path, old_string: "a", new_string: "b" } }))).toEqual([]);
    expect(changed(wrote({ tool_kind: "read", locations: [path], input: { path, content: "x" } }))).toEqual([]);
  });

  it("keeps the diff where there is one", () => {
    const path = "/workspace/files/a.html";
    const files = changed(wrote({ locations: [path], input: { path, content: "whole" }, diffs: [{ path, oldText: "a", newText: "b" }] }));
    expect(files[0].edits).toMatchObject([{ oldText: "a", newText: "b" }]);
  });

  it("shows no added lines while it runs or after it failed", () => {
    const path = "/workspace/files/a.html";
    for (const status of ["running", "failed"] as const) {
      expect(toolStep("k", wrote({ status, locations: [path], input: { path, content: "x" } }) as ToolEvent, true, false).diffs).toBeUndefined();
    }
  });

  it("counts every line of a long file without comparing it", () => {
    const newText = Array.from({ length: 5000 }, (_, i) => `line ${i}`).join("\n");
    const whole = lineDiff({ path: "a", oldText: null, newText })!;
    expect(whole).toMatchObject({ additions: 5000, deletions: 0, truncated: true });
    expect(whole.lines).toHaveLength(401);
    expect(lineDiff({ path: "a", oldText: null, newText: "one\ntwo\n" })).toMatchObject({ additions: 2, truncated: false });
    expect(lineDiff({ path: "a", oldText: null, newText: "" })).toBeNull();
    // Fast enough to do for every written file while drawing: the comparison took over 100 ms each.
    const began = performance.now();
    for (let i = 0; i < 20; i++) lineDiff({ path: "a", oldText: null, newText });
    expect(performance.now() - began).toBeLessThan(400);
  });
});

describe("pageMayAsk: whether a page could ask for a password", () => {
  it("no for words and pictures, yes for a field, a form or an editable spot", () => {
    expect(pageMayAsk("<!doctype html><title>W</title><style>h1{}</style><h1>13°</h1><p>Dry.</p><img src='a.png'><a href='#top'>up</a>")).toBe(false);
    expect(pageMayAsk("<form><button>Go</button></form>")).toBe(true);
    expect(pageMayAsk("<input type='password'>")).toBe(true);
    expect(pageMayAsk("<input type='hidden'><p>x</p>")).toBe(false);
    expect(pageMayAsk("<textarea></textarea>")).toBe(true);
    expect(pageMayAsk("<div contenteditable>x</div>")).toBe(true);
  });

  it("yes when nobody can tell: a script, a handler, a frame, a link away, a refresh", () => {
    expect(pageMayAsk("<p>x</p><script src='app.js'></script>")).toBe(true);
    expect(pageMayAsk("<img src='x' onerror='1'>")).toBe(true);
    expect(pageMayAsk("<iframe src='a.html'></iframe>")).toBe(true);
    expect(pageMayAsk("<a href='login.html'>in</a>")).toBe(true);
    expect(pageMayAsk("<a href='javascript:void 0'>in</a>")).toBe(true);
    expect(pageMayAsk("<meta http-equiv='refresh' content='0;url=x'>")).toBe(true);
  });

  // Each of these hides a field or a way away from a look at the parsed page.
  it("yes for a field in a declarative shadow root (the parser does not attach it)", () => {
    expect(pageMayAsk('<div><template shadowrootmode="open"><input type="password"></template></div>')).toBe(true);
  });
  it("yes for a link of an image map", () => {
    expect(pageMayAsk('<img src="m.png" usemap="#m"><map name="m"><area href="login.html"></map>')).toBe(true);
  });
  it("yes for an SVG link", () => {
    expect(pageMayAsk('<svg><a xlink:href="login.html"><text>Go</text></a></svg>')).toBe(true);
  });
  it("yes for a base that sends even a # link away", () => {
    expect(pageMayAsk('<base href="https://example.org/"><a href="#">c</a>')).toBe(true);
  });
  it("still no for its own style sheet and an in-page link", () => {
    expect(pageMayAsk('<link rel="stylesheet" href="style.css"><h1>Hi</h1><a href="#top">up</a><svg><use href="#a"/></svg>')).toBe(false);
  });

  it("yes when the page cannot be read at all", () => {
    const real = globalThis.DOMParser;
    try {
      globalThis.DOMParser = class {
        parseFromString(): Document {
          throw new Error("broken");
        }
      } as unknown as typeof DOMParser;
      expect(pageMayAsk("<p>x</p>")).toBe(true);
    } finally {
      globalThis.DOMParser = real;
    }
  });
});

describe("newestResult: what the head's button opens first", () => {
  it("the main file of the newest turn that made one", () => {
    expect(newestResult([])).toBeNull();
    expect(newestResult([{ files: [f("/workspace/files/a/index.html")] }, { files: [f("/workspace/src/x.ts")] }])).toBe("a/index.html");
    expect(newestResult([{ files: [f("/workspace/files/a/index.html")] }, { files: [f("/workspace/files/b.md"), f("/workspace/files/b.html")] }])).toBe("b.html");
  });
});
