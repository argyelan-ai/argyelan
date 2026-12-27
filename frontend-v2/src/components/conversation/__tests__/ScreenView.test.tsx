import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ScreenState } from "@/lib/chatCore/screen";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");

const { NextIntlClientProvider } = await import("next-intl");
const { ScreenView } = await import("../ScreenView");

const state = (more: Partial<ScreenState> = {}): ScreenState => ({
  screen: "live",
  reason: null,
  width: 1280,
  height: 720,
  page: { url: "https://example.com/path", title: "Example" },
  control: "agent",
  ...more,
});

function show(
  props: {
    frame: string | null;
    state: ScreenState | null;
    pointer: { x: number; y: number; click: boolean } | null;
    connection: "connecting" | "open" | "lost" | "closed";
    running?: boolean; mayRestart?: boolean;
  },
  locale: "en" | "de" = "en",
) {
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ScreenView {...props} />
    </NextIntlClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  Object.defineProperty(window, "innerWidth", { value: 1024, configurable: true });
  Object.defineProperty(window, "innerHeight", { value: 768, configurable: true });
});

describe("ScreenView states", () => {
  for (const locale of ["en", "de"] as const) {
    const catalog = locale === "de" ? de : en;

    it(`shows starting, live, off and failed in ${locale}`, () => {
      show({ frame: null, state: state({ screen: "starting", page: null }), pointer: null, connection: "connecting" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.starting);
      cleanup();

      show({ frame: "blob:live", state: state(), pointer: null, connection: "open" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.live);
      expect(screen.getByRole("img", { name: catalog.conversation.screen.screenAlt })).toHaveAttribute("src", "blob:live");
      cleanup();

      show({ frame: null, state: state({ screen: "off", page: null }), pointer: null, connection: "open" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.off);
      expect(screen.queryByRole("img")).toBeNull();
      cleanup();

      show({ frame: null, state: state({ screen: "failed", page: null }), pointer: null, connection: "open" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.failed);
    });

    it(`says what to do about a screen that failed in ${locale}`, () => {
      const said = (reason: string | null, mayRestart = true) => {
        show({ frame: null, state: state({ screen: "failed", page: null, reason }), pointer: null, connection: "open", mayRestart }, locale);
        const text = screen.getByTestId("screen-status").textContent;
        cleanup();
        return text;
      };
      const texts = catalog.conversation.screen;
      for (const reason of ["door_taken", "display_taken", "display_open"]) expect(said(reason)).toContain(texts.refusedDoorTaken);
      for (const reason of ["display_failed", "browser_cannot_start", "browser_not_answering", "browser_keeps_ending"]) expect(said(reason)).toContain(texts.failedStart);
      // Whoever only watches cannot turn it off and on.
      for (const reason of ["door_taken", "browser_cannot_start"]) expect(said(reason, false)).toContain(texts.failed);
      for (const reason of [null, "grab_failed", "anything_new"]) expect(said(reason)).toContain(texts.failed);
    });

    it(`shows a lost connection and keeps the dimmed picture in ${locale}`, () => {
      show({ frame: "blob:last", state: state(), pointer: null, connection: "lost" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.lost);
      const picture = screen.getByRole("img", { name: catalog.conversation.screen.screenAlt });
      expect(picture).toHaveAttribute("src", "blob:last");
      expect(picture).toHaveClass("opacity-40");
    });

    it(`shows the closed text, except where the state says why there is no picture, in ${locale}`, () => {
      show({ frame: null, state: null, pointer: null, connection: "closed" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.closed);
      cleanup();

      show({ frame: null, state: state({ screen: "off", page: null }), pointer: null, connection: "closed" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.off);
      cleanup();

      show({ frame: "blob:live", state: state(), pointer: null, connection: "closed" }, locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.closed);
    });
  }
});

describe("ScreenView details", () => {
  it("says that the agent is working only over a live picture of a running turn", () => {
    const shown = (over: Partial<ScreenState>, running: boolean) => {
      const { unmount } = show({ frame: "blob:live", state: state(over), pointer: null, connection: "open", running });
      const text = screen.getByTestId("screen-status").textContent;
      unmount();
      return text;
    };
    expect(shown({}, true)).toBe(en.conversation.screen.watching);
    expect(shown({}, false)).toBe(en.conversation.screen.live);
    expect(shown({ screen: "off" }, true)).toBe(en.conversation.screen.off);
  });

  it("shows only host and path, with the host bright and never cut before the path", () => {
    show({ frame: "blob:live", state: state(), pointer: null, connection: "open" });
    const host = screen.getByTestId("screen-host");
    const path = screen.getByTestId("screen-path");
    expect(host).toHaveTextContent("example.com");
    expect(host).toHaveClass("text-ui-foreground", "shrink-0", "truncate", "max-w-full");
    expect(path).toHaveTextContent("/path");
    expect(path).toHaveClass("text-ui-muted-foreground", "min-w-0", "flex-1", "truncate");
    expect(screen.queryByText("https://")).toBeNull();
  });

  it("drops user info, query and fragment from the address", () => {
    show({
      frame: "blob:live",
      state: state({ page: { url: "https://user:secret@example.com:8443/a/b?token=1#frag", title: "Example" } }),
      pointer: null,
      connection: "open",
    });
    expect(screen.getByTestId("screen-host")).toHaveTextContent("example.com:8443");
    expect(screen.getByTestId("screen-path")).toHaveTextContent("/a/b");
    expect(screen.getByTestId("screen-address-line")).not.toHaveTextContent("user");
    expect(screen.getByTestId("screen-address-line")).not.toHaveTextContent("secret");
    expect(screen.getByTestId("screen-address-line")).not.toHaveTextContent("token");
    expect(screen.getByTestId("screen-address-line")).not.toHaveTextContent("frag");
  });

  it("shows a lock for https and Not secure for http", () => {
    show({ frame: "blob:live", state: state(), pointer: null, connection: "open" });
    expect(screen.getByTestId("screen-lock")).toBeInTheDocument();
    expect(screen.queryByTestId("screen-not-secure")).toBeNull();
    cleanup();

    show({
      frame: "blob:live",
      state: state({ page: { url: "http://example.com/path", title: "Example" } }),
      pointer: null,
      connection: "open",
    });
    expect(screen.queryByTestId("screen-lock")).toBeNull();
    expect(screen.getByTestId("screen-not-secure")).toHaveTextContent(en.conversation.screen.notSecure);
    expect(screen.getByTestId("screen-not-secure")).toHaveClass("text-ui-muted-foreground");
    expect(screen.getByTestId("screen-host")).toHaveTextContent("example.com");
    cleanup();

    show({
      frame: "blob:live",
      state: state({ page: { url: "http://example.com/path", title: "Example" } }),
      pointer: null,
      connection: "open",
    }, "de");
    expect(screen.getByTestId("screen-not-secure")).toHaveTextContent(de.conversation.screen.notSecure);
  });

  it("shows nothing for an unparseable or non-http address", () => {
    for (const url of ["", "not a url", "about:blank", "data:text/plain,hi", "chrome://settings"]) {
      show({ frame: "blob:live", state: state({ page: { url, title: "Example" } }), pointer: null, connection: "open" });
      expect(screen.queryByTestId("screen-address-line")).toBeNull();
      expect(screen.queryByTestId("screen-lock")).toBeNull();
      expect(screen.queryByTestId("screen-not-secure")).toBeNull();
      cleanup();
    }
  });

  it("places the pointer dot at the reported coordinates", () => {
    show({ frame: "blob:live", state: state(), pointer: { x: 0.25, y: 0.75, click: false }, connection: "open" });
    const dot = screen.getByTestId("screen-pointer");
    expect(dot).toHaveStyle({ left: "25%", top: "75%" });
  });

  it("opens the picture full screen in a portal and closes it with Escape and the button", () => {
    show({ frame: "blob:live", state: state(), pointer: null, connection: "open" });
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    const portal = screen.getByTestId("screen-fullscreen");
    expect(portal.parentElement).toBe(document.body);
    expect(screen.getAllByRole("img", { name: en.conversation.screen.screenAlt })).toHaveLength(2);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("screen-fullscreen")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.closeFullscreen }));
    expect(screen.queryByTestId("screen-fullscreen")).toBeNull();
  });

  it("a lost or closed connection is said before an older state, and no picture looks live", () => {
    show({ frame: null, state: state({ screen: "starting" }), pointer: null, connection: "lost" });
    expect(screen.getByTestId("screen-status")).toHaveTextContent(en.conversation.screen.lost);
    cleanup();
    show({ frame: "blob:old", state: state(), pointer: null, connection: "closed" });
    expect(screen.getByTestId("screen-status")).toHaveTextContent(en.conversation.screen.closed);
    expect(screen.getByRole("img", { name: en.conversation.screen.screenAlt })).toHaveClass("opacity-40");
  });

  it("full screen says it too when the line is lost", () => {
    const ui = (connection: "open" | "lost") => (
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView frame="blob:live" state={state()} pointer={null} connection={connection} />
      </NextIntlClientProvider>
    );
    const { rerender } = render(ui("open"));
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    const full = screen.getByTestId("screen-fullscreen");
    expect(full).not.toHaveTextContent(en.conversation.screen.lost);
    rerender(ui("lost"));
    expect(full).toHaveTextContent(en.conversation.screen.lost);
    expect(full.querySelector("img")).toHaveClass("opacity-40");
  });

  it("keeps the measured size from one picture to the next in full screen", () => {
    const props = (frame: string) => ({ frame, state: state({ width: null, height: null }), pointer: { x: 0.5, y: 0.5, click: false }, connection: "open" as const });
    const ui = (frame: string) => (
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView {...props(frame)} />
      </NextIntlClientProvider>
    );
    const { rerender } = render(ui("blob:1"));
    const picture = screen.getByRole("img", { name: en.conversation.screen.screenAlt });
    Object.defineProperty(picture, "naturalWidth", { value: 1280 });
    Object.defineProperty(picture, "naturalHeight", { value: 800 });
    fireEvent.load(picture);
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    expect(screen.getByTestId("screen-fullscreen-pointer")).toBeInTheDocument();
    rerender(ui("blob:2"));
    expect(screen.getByTestId("screen-fullscreen-pointer")).toBeInTheDocument();
  });

  it("keeps Escape for itself while full screen: the window underneath does not hear it", () => {
    const below = vi.fn();
    document.addEventListener("keydown", below);
    show({ frame: "blob:live", state: state(), pointer: null, connection: "open" });
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(below).not.toHaveBeenCalled();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(below).toHaveBeenCalledTimes(1);
    document.removeEventListener("keydown", below);
  });

  it("moves focus to the close button, keeps Tab inside and returns focus on close", () => {
    show({ frame: "blob:live", state: state(), pointer: null, connection: "open" });
    const trigger = screen.getByRole("button", { name: en.conversation.screen.fullscreen });
    trigger.focus();
    fireEvent.click(trigger);
    const close = screen.getByRole("button", { name: en.conversation.screen.closeFullscreen });
    expect(document.activeElement).toBe(close);

    fireEvent.keyDown(document, { key: "Tab" });
    expect(document.activeElement).toBe(close);
    fireEvent.keyDown(document, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(close);

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("screen-fullscreen")).toBeNull();
    expect(document.activeElement).toBe(trigger);

    fireEvent.click(trigger);
    const closeAgain = screen.getByRole("button", { name: en.conversation.screen.closeFullscreen });
    expect(document.activeElement).toBe(closeAgain);
    fireEvent.click(closeAgain);
    expect(document.activeElement).toBe(trigger);
  });

  /** The main pointer: a finger (phone) or a mouse. */
  const finger = (yes: boolean) => vi.stubGlobal("matchMedia", (q: string) => ({ matches: yes && q.includes("pointer: coarse"), addEventListener() {}, removeEventListener() {} }));

  it("keeps the picture upright in an upright window on a PC, even with a touch screen", () => {
    finger(false);
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { maxTouchPoints: 10 }));
    Object.defineProperty(window, "innerWidth", { value: 1085, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 1377, configurable: true });
    show({ frame: "blob:live", state: state({ width: 1280, height: 800, page: null }), pointer: null, connection: "open" });
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    expect(screen.getByTestId("screen-fullscreen-rotated")).toHaveStyle({ transform: "translate(-50%, -50%)" });
  });

  it("rotates a wide picture in an upright window of a phone, moves the pointer and recomputes on resize", () => {
    finger(true);
    Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
    show({
      frame: "blob:live",
      state: state({ width: 1280, height: 800, page: null }),
      pointer: { x: 0.25, y: 0.75, click: false },
      connection: "open",
    });
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    const rotated = screen.getByTestId("screen-fullscreen-rotated");
    expect(rotated).toHaveStyle({ transform: "translate(-50%, -50%) rotate(90deg)" });
    const dot = screen.getByTestId("screen-fullscreen-pointer");
    expect(dot).toHaveStyle({ left: "25%", top: "75%" });
    expect(dot.closest('[data-testid="screen-fullscreen-rotated"]')).toBe(rotated);
    const close = screen.getByRole("button", { name: en.conversation.screen.closeFullscreen });
    expect(close.closest('[data-testid="screen-fullscreen-rotated"]')).toBeNull();
    expect(close).not.toHaveStyle({ transform: "translate(-50%, -50%) rotate(90deg)" });

    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 1200, configurable: true });
      window.dispatchEvent(new Event("resize"));
    });
    expect(screen.getByTestId("screen-fullscreen-rotated")).toHaveStyle({ transform: "translate(-50%, -50%)" });
    expect(screen.getByTestId("screen-fullscreen-pointer")).toHaveStyle({ left: "25%", top: "75%" });
  });

  it("uses the image's natural size when the state has no width or height", () => {
    finger(true);
    Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
    show({
      frame: "blob:live",
      state: state({ width: null, height: null, page: null }),
      pointer: null,
      connection: "open",
    });
    const inline = screen.getByRole("img", { name: en.conversation.screen.screenAlt });
    Object.defineProperty(inline, "naturalWidth", { value: 1280, configurable: true });
    Object.defineProperty(inline, "naturalHeight", { value: 800, configurable: true });
    fireEvent.load(inline);
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    expect(screen.getByTestId("screen-fullscreen-rotated")).toHaveStyle({ transform: "translate(-50%, -50%) rotate(90deg)" });
  });

  it("hides the full screen button when there is no picture", () => {
    show({ frame: null, state: state({ screen: "off", page: null }), pointer: null, connection: "open" });
    expect(screen.queryByRole("button", { name: en.conversation.screen.fullscreen })).toBeNull();
  });
});
