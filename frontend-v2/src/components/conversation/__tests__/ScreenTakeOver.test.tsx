import { useRef, useState, type ReactNode } from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ScreenState } from "@/lib/chatCore/screen";
import type { ScreenHook } from "../useScreen";
import { useAppStore } from "@/lib/store";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");
vi.mock("../useScreen", () => ({ useScreen: vi.fn() }));

const { NextIntlClientProvider } = await import("next-intl");
const { ScreenView } = await import("../ScreenView");
const { useScreen } = await import("../useScreen");
const mockedUseScreen = vi.mocked(useScreen);

const makeState = (more: Partial<ScreenState> = {}): ScreenState => ({
  screen: "live",
  reason: null,
  width: 1280,
  height: 720,
  page: { url: "https://example.com/path", title: "Example" },
  control: "agent",
  ...more,
});

const freshSend = () => ({ take: vi.fn(), done: vi.fn(), input: vi.fn() });

function setScreen(more: Partial<Omit<ScreenHook, "state">> & { state?: Partial<ScreenState> } = {}) {
  const { state: stateMore, ...rest } = more;
  const hook: ScreenHook = {
    frame: "blob:live",
    state: makeState(stateMore),
    pointer: null,
    connection: "open",
    refused: null,
    asking: null,
    send: freshSend(),
    ...rest,
  };
  mockedUseScreen.mockReturnValue(hook);
  return hook;
}

function renderLive(locale: "en" | "de" = "en") {
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ScreenView chatId="chat-1" active />
    </NextIntlClientProvider>,
  );
}

function setTouch(touch: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: vi.fn((query: string) => ({
      matches: touch && query.includes("pointer: coarse"),
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
}

const WORDS = {
  en: {
    take: "Take over",
    taking: "Taking over …",
    you: "You are in control. The agent waits.",
    done: "I'm done",
    givingBack: "Giving back …",
    keyboard: "Keyboard",
    passwordHint: "Don't type passwords here yet. Scripts of the page could read them.",
    other: "Somebody else is in control.",
    lostYou: "Connection lost. The agent keeps waiting for you.",
    refused: {
      not_allowed: "You may only watch in this chat.",
      other_has_control: "Somebody else is already in control.",
      no_browser: "The browser did not start. Try again.",
      cut_unconfirmed: "The agent could not be paused safely, so nobody can take over right now. Try again.",
      door_taken: "A program in this computer blocks the browser. Turn the computer off and on again.",
      failed: "That did not work. Try again.",
    },
  },
  de: {
    take: "Übernehmen", // lang-de-ok
    taking: "Übernehme …", // lang-de-ok
    you: "Du steuerst. Der Agent wartet.", // lang-de-ok
    done: "Ich bin fertig", // lang-de-ok
    givingBack: "Gebe zurück …", // lang-de-ok
    keyboard: "Tastatur", // lang-de-ok
    passwordHint: "Tippe hier noch keine Passwörter. Skripte der Seite könnten mitlesen.", // lang-de-ok
    other: "Gerade steuert jemand anderes.", // lang-de-ok
    lostYou: "Verbindung getrennt. Der Agent wartet weiter auf dich.", // lang-de-ok
    refused: {
      not_allowed: "Du darfst in diesem Chat nur zusehen.", // lang-de-ok
      other_has_control: "Gerade steuert schon jemand anderes.", // lang-de-ok
      no_browser: "Der Browser ist nicht gestartet. Versuche es noch einmal.", // lang-de-ok
      cut_unconfirmed: "Der Agent konnte nicht sicher angehalten werden, deshalb kann gerade niemand übernehmen. Versuche es noch einmal.", // lang-de-ok
      door_taken: "Ein Programm auf diesem Computer blockiert den Browser. Schalte den Computer aus und wieder ein.", // lang-de-ok
      failed: "Das hat nicht geklappt. Versuche es noch einmal.", // lang-de-ok
    },
  },
} as const;

type Locale = "en" | "de";
type RefusedKey = keyof (typeof WORDS)["de"]["refused"];
const REASONS: RefusedKey[] = ["not_allowed", "other_has_control", "no_browser", "cut_unconfirmed", "door_taken", "failed"];

beforeEach(() => {
  setTouch(false);
});

afterEach(() => {
  cleanup();
  mockedUseScreen.mockReset();
});

describe("ScreenTakeOver states", () => {
  for (const locale of ["en", "de"] as const) {
    const words = WORDS[locale];

    it(`shows Take over while the agent is in control in ${locale}`, () => {
      const hook = setScreen({ state: { control: "agent", screen: "live" } });
      renderLive(locale);
      const take = screen.getByRole("button", { name: words.take });
      expect(take).toBeEnabled();
      fireEvent.click(take);
      expect(hook.send.take).toHaveBeenCalledTimes(1);
      cleanup();

      setScreen({ state: { control: "agent", screen: "off", page: null }, frame: null, connection: "open" });
      renderLive(locale);
      expect(screen.getByRole("button", { name: words.take })).toBeInTheDocument();
      cleanup();

      setScreen({ state: { control: "agent", screen: "starting", page: null }, frame: null, connection: "open" });
      renderLive(locale);
      expect(screen.getByRole("button", { name: words.take })).toBeInTheDocument();
      cleanup();

      setScreen({ state: { control: "agent", screen: "live" }, asking: "take" });
      renderLive(locale);
      const asking = screen.getByRole("button", { name: words.taking });
      expect(asking).toBeDisabled();
    });

    it(`shows control and done buttons in ${locale}`, () => {
      const hook = setScreen({ state: { control: "you", screen: "live" } });
      renderLive(locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.you);
      expect(screen.getByText(words.passwordHint)).toBeInTheDocument();
      const done = screen.getByRole("button", { name: words.done });
      expect(done).toBeEnabled();
      fireEvent.click(done);
      expect(hook.send.done).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("button", { name: words.keyboard })).toBeNull();
      expect(screen.getByTestId("screen-input")).toBeInTheDocument();
      cleanup();

      setScreen({ state: { control: "you", screen: "live" }, asking: "done" });
      renderLive(locale);
      expect(screen.getByRole("button", { name: words.givingBack })).toBeDisabled();
      expect(screen.queryByTestId("screen-input")).toBeNull();
      cleanup();

      setScreen({ state: { control: "you", screen: "live" }, connection: "lost" });
      renderLive(locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.lostYou);
    });

    it(`shows other control without buttons in ${locale}`, () => {
      setScreen({ state: { control: "other", screen: "live" } });
      renderLive(locale);
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.other);
      expect(screen.queryByRole("button", { name: words.take })).toBeNull();
      expect(screen.queryByRole("button", { name: words.done })).toBeNull();
      expect(screen.queryByRole("button", { name: words.keyboard })).toBeNull();
      expect(screen.queryByText(words.passwordHint)).toBeNull();
    });

    it(`shows each refusal reason in ${locale}`, () => {
      for (const reason of REASONS) {
        setScreen({ state: { control: "agent", screen: "live" }, refused: { op: "take", reason } });
        renderLive(locale);
        const alert = screen.getByRole("alert");
        expect(alert).toHaveTextContent(words.refused[reason]);
        expect(alert.className).toContain("text-ui-destructive");
        cleanup();
      }
      setScreen({ state: { control: "agent", screen: "live" }, refused: { op: "take", reason: "too_fast" } });
      renderLive(locale);
      expect(screen.queryByRole("alert")).toBeNull();
    });

    it(`shows Keyboard for touch in ${locale}`, () => {
      setTouch(true);
      setScreen({ state: { control: "you", screen: "live" } });
      renderLive(locale);
      expect(screen.getByRole("button", { name: words.keyboard })).toBeInTheDocument();
    });
  }
});

describe("ScreenTakeOver layer and keyboard", () => {
  it.each([false, true])("a server that does not say `interrupted`: one button as before, no note, nothing it does not know (touch %s)", (touch) => {
    setTouch(touch);
    const words = en.conversation.screen;
    const hook = setScreen({ state: { control: "you", screen: "live" } });
    renderLive("en");
    const names = screen.getAllByRole("button").map((b) => b.textContent);
    expect(names).toEqual([words.done, ...(touch ? [words.keyboard] : []), words.fullscreen]);
    fireEvent.click(screen.getByRole("button", { name: words.done }));
    expect(hook.send.done).toHaveBeenLastCalledWith();
    // Also in full screen.
    fireEvent.click(screen.getByRole("button", { name: words.fullscreen }));
    const full = within(screen.getByTestId("screen-fullscreen"));
    expect(full.getByRole("button", { name: words.done })).toBeEnabled();
    expect(full.queryByRole("button", { name: words.resume })).toBeNull();
    expect(full.queryByRole("button", { name: words.onlyBack })).toBeNull();
  });

  it.each([undefined, false, true])("on the phone the buttons stand under the sentence, not in its row (interrupted: %s)", (interrupted) => {
    setTouch(true);
    const words = en.conversation.screen;
    setScreen({ state: { control: "you", screen: "live", ...(interrupted === undefined ? {} : { interrupted }) } });
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="chat-1" active actions={<button type="button">Close</button>} />
      </NextIntlClientProvider>,
    );
    const row = screen.getByTestId("screen-back-row");
    expect(within(row).getByRole("button", { name: interrupted === undefined ? words.done : words.resume })).toBeEnabled();
    expect(within(row).getByRole("button", { name: words.keyboard })).toBeEnabled();
    expect(within(row).queryByRole("button", { name: "Close" })).toBeNull();
    expect(screen.getByTestId("screen-status").parentElement).toBe(row.parentElement);
  });

  it("two ways back: the agent goes on, or stays; cut off in its work it goes on anyway, so there is one", () => {
    const words = en.conversation.screen;
    const hook = setScreen({ state: { control: "you", screen: "live", interrupted: false } });
    const { unmount } = renderLive("en");
    fireEvent.click(screen.getByRole("button", { name: words.onlyBack }));
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: false });
    fireEvent.click(screen.getByRole("button", { name: words.resume }));
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: true });
    // Words for the agent start it: then there is nothing to choose.
    fireEvent.click(screen.getByRole("button", { name: words.addNote }));
    fireEvent.change(screen.getByRole("textbox", { name: words.note }), { target: { value: "x" } });
    expect(screen.queryByRole("button", { name: words.onlyBack })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: words.noteCancel }));
    expect(screen.getByRole("button", { name: words.onlyBack })).toBeEnabled();
    // One Escape, one layer: only the field closes, and the panel does not hear of it.
    fireEvent.click(screen.getByRole("button", { name: words.addNote }));
    expect(fireEvent.keyDown(screen.getByRole("textbox", { name: words.note }), { key: "Escape" })).toBe(false);
    expect(screen.queryByRole("textbox", { name: words.note })).toBeNull();
    expect(screen.getByRole("button", { name: words.addNote })).toHaveFocus();
    unmount();
    setScreen({ state: { control: "you", screen: "live", interrupted: true } });
    renderLive("en");
    expect(screen.getByRole("button", { name: words.resume })).toBeEnabled();
    expect(screen.queryByRole("button", { name: words.onlyBack })).toBeNull();
  });

  it("only the way that was pressed says that it is on its way, and both are off", () => {
    const words = en.conversation.screen;
    setScreen({ state: { control: "you", screen: "live", interrupted: false } });
    const { rerender } = renderLive("en");
    fireEvent.click(screen.getByRole("button", { name: words.onlyBack }));
    setScreen({ state: { control: "you", screen: "live", interrupted: false }, asking: "done" });
    rerender(
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="chat-1" active />
      </NextIntlClientProvider>,
    );
    expect(screen.getByRole("button", { name: words.givingBack })).toBeDisabled();
    expect(screen.getByRole("button", { name: words.resume })).toBeDisabled();
  });

  it("giving back is quiet; a note is a choice, sent with it, and dropped with the control", () => {
    const words = en.conversation.screen;
    const hook = setScreen({ state: { control: "you", screen: "live", interrupted: false } });
    const { rerender } = renderLive("en");
    expect(screen.queryByRole("textbox", { name: words.note })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: words.addNote }));
    const field = screen.getByRole("textbox", { name: words.note });
    // Blank words are no note.
    fireEvent.change(field, { target: { value: "   " } });
    fireEvent.click(screen.getByRole("button", { name: words.resume }));
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: true });
    fireEvent.change(field, { target: { value: "  Take December.  " } });
    fireEvent.click(screen.getByRole("button", { name: words.resume }));
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: true, note: "Take December." });
    // Enter in the field gives back, too.
    fireEvent.submit(field.closest("form")!);
    expect(hook.send.done).toHaveBeenCalledTimes(3);
    fireEvent.click(screen.getByRole("button", { name: words.noteCancel }));
    expect(screen.queryByRole("textbox", { name: words.note })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: words.addNote }));
    setScreen({ state: { control: "agent", screen: "live" } });
    rerender(
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="chat-1" active />
      </NextIntlClientProvider>,
    );
    expect(screen.queryByRole("textbox", { name: words.note })).toBeNull();
  });

  describe("the note for the agent", () => {
    const words = en.conversation.screen;
    const HELD = { control: "you", screen: "live", interrupted: false } as const;
    const view = (props: Partial<{ chatId: string; actions: ReactNode }> = {}) => (
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="note-chat" active {...props} />
      </NextIntlClientProvider>
    );
    const field = () => screen.queryByRole("textbox", { name: words.note });
    const begin = (text = "Take December.") => {
      const hook = setScreen({ state: HELD });
      const page = render(view());
      fireEvent.click(screen.getByRole("button", { name: words.addNote }));
      fireEvent.change(field()!, { target: { value: text } });
      const now = (more: Parameters<typeof setScreen>[0]) => {
        const next = setScreen(more);
        page.rerender(view());
        return next;
      };
      return { hook, page, now };
    };
    // Given back for good: nothing of one test is left for the next.
    afterEach(() => {
      cleanup();
      setScreen({ state: { control: "agent", screen: "live" } });
      render(view());
    });

    it("is gone once the browser is back, also when it is taken again", () => {
      const { now } = begin();
      now({ state: { control: "agent", screen: "live", interrupted: false } });
      now({ state: HELD });
      expect(field()).toBeNull();
      expect(screen.getByRole("button", { name: words.addNote })).toBeInTheDocument();
    });

    it("outlives a new line, another app on the phone and another tab of the panel", () => {
      const { now, page } = begin();
      now({ connection: "lost", state: HELD });
      // What the server says first on a new line, before it knows more.
      now({ frame: null, state: { control: "agent", screen: "starting", interrupted: false } });
      now({ state: HELD });
      expect(field()).toHaveValue("Take December.");
      now({ frame: null, state: { control: "agent", screen: "failed", interrupted: false } });
      now({ state: HELD });
      expect(field()).toHaveValue("Take December.");
      const hook = setScreen({ state: HELD, frame: null, connection: "connecting" });
      hook.state = null;
      page.rerender(view());
      now({ state: HELD });
      expect(field()).toHaveValue("Take December.");
      page.unmount();
      render(view());
      expect(field()).toHaveValue("Take December.");
      cleanup();
      // It belongs to its chat, and to the person who wrote it.
      render(view({ chatId: "other-chat" }));
      expect(field()).toBeNull();
      cleanup();
      act(() => useAppStore.setState({ currentUser: { id: "somebody", email: "b@example.com", name: "B", role: "admin" } }));
      render(view());
      expect(field()).toBeNull();
      act(() => useAppStore.setState({ currentUser: null }));
    });

    it("keeps the focus over a lost line and a refusal: what is typed on never goes into the page", () => {
      const { now } = begin();
      field()!.focus();
      now({ connection: "lost", state: HELD });
      now({ state: HELD });
      expect(field()).toHaveFocus();
      now({ frame: null, state: { control: "agent", screen: "starting", interrupted: false } });
      now({ state: HELD });
      expect(field()).toHaveFocus();
      now({ state: HELD, asking: "done" });
      expect(field()).toHaveAttribute("readonly");
      expect(field()).toHaveFocus();
      fireEvent.keyDown(field()!, { key: "Escape" });
      expect(field()).toHaveValue("Take December.");
      now({ state: HELD, refused: { op: "done", reason: "bad_note" } });
      expect(field()).toHaveFocus();
      expect(field()).not.toHaveAttribute("readonly");
      expect(screen.getByRole("alert")).toHaveTextContent(words.refusedBadNote);
    });

    it("with a note begun the picture does not take the focus from another field either", () => {
      const { now } = begin();
      const other = document.body.appendChild(document.createElement("textarea"));
      other.focus();
      now({ connection: "lost", state: HELD });
      now({ frame: null, state: { control: "agent", screen: "starting", interrupted: false } });
      now({ state: HELD });
      expect(other).toHaveFocus();
      other.remove();
    });

    it("goes nowhere while the line is not open, and is as long as the server takes it", () => {
      const { hook, now } = begin();
      expect(field()).toHaveAttribute("maxlength", "2000");
      // Letters made of two keys: Escape there belongs to the keyboard.
      fireEvent.keyDown(field()!, { key: "Escape", isComposing: true });
      expect(field()).toBeInTheDocument();
      const lost = now({ connection: "lost", state: HELD });
      for (const name of [words.resume]) expect(screen.getByRole("button", { name })).toBeDisabled();
      fireEvent.submit(field()!.closest("form")!);
      expect(lost.send.done).not.toHaveBeenCalled();
      expect(hook.send.done).not.toHaveBeenCalled();
    });

    it("in full screen it can be read and left out, and both ways are there without one", () => {
      const { now } = begin();
      fireEvent.click(screen.getByRole("button", { name: words.fullscreen }));
      const full = () => within(screen.getByTestId("screen-fullscreen"));
      expect(full().getByText("Take December.")).toBeInTheDocument();
      expect(full().queryByRole("button", { name: words.onlyBack })).toBeNull();
      const hook = now({ state: HELD });
      fireEvent.click(full().getByRole("button", { name: words.resume }));
      expect(hook.send.done).toHaveBeenLastCalledWith({ resume: true, note: "Take December." });
      const height = () => parseFloat(screen.getByTestId("screen-fullscreen-picture").style.height);
      const beside = height();
      fireEvent.click(full().getByRole("button", { name: words.noteCancel }));
      expect(full().queryByText("Take December.")).toBeNull();
      expect(height()).toBeGreaterThan(beside); // the picture made room, nothing lies on it
      fireEvent.click(full().getByRole("button", { name: words.onlyBack }));
      expect(hook.send.done).toHaveBeenLastCalledWith({ resume: false });
    });

    it("an empty field is no note: both ways stay", () => {
      begin("  ");
      expect(screen.getByRole("button", { name: words.onlyBack })).toBeEnabled();
    });
  });

  describe("the focus after a break goes back to where it was, and nowhere else", () => {
    const words = en.conversation.screen;
    const HELD = { control: "you", screen: "live", interrupted: false } as const;
    const view = (chatId: string) => (
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId={chatId} active />
        <textarea aria-label="composer" />
      </NextIntlClientProvider>
    );
    type Now = (more: Parameters<typeof setScreen>[0], noState?: boolean) => void;
    const STARTING = { frame: null, state: { control: "agent", screen: "starting", interrupted: false } } as const;
    const back = (now: Now) => {
      now(STARTING);
      // The state comes before the first picture: nothing may be pressed by the next key.
      now({ frame: null, state: HELD });
      press();
      now({ state: HELD });
    };
    const BREAKS: Record<string, (now: Now) => void> = {
      "a lost line": (now) => {
        now({ connection: "lost", state: HELD });
        press();
        back(now);
      },
      "a refusal": (now) => {
        now({ asking: "done", state: HELD });
        press();
        now({ refused: { op: "done", reason: "failed" }, state: HELD });
      },
      "another app": (now) => {
        now({ frame: null, connection: "connecting" }, true);
        press();
        back(now);
      },
    };
    const picture = () => screen.getByTestId("screen-input").querySelector("textarea")!;
    const note = () => screen.getByRole("textbox", { name: words.note });
    let sent: ReturnType<typeof setScreen>["send"][] = [];
    /** What the browser does with Space and Enter: a focused button is pressed, a form is sent. */
    const press = () => {
      const at = document.activeElement;
      if (at instanceof HTMLButtonElement && !at.disabled) fireEvent.click(at);
    };
    const given = () => sent.flatMap((s) => (s.done as ReturnType<typeof vi.fn>).mock.calls);
    let chat = 0;

    for (const [name, happens] of Object.entries(BREAKS)) {
      for (const begun of [false, true]) {
        for (const where of ["picture", "note", "button", "nowhere", "composer"] as const) {
          if (where === "note" && !begun) continue;
          it(`${name}, ${begun ? "with a note" : "no note"}, it was in: ${where}`, async () => {
            sent = [setScreen({ state: HELD }).send];
            const id = `focus-${++chat}`;
            const page = render(view(id));
            const now: Now = (more, noState) => {
              const hook = setScreen(more);
              if (noState) hook.state = null;
              sent.push(hook.send);
              page.rerender(view(id));
            };
            expect(picture()).toHaveFocus(); // taken over: the picture is what one types into
            if (begun) {
              fireEvent.click(screen.getByRole("button", { name: words.addNote }));
              expect(note()).toHaveFocus();
              fireEvent.change(note(), { target: { value: "Take December" } });
            }
            if (where === "picture") fireEvent.pointerDown(screen.getByTestId("screen-input"), { pointerType: "mouse", button: 0 });
            if (where === "note") note().focus();
            if (where === "composer") screen.getByRole("textbox", { name: "composer" }).focus();
            if (where === "button") screen.getByRole("button", { name: words.resume }).focus();
            if (where === "nowhere") (document.activeElement as HTMLElement).blur();
            await act(async () => void (await new Promise((r) => setTimeout(r, 0))));
            happens(now);
            await act(async () => void (await new Promise((r) => setTimeout(r, 0))));
            const active = document.activeElement;
            if (where === "picture") expect(active).toBe(picture());
            else if (where === "note") expect(active).toBe(note());
            else if (where === "composer") expect(active).toBe(screen.getByRole("textbox", { name: "composer" }));
            // A browser may leave it on the button the person had chosen; the page never puts it there.
            else expect([document.body, screen.getByRole("button", { name: words.resume })]).toContain(active);
            if (where === "nowhere") expect(active).toBe(document.body);
            if (where !== "button") press();
            expect(given()).toEqual([]);
            if (begun) expect(note()).toHaveValue("Take December");
          });
        }
      }
    }

    it("a button that goes away gives the focus to no other button", () => {
      setScreen({ state: HELD });
      const page = render(view("focus-gone"));
      screen.getByRole("button", { name: words.onlyBack }).focus();
      setScreen({ state: { ...HELD, interrupted: true } });
      page.rerender(view("focus-gone"));
      expect(document.body).toHaveFocus();
    });

    it("taken over anew the picture has the focus, whatever was before", () => {
      setScreen({ state: HELD });
      const page = render(view("focus-anew"));
      const now = (more: Parameters<typeof setScreen>[0]) => {
        setScreen(more);
        page.rerender(view("focus-anew"));
      };
      screen.getByRole("button", { name: words.resume }).focus();
      now({ connection: "lost", state: HELD });
      now({ state: { control: "agent", screen: "live", interrupted: false } });
      now({ state: HELD });
      expect(picture()).toHaveFocus();
      // Also when the browser only starts for it.
      now(STARTING);
      const take = screen.getByRole("button", { name: words.take });
      take.focus();
      fireEvent.click(take);
      now({ state: HELD });
      expect(picture()).toHaveFocus();
    });

    it("full screen that closes because the picture went away: the keys go on into the picture", () => {
      const Panel = () => {
        const [open, setOpen] = useState(true);
        const trigger = useRef<HTMLButtonElement>(null);
        return (
          <NextIntlClientProvider locale="en" messages={en}>
            <button ref={trigger} type="button">Full</button>
            <ScreenView chatId="focus-full" active layout="panel" fullscreen={{ open, onOpenChange: setOpen, trigger }} />
          </NextIntlClientProvider>
        );
      };
      setScreen({ state: HELD });
      const page = render(<Panel />);
      const now = (more: Parameters<typeof setScreen>[0]) => {
        setScreen(more);
        page.rerender(<Panel />);
      };
      expect(picture()).toHaveFocus();
      now(STARTING);
      now({ state: HELD });
      expect(screen.queryByTestId("screen-fullscreen")).toBeNull();
      expect(picture()).toHaveFocus();
    });

    it("a browser that reports the picture's layer as left when it is taken away does not lose the place", async () => {
      setScreen({ state: HELD });
      const page = render(view("focus-taken-away"));
      const now = (more: Parameters<typeof setScreen>[0]) => {
        setScreen(more);
        page.rerender(view("focus-taken-away"));
      };
      fireEvent.focusOut(picture());
      now({ connection: "lost", state: HELD });
      await act(async () => void (await new Promise((r) => setTimeout(r, 0))));
      now({ state: HELD });
      expect(picture()).toHaveFocus();
    });
  });

  it("on the phone there is no second row of buttons behind full screen", () => {
    const words = en.conversation.screen;
    setScreen({ state: { control: "you", screen: "live", interrupted: false } });
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="chat-1" active actions={<button type="button">Close</button>} />
      </NextIntlClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: words.fullscreen }));
    expect(screen.getAllByRole("button", { name: words.resume, hidden: true })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: words.onlyBack, hidden: true })).toHaveLength(1);
  });

  it("without a line both ways are off", () => {
    const words = en.conversation.screen;
    setScreen({ state: { control: "you", screen: "live", interrupted: false }, connection: "lost" });
    renderLive("en");
    for (const name of [words.resume, words.onlyBack]) expect(screen.getByRole("button", { name })).toBeDisabled();
  });

  it("says in German what each way does", () => {
    const hook = setScreen({ state: { control: "you", screen: "live", interrupted: false } });
    renderLive("de");
    fireEvent.click(screen.getByRole("button", { name: "Nur zurückgeben" })); // lang-de-ok
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: false });
    fireEvent.click(screen.getByRole("button", { name: "Fertig, mach weiter" })); // lang-de-ok
    expect(hook.send.done).toHaveBeenLastCalledWith({ resume: true });
  });

  it("mounts the layer only while in control", () => {
    setScreen({ state: { control: "agent", screen: "live" } });
    renderLive();
    expect(screen.queryByTestId("screen-input")).toBeNull();
    cleanup();

    setScreen({ state: { control: "other", screen: "live" } });
    renderLive();
    expect(screen.queryByTestId("screen-input")).toBeNull();
    cleanup();

    setScreen({ state: { control: "you", screen: "live" } });
    renderLive();
    expect(screen.getByTestId("screen-input")).toBeInTheDocument();
  });

  it("keeps full screen open on Escape inside the layer", () => {
    setScreen({ state: { control: "you", screen: "live" } });
    renderLive();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    const full = screen.getByTestId("screen-fullscreen");
    const layer = full.querySelector<HTMLElement>('[data-testid="screen-input"]');
    expect(layer).not.toBeNull();
    const field = layer!.querySelector("textarea")!;
    field.focus();
    fireEvent.keyDown(field, { key: "Escape", bubbles: true });
    expect(screen.getByTestId("screen-fullscreen")).toBeInTheDocument();
    expect(screen.getByTestId("screen-fullscreen-buttons")).toBeInTheDocument();
  });

  it("sends keyboard text and empties the field", () => {
    setTouch(true);
    const hook = setScreen({ state: { control: "you", screen: "live" } });
    renderLive();
    fireEvent.click(screen.getByRole("button", { name: WORDS.en.keyboard }));
    const field = screen.getByRole("textbox", { name: en.conversation.screen.keyboardText });
    fireEvent.change(field, { target: { value: "hello" } });
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.insert }));
    expect(hook.send.input).toHaveBeenCalledWith({ type: "text", text: "hello" });
    expect(field).toHaveValue("");

    const keys: [keyof typeof en.conversation.screen, string][] = [
      ["keyEnter", "Enter"],
      ["keyTab", "Tab"],
      ["keyBackspace", "Backspace"],
      ["keyEscape", "Escape"],
      ["keyLeft", "ArrowLeft"],
      ["keyUp", "ArrowUp"],
      ["keyDown", "ArrowDown"],
      ["keyRight", "ArrowRight"],
    ];
    for (const [labelKey, key] of keys) {
      fireEvent.click(screen.getByRole("button", { name: en.conversation.screen[labelKey] }));
      expect(hook.send.input).toHaveBeenLastCalledWith({ type: "key", key, mods: [] });
    }
  });

  it("keeps the text while the line is gone and when the panel is closed, and drops it with the control", () => {
    setTouch(true);
    const view = () => (
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView chatId="chat-1" active />
      </NextIntlClientProvider>
    );
    const keyboard = () => fireEvent.click(screen.getByRole("button", { name: WORDS.en.keyboard }));
    const field = () => screen.getByRole("textbox", { name: en.conversation.screen.keyboardText });
    const inControl = { control: "you", screen: "live" } as const;
    setScreen({ state: inControl });
    const { rerender } = render(view());
    keyboard();
    fireEvent.change(field(), { target: { value: "abc" } });

    const lost = setScreen({ state: inControl, connection: "lost" });
    rerender(view());
    expect(field()).toHaveValue("abc");
    expect(screen.getByRole("button", { name: en.conversation.screen.insert })).toBeDisabled();
    expect(lost.send.input).not.toHaveBeenCalled();
    keyboard();
    keyboard();
    expect(field()).toHaveValue("abc");

    // Another app for a moment: no line, no state, then back.
    setScreen({ connection: "connecting", frame: null }).state = null;
    rerender(view());
    setScreen({ state: inControl });
    rerender(view());
    expect(field()).toHaveValue("abc");

    setScreen({ state: { control: "agent", screen: "live" } });
    rerender(view());
    setScreen({ state: inControl });
    rerender(view());
    keyboard();
    expect(field()).toHaveValue("");
  });

  it("says in full screen, too, that somebody else has control", () => {
    setScreen({ state: { control: "other", screen: "live" } });
    renderLive();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    expect(screen.getByTestId("screen-fullscreen")).toHaveTextContent(WORDS.en.other);
  });

  it("a lost line: no layer, no button that does nothing, and one row of buttons in full screen", () => {
    setScreen({ state: { control: "you", screen: "live" }, connection: "lost" });
    renderLive();
    expect(screen.queryByTestId("screen-input")).toBeNull();
    expect(screen.getByRole("button", { name: en.conversation.screen.done })).toBeDisabled();
    expect(screen.getByTestId("screen-status")).toHaveTextContent(en.conversation.screen.lostYou);
    cleanup();
    setScreen({ state: { control: "you", screen: "live" }, connection: "open" });
    renderLive();
    fireEvent.click(screen.getByRole("button", { name: en.conversation.screen.fullscreen }));
    expect(screen.getAllByRole("button", { name: en.conversation.screen.done })).toHaveLength(1);
    expect(screen.getByTestId("screen-fullscreen")).toHaveTextContent(en.conversation.screen.passwordHint);
  });

  it("hides the agent dot while the person is in control", () => {
    setScreen({ state: { control: "agent", screen: "live" }, pointer: { x: 10, y: 20, click: false } });
    renderLive();
    expect(screen.getByTestId("screen-pointer")).toBeInTheDocument();
    cleanup();

    setScreen({ state: { control: "you", screen: "live" }, pointer: { x: 10, y: 20, click: false } });
    renderLive();
    expect(screen.queryByTestId("screen-pointer")).toBeNull();
  });

  it("keeps the watch-only variant without buttons", () => {
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <ScreenView frame="blob:live" state={makeState({ control: "you" })} pointer={{ x: 10, y: 20, click: false }} connection="open" />
      </NextIntlClientProvider>,
    );
    expect(screen.queryByRole("button", { name: WORDS.en.take })).toBeNull();
    expect(screen.queryByRole("button", { name: WORDS.en.done })).toBeNull();
    expect(screen.queryByRole("button", { name: WORDS.en.keyboard })).toBeNull();
    expect(screen.queryByTestId("screen-input")).toBeNull();
    expect(screen.getByRole("button", { name: en.conversation.screen.fullscreen })).toBeInTheDocument();
  });
});

describe("a computer that is not awake", () => {
  const renderAsleep = (locale: "en" | "de", asleep: boolean) =>
    render(
      <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
        <ScreenView chatId="chat-1" active awake={!asleep} asleep={asleep} actions={<button type="button">x</button>} />
      </NextIntlClientProvider>,
    );

  for (const locale of ["en", "de"] as const) {
    const words = (locale === "de" ? de : en).conversation.screen;
    it(`offers no take-over and says it sleeps, in short (${locale})`, () => {
      setScreen({ frame: null, state: { screen: "off", page: null } });
      renderAsleep(locale, true);
      expect(screen.queryByRole("button", { name: words.take })).toBeNull();
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.asleep);
      // Two lines at most beside the phone's buttons (about 40 letters a line).
      expect(words.asleep.length).toBeLessThanOrEqual(80);
      cleanup();
      setScreen({ frame: null, state: { screen: "off", page: null } });
      renderAsleep(locale, false);
      expect(screen.getByRole("button", { name: words.take })).toBeInTheDocument();
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.off);
      // Broken, switched off or gone: not awake, but no message wakes it.
      cleanup();
      setScreen({ frame: null, state: { screen: "off", page: null } });
      render(
        <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
          <ScreenView chatId="chat-1" active awake={false} actions={<button type="button">x</button>} />
        </NextIntlClientProvider>,
      );
      expect(screen.queryByRole("button", { name: words.take })).toBeNull();
      expect(screen.getByTestId("screen-status")).toHaveTextContent(words.off);
    });
  }

  it("a live picture can still be taken over", () => {
    setScreen();
    renderAsleep("en", true);
    expect(screen.getByRole("button", { name: en.conversation.screen.take })).toBeInTheDocument();
  });
});
