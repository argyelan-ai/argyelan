import { afterEach, describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { closeComputer, forgetComputerViews, openComputer, openResult, toggleComputer, useComputerWindow } from "../computerWindow";

afterEach(() => {
  act(() => closeComputer());
  forgetComputerViews();
});

describe("the open computer of a chat", () => {
  it("knows no result until one is opened; the Result tab without one is the screen", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "result"));
    expect(result.current).toEqual({ tab: "screen", result: null });
  });

  it("keeps the result's path while other tabs are chosen in the same chat", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openResult("c", "site/index.html"));
    expect(result.current).toEqual({ tab: "result", result: { path: "site/index.html" } });
    act(() => openComputer("c", "files"));
    expect(result.current).toEqual({ tab: "files", result: { path: "site/index.html" } });
    act(() => openComputer("c", "result"));
    expect(result.current?.tab).toBe("result");
  });

  it("another chat starts without the result; after closing the same chat keeps it", () => {
    const one = renderHook(() => useComputerWindow("c"));
    const two = renderHook(() => useComputerWindow("d"));
    act(() => openResult("c", "a.html"));
    act(() => openComputer("d", "screen"));
    expect(one.result.current).toBeNull();
    expect(two.result.current).toEqual({ tab: "screen", result: null });
    act(() => closeComputer());
    act(() => openComputer("c", "result"));
    expect(one.result.current).toEqual({ tab: "result", result: { path: "a.html" } });
    act(() => openComputer("e", "result"));
    expect(renderHook(() => useComputerWindow("e")).result.current).toEqual({ tab: "screen", result: null });
  });

  it("the same tab again is no new view: nothing is drawn anew", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "screen"));
    const first = result.current;
    act(() => openComputer("c", "screen"));
    expect(result.current).toBe(first);
  });
});

describe("the head's button", () => {
  it("opens the newest result first, else Files, never the screen by itself", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => toggleComputer("c", null));
    expect(result.current).toEqual({ tab: "files", result: null });
    act(() => toggleComputer("c", null));
    expect(result.current).toBeNull();
    forgetComputerViews();
    act(() => toggleComputer("c", "site/index.html"));
    expect(result.current).toEqual({ tab: "result", result: { path: "site/index.html" } });
  });

  it("opens again where this chat was left; another chat has its own", () => {
    const one = renderHook(() => useComputerWindow("c"));
    const two = renderHook(() => useComputerWindow("d"));
    act(() => openResult("c", "a.html"));
    act(() => openComputer("c", "console"));
    act(() => toggleComputer("c", "b.html"));
    expect(one.result.current).toBeNull();
    act(() => toggleComputer("c", "b.html"));
    expect(one.result.current).toEqual({ tab: "console", result: { path: "a.html" } });
    act(() => openComputer("c", "screen"));
    act(() => toggleComputer("d", null));
    expect(one.result.current).toBeNull();
    expect(two.result.current).toEqual({ tab: "files", result: null });
    act(() => toggleComputer("d", null));
    act(() => toggleComputer("c", null));
    expect(one.result.current).toEqual({ tab: "screen", result: { path: "a.html" } });
  });
});

describe("the head's button on a phone stands for the sheet", () => {
  // The Screen tab is no sheet there but a strip above the chat, with its own ×.
  const TABS = ["result", "files", "console"] as const;

  it("the strip is up, the sheet is shut: the button opens the sheet where it was left, and the strip goes", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openResult("c", "a.html"));
    act(() => openComputer("c", "screen"));
    act(() => toggleComputer("c", "a.html", { phone: true }));
    expect(result.current).toEqual({ tab: "result", result: { path: "a.html" } });
    act(() => toggleComputer("c", "a.html", { phone: true }));
    expect(result.current).toBeNull();
  });

  it("all shut, the screen last: the button opens the sheet, never the strip", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "screen"));
    act(() => closeComputer());
    act(() => toggleComputer("c", null, { phone: true }));
    expect(result.current?.tab).toBe("files");
    act(() => closeComputer());
    act(() => openComputer("c", "screen"));
    act(() => closeComputer());
    act(() => toggleComputer("c", "b.html", { phone: true }));
    expect(result.current?.tab).toBe("files"); // Files was the last sheet tab
  });

  it("never seen: newest result, else Files; the strip first changes nothing", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "screen"));
    act(() => toggleComputer("c", "b.html", { phone: true }));
    expect(result.current).toEqual({ tab: "result", result: { path: "b.html" } });
  });

  for (const from of TABS) {
    it(`sheet on ${from}, then the screen, then the button: back on ${from}`, () => {
      const { result } = renderHook(() => useComputerWindow("c"));
      act(() => openResult("c", "a.html"));
      act(() => openComputer("c", from));
      act(() => openComputer("c", "screen"));
      // The newest is another file: the result it showed is kept, not swapped for it.
      act(() => toggleComputer("c", "b.html", { phone: true }));
      expect(result.current).toEqual({ tab: from, result: { path: "a.html" } });
      act(() => toggleComputer("c", "b.html", { phone: true }));
      expect(result.current).toBeNull();
      act(() => toggleComputer("c", "b.html", { phone: true }));
      expect(result.current).toEqual({ tab: from, result: { path: "a.html" } });
    });
  }

  it("a PC keeps its way: the open screen is open, the button shuts it and opens it there again", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "screen"));
    act(() => toggleComputer("c", null));
    expect(result.current).toBeNull();
    act(() => toggleComputer("c", null));
    expect(result.current?.tab).toBe("screen");
  });
});
