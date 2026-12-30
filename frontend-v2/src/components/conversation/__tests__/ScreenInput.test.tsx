import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ScreenInput } from "../ScreenInput";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const rect = (left: number, top: number, width: number, height: number) =>
  ({
    left,
    top,
    width,
    height,
    right: left + width,
    bottom: top + height,
    x: left,
    y: top,
    toJSON: () => ({}),
  }) as DOMRect;

const pointer = (
  type: string,
  options: {
    clientX: number;
    clientY: number;
    pointerType?: string;
    pointerId?: number;
    button?: number;
    buttons?: number;
    detail?: number;
  },
) => {
  const event = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX: options.clientX,
    clientY: options.clientY,
    button: options.button ?? 0,
    buttons: options.buttons ?? 0,
    detail: options.detail ?? 1,
  });
  Object.defineProperty(event, "pointerType", { value: options.pointerType ?? "mouse" });
  Object.defineProperty(event, "pointerId", { value: options.pointerId ?? 1 });
  return event;
};

const setup = (props: Partial<Parameters<typeof ScreenInput>[0]> = {}) => {
  const input = vi.fn();
  render(
    <ScreenInput input={input} rotated={false} width={200} height={100} label="Remote screen" {...props} />,
  );
  const el = screen.getByTestId("screen-input");
  vi.spyOn(el, "getBoundingClientRect").mockReturnValue(rect(100, 50, 200, 100));
  el.setPointerCapture = vi.fn();
  el.releasePointerCapture = vi.fn();
  return { input, el };
};

describe("ScreenInput", () => {
  it("is a transparent layer with one unseen field that keeps the phone's keyboard closed", () => {
    const { el } = setup();
    expect(el).toHaveClass("absolute", "inset-0", "touch-none");
    const field = screen.getByRole("textbox", { name: "Remote screen" });
    expect(el).toContainElement(field);
    expect(field).toHaveAttribute("inputmode", "none");
  });

  it("counts clicks itself, as a pointer event does not carry the number", () => {
    const { input, el } = setup();
    const press = (clientX: number, button = 0) => {
      fireEvent(el, pointer("pointerdown", { clientX, clientY: 75, button, detail: 0 }));
      fireEvent(el, pointer("pointerup", { clientX, clientY: 75, button, detail: 0 }));
      return input.mock.calls.slice(-2).map(([m]) => m.clicks);
    };
    expect(press(150)).toEqual([1, 1]);
    expect(press(151)).toEqual([2, 2]);
    expect(press(151)).toEqual([3, 3]);
    expect(press(200)).toEqual([1, 1]);
    expect(press(200, 2)).toEqual([1, 1]);
  });

  it("lets go of a held button when the system takes the pointer away", () => {
    const { input, el } = setup();
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75 }));
    fireEvent(el, pointer("pointermove", { clientX: 200, clientY: 100, buttons: 1 }));
    expect(input).toHaveBeenLastCalledWith(expect.objectContaining({ kind: "move" }));
    fireEvent(el, pointer("pointercancel", { clientX: 0, clientY: 0 }));
    expect(input).toHaveBeenLastCalledWith({ type: "mouse", kind: "up", x: 0.5, y: 0.5, button: "left", clicks: 1 });
  });

  it("lets go of the first button when a second one is down: the browser says so with a move only", () => {
    const { input, el } = setup();
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75, button: 0, buttons: 1 }));
    fireEvent(el, pointer("pointermove", { clientX: 150, clientY: 75, button: 2, buttons: 3 }));
    fireEvent(el, pointer("pointermove", { clientX: 150, clientY: 75, button: 0, buttons: 2 }));
    fireEvent(el, pointer("pointerup", { clientX: 150, clientY: 75, button: 2, buttons: 0 }));
    const kinds = input.mock.calls.map(([m]) => m).filter((m) => m.kind !== "move").map((m) => `${m.kind} ${m.button}`);
    expect(kinds).toEqual(["down left", "up left"]);
  });

  it("sends an outside release at the nearest edge and suppresses the context menu", () => {
    const { input, el } = setup();
    fireEvent(el, pointer("pointerup", { clientX: 150, clientY: 75 }));
    expect(input).not.toHaveBeenCalled(); // pressed somewhere else: nothing to let go
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75 }));
    fireEvent(el, pointer("pointerup", { clientX: 500, clientY: 20, button: 0, detail: 1 }));
    expect(input).toHaveBeenLastCalledWith({
      type: "mouse",
      kind: "up",
      x: 1,
      y: 0,
      button: "left",
      clicks: 1,
    });
    expect(fireEvent.contextMenu(el)).toBe(false);
  });

  it("handles wheel without passive listeners", () => {
    const { input, el } = setup();
    const event = new WheelEvent("wheel", {
      bubbles: true,
      cancelable: true,
      clientX: 200,
      clientY: 100,
      deltaX: 10,
      deltaY: 20,
      deltaMode: 0,
    });
    el.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    expect(input).toHaveBeenLastCalledWith({
      type: "mouse",
      kind: "wheel",
      x: 0.5,
      y: 0.5,
      dx: 10,
      dy: 20,
    });
  });

  it("maps wheel deltas in picture pixels when rotated", () => {
    const { input, el } = setup({ rotated: true });
    vi.spyOn(el, "getBoundingClientRect").mockReturnValue(rect(100, 0, 100, 200));
    const event = new WheelEvent("wheel", {
      bubbles: true,
      cancelable: true,
      clientX: 150,
      clientY: 100,
      deltaX: 10,
      deltaY: 20,
      deltaMode: 0,
    });
    el.dispatchEvent(event);
    expect(input).toHaveBeenLastCalledWith({
      type: "mouse",
      kind: "wheel",
      x: 0.5,
      y: 0.5,
      dx: 20,
      dy: -10,
    });
  });

  it("turns a touch tap into a left down and up", () => {
    const { input, el } = setup();
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75, pointerType: "touch", pointerId: 7 }));
    expect(input).not.toHaveBeenCalled();
    fireEvent(el, pointer("pointerup", { clientX: 151, clientY: 76, pointerType: "touch", pointerId: 7 }));
    expect(input.mock.calls.map(([m]) => m)).toEqual([
      { type: "mouse", kind: "down", x: 0.25, y: 0.25, button: "left", clicks: 1 },
      { type: "mouse", kind: "up", x: 0.255, y: 0.26, button: "left", clicks: 1 },
    ]);
  });

  it("ignores a slow touch", () => {
    const { input, el } = setup();
    vi.spyOn(Date, "now").mockReturnValueOnce(1000).mockReturnValueOnce(1700);
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75, pointerType: "touch", pointerId: 7 }));
    fireEvent(el, pointer("pointerup", { clientX: 150, clientY: 75, pointerType: "touch", pointerId: 7 }));
    expect(input).not.toHaveBeenCalled();
  });

  it("turns a touch drag into a wheel opposite the finger, rotated", () => {
    const { input, el } = setup({ rotated: true });
    vi.spyOn(el, "getBoundingClientRect").mockReturnValue(rect(100, 0, 100, 200));
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 100, pointerType: "touch", pointerId: 7 }));
    fireEvent(el, pointer("pointermove", { clientX: 160, clientY: 120, pointerType: "touch", pointerId: 7 }));
    fireEvent(el, pointer("pointerup", { clientX: 160, clientY: 120, pointerType: "touch", pointerId: 7 }));
    expect(input).toHaveBeenCalledTimes(1);
    expect(input).toHaveBeenLastCalledWith({
      type: "mouse",
      kind: "wheel",
      x: 0.6,
      y: 0.4,
      dx: -20,
      dy: 10,
    });
  });

  it("handles keys with preventDefault and stopPropagation, leaving browser shortcuts alone", () => {
    const { input } = setup();
    const parent = vi.fn();
    cleanup();
    render(
      <div onKeyDown={parent}>
        <ScreenInput input={input} rotated={false} width={200} height={100} label="Remote screen" />
      </div>,
    );
    const el = screen.getByTestId("screen-input");

    expect(fireEvent.keyDown(el, { key: "a" })).toBe(false);
    expect(input).toHaveBeenLastCalledWith({ type: "text", text: "a" });
    expect(parent).not.toHaveBeenCalled();

    expect(fireEvent.keyDown(el, { key: "Escape" })).toBe(false);
    expect(input).toHaveBeenLastCalledWith({ type: "key", key: "Escape", mods: [] });

    expect(fireEvent.keyDown(el, { key: "r", metaKey: true })).toBe(true);
    expect(parent).toHaveBeenCalledTimes(1);
  });

  it("sends pasted text and composition text once", () => {
    const { input } = setup();
    const el = screen.getByRole<HTMLTextAreaElement>("textbox");
    fireEvent.paste(el, { clipboardData: { getData: () => "hello" } });
    expect(input).toHaveBeenLastCalledWith({ type: "text", text: "hello" });

    input.mockClear();
    fireEvent.compositionStart(el);
    fireEvent.compositionEnd(el, { data: "日本" });
    expect(input).toHaveBeenCalledTimes(1);
    expect(input).toHaveBeenCalledWith({ type: "text", text: "日本" });

    input.mockClear();
    fireEvent.input(el, { target: { value: "\u{1F600}" } }); // the emoji picker: no key, no composition
    expect(input.mock.calls).toEqual([[{ type: "text", text: "\u{1F600}" }]]);
    expect(el.value).toBe("");
  });

  it("asks once whether it may have the focus, also in development", () => {
    const autoFocus = vi.fn(() => false);
    render(<ScreenInput input={vi.fn()} rotated={false} width={200} height={100} label="Remote screen" autoFocus={autoFocus} />, { reactStrictMode: true });
    expect(autoFocus).toHaveBeenCalledTimes(1);
    expect(document.body).toHaveFocus();
  });

  it("focuses on take over and on pointer down", () => {
    const input = vi.fn();
    render(<ScreenInput input={input} rotated={false} width={200} height={100} label="Remote screen" autoFocus={() => true} />);
    const el = screen.getByTestId("screen-input");
    const field = screen.getByRole("textbox");
    expect(field).toHaveFocus();
    field.blur();
    expect(field).not.toHaveFocus();
    vi.spyOn(el, "getBoundingClientRect").mockReturnValue(rect(100, 50, 200, 100));
    fireEvent(el, pointer("pointerdown", { clientX: 150, clientY: 75, button: 0 }));
    expect(field).toHaveFocus();
  });
});
