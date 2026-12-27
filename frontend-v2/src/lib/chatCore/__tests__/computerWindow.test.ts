import { afterEach, describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { closeComputer, openComputer, openResult, useComputerWindow } from "../computerWindow";

afterEach(() => act(() => closeComputer()));

describe("the open computer of a chat", () => {
  it("knows no result until one is opened; the Result tab without one is the screen", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "result"));
    expect(result.current).toEqual({ tab: "screen", result: null });
  });

  it("keeps the result's path while other tabs are chosen in the same chat", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openResult("c", "/workspace/files/site/index.html"));
    expect(result.current).toEqual({ tab: "result", result: { path: "/workspace/files/site/index.html" } });
    act(() => openComputer("c", "files"));
    expect(result.current).toEqual({ tab: "files", result: { path: "/workspace/files/site/index.html" } });
    act(() => openComputer("c", "result"));
    expect(result.current?.tab).toBe("result");
  });

  it("another chat starts without the result; closing forgets it", () => {
    const one = renderHook(() => useComputerWindow("c"));
    const two = renderHook(() => useComputerWindow("d"));
    act(() => openResult("c", "/workspace/files/a.html"));
    act(() => openComputer("d", "screen"));
    expect(one.result.current).toBeNull();
    expect(two.result.current).toEqual({ tab: "screen", result: null });
    act(() => closeComputer());
    act(() => openComputer("c", "result"));
    expect(one.result.current).toEqual({ tab: "screen", result: null });
  });

  it("the same tab again is no new view: nothing is drawn anew", () => {
    const { result } = renderHook(() => useComputerWindow("c"));
    act(() => openComputer("c", "screen"));
    const first = result.current;
    act(() => openComputer("c", "screen"));
    expect(result.current).toBe(first);
  });
});
