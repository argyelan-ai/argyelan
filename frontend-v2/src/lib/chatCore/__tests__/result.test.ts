import { describe, expect, it } from "vitest";
import { filesPath, markdownStill, newestResults, pageStill, resultKind, resultsOf } from "../result";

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
