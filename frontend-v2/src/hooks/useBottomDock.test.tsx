import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import ToastRenderer from "@/components/shared/ToastRenderer";
import { ChatUndoToast, dismissUndoToast, showUndoToast } from "@/components/layout/ChatRowMenu";
import { notify } from "@/lib/notify";
import { useNotificationStore } from "@/lib/store";

/** A part of the message field at this place of the 1000 × 800 window. */
function dock(left: number, top: number, width: number, height: number) {
  const el = document.createElement("div");
  el.setAttribute("data-bottom-dock", "");
  el.getBoundingClientRect = () => ({ left, top, width, height, right: left + width, bottom: top + height, x: left, y: top, toJSON: () => ({}) });
  document.body.appendChild(el);
  return el;
}
const undoLayer = () => screen.getByTestId("chat-undo-toast").parentElement!;

beforeEach(() => {
  Object.defineProperty(window, "innerWidth", { configurable: true, value: 1000 });
  Object.defineProperty(window, "innerHeight", { configurable: true, value: 800 });
});
afterEach(() => {
  act(() => { dismissUndoToast(); useNotificationStore.getState().clearNotifications(); });
  document.querySelectorAll("[data-bottom-dock]").forEach((el) => el.remove());
});

describe("a notice leaves the message field free", () => {
  it("the undo stands above the field, over its column, and follows it", async () => {
    const field = dock(300, 700, 600, 100);
    render(<ChatUndoToast />);
    act(() => showUndoToast("Chat deleted", () => {}));
    await waitFor(() => expect(undoLayer()).toHaveStyle({ bottom: "112px", left: "300px", width: "600px" }));
    // The chat was left: another field, and a line with Stop above it.
    field.remove();
    dock(200, 600, 700, 200);
    dock(200, 560, 700, 40);
    await waitFor(() => expect(undoLayer()).toHaveStyle({ bottom: "252px", left: "200px", width: "700px" }));
  });

  it("a hidden field counts for nothing; without one the undo stands at the bottom", async () => {
    dock(0, 0, 0, 0);
    dock(-700, 600, 600, 100);
    dock(300, -90, 600, 80);
    render(<ChatUndoToast />);
    act(() => showUndoToast("Chat deleted", () => {}));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(undoLayer().style.bottom).toBe("");
    expect(undoLayer()).toHaveClass("bottom-4");
  });

  it("the next notice stands right from its first moment, not where the last one stood", async () => {
    const field = dock(300, 700, 600, 100);
    render(<ChatUndoToast />);
    act(() => showUndoToast("Chat deleted", () => {}));
    expect(undoLayer()).toHaveStyle({ bottom: "112px" });
    act(() => dismissUndoToast());
    field.remove();
    act(() => showUndoToast("Chat deleted", () => {}));
    expect(undoLayer().style.bottom).toBe("");
  });

  it("a toast in the corner rises only over a field that reaches into the corner", async () => {
    const field = dock(0, 700, 500, 100);
    render(<ToastRenderer />);
    act(() => notify.error("No luck"));
    const layer = screen.getByRole("status");
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(layer.style.bottom).toBe("");
    field.remove();
    dock(300, 700, 600, 100);
    await waitFor(() => expect(layer).toHaveStyle({ bottom: "112px" }));
  });
});
