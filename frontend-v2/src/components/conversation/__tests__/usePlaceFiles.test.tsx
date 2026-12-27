import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { usePlaceFiles } from "../usePlaceFiles";

const answers = vi.hoisted(() => new Map<string, { resolve: (v: unknown) => void; reject: (e: unknown) => void }>());
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  listPlaceFiles: (chat: string) => new Promise((resolve, reject) => answers.set(chat, { resolve, reject })),
}));
const one = (path: string) => ({ files: [{ path, size: 1, modified: "2026-01-01T00:00:00Z" }], truncated: false });

beforeEach(() => answers.clear());

describe("the files of a chat's folder", () => {
  it("another chat never shows the list of the one before, neither while it loads nor when it fails", async () => {
    const seen: (string | null)[] = [];
    const { result, rerender } = renderHook(({ chat }) => {
      const state = usePlaceFiles(chat, true);
      seen.push(`${chat}:${state.list?.files[0]?.path ?? "-"}`);
      return state;
    }, { initialProps: { chat: "a" } });
    await act(async () => answers.get("a")!.resolve(one("a.html")));
    await waitFor(() => expect(result.current.list?.files[0].path).toBe("a.html"));
    rerender({ chat: "b" });
    expect(result.current).toMatchObject({ status: "loading", list: null });
    await act(async () => answers.get("b")!.reject(new Error("network")));
    expect(result.current).toMatchObject({ status: "failed", list: null, last: null });
    expect(seen).not.toContain("b:a.html");
  });

  it("the same chat keeps its list while it is read again", async () => {
    const { result } = renderHook(() => usePlaceFiles("a", true));
    await act(async () => answers.get("a")!.resolve(one("a.html")));
    act(() => result.current.reload());
    expect(result.current).toMatchObject({ status: "ready" });
    expect(result.current.list?.files[0].path).toBe("a.html");
    await act(async () => answers.get("a")!.reject(new Error("network")));
    expect(result.current).toMatchObject({ status: "failed", list: null });
    expect(result.current.last?.files[0].path).toBe("a.html");
  });
});
