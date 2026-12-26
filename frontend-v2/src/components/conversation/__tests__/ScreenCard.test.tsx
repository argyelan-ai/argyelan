import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ScreenState } from "@/lib/chatCore/screen";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");

const hook = vi.hoisted(() => ({
  calls: [] as { chatId: string; active: boolean }[],
  frame: null as string | null,
  state: null as ScreenState | null,
  pointer: null as { x: number; y: number; click: boolean } | null,
  connection: "open" as "connecting" | "open" | "lost" | "closed",
}));

vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    hook.calls.push({ chatId, active });
    return { frame: hook.frame, state: hook.state, pointer: hook.pointer, connection: hook.connection };
  },
}));

const { NextIntlClientProvider } = await import("next-intl");
const { ScreenCard } = await import("../ScreenCard");
const { closeComputer, useComputerWindow } = await import("@/lib/chatCore/computerWindow");

const live = (more: Partial<ScreenState> = {}): ScreenState => ({
  screen: "live",
  reason: null,
  width: 1280,
  height: 720,
  page: null,
  control: "agent",
  ...more,
});

function Probe({ chatId }: { chatId: string }) {
  const win = useComputerWindow(chatId);
  return <span data-testid="probe">{win ? win.tab : "closed"}</span>;
}

function show(on: boolean, locale: "en" | "de" = "en") {
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ScreenCard chatId="c1" on={on} />
      <Probe chatId="c1" />
    </NextIntlClientProvider>,
  );
}

beforeEach(() => {
  closeComputer();
  hook.calls.length = 0;
  hook.frame = null;
  hook.state = null;
  hook.pointer = null;
  hook.connection = "open";
});

afterEach(() => {
  closeComputer();
  cleanup();
  vi.restoreAllMocks();
});

describe("ScreenCard", () => {
  it("shows the live picture with its pointer dot and opens the computer window on Screen", () => {
    hook.frame = "blob:live";
    hook.state = live();
    hook.pointer = { x: 0.25, y: 0.75, click: false };
    show(true);

    const card = screen.getByRole("button", { name: en.conversation.screen.watch });
    expect(card).toHaveClass("w-full", "rounded-xl", "hairline");
    expect(screen.getByRole("img", { name: en.conversation.screen.screenAlt })).toHaveAttribute("src", "blob:live");
    expect(screen.getByTestId("screen-pointer")).toHaveStyle({ left: "25%", top: "75%" });
    expect(card).toHaveTextContent(en.conversation.screen.live);
    expect(card).toHaveTextContent(en.conversation.screen.its);
    expect(card.querySelector(".bg-ui-ok")).not.toBeNull();
    expect(hook.calls.at(-1)).toEqual({ chatId: "c1", active: true });

    hook.calls.length = 0;
    fireEvent.click(card);
    expect(screen.getByTestId("probe")).toHaveTextContent("screen");
    expect(hook.calls.at(-1)).toEqual({ chatId: "c1", active: false });
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
  });

  it("an old picture never says Live: dimmed while the line is lost, gone when it closed for good", () => {
    hook.frame = "blob:old";
    hook.state = live();
    hook.connection = "lost";
    show(true);
    expect(screen.queryByTestId("screen-card-live")).toBeNull();
    expect(screen.getByRole("img", { name: en.conversation.screen.screenAlt })).toHaveClass("opacity-40");
    expect(screen.getByRole("button", { name: en.conversation.screen.watch })).toHaveTextContent(en.conversation.screen.lost);
    cleanup();
    hook.connection = "closed";
    show(true);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
  });

  it("draws nothing unless on, live and a frame are all there", () => {
    hook.frame = "blob:live";
    hook.state = live();
    show(false);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
    expect(hook.calls.at(-1)).toEqual({ chatId: "c1", active: false });
    cleanup();

    hook.calls.length = 0;
    hook.frame = null;
    hook.state = live();
    show(true);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
    cleanup();

    hook.calls.length = 0;
    hook.frame = "blob:live";
    hook.state = live({ screen: "off" });
    show(true);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
    cleanup();

    hook.calls.length = 0;
    hook.frame = "blob:live";
    hook.state = null;
    show(true);
    expect(screen.queryByRole("button", { name: en.conversation.screen.watch })).toBeNull();
  });

  for (const locale of ["en", "de"] as const) {
    const catalog = locale === "de" ? de : en;

    it(`speaks its labels in ${locale}`, () => {
      hook.frame = "blob:live";
      hook.state = live();
      show(true, locale);
      const card = screen.getByRole("button", { name: catalog.conversation.screen.watch });
      expect(card).toHaveTextContent(catalog.conversation.screen.live);
      expect(card).toHaveTextContent(catalog.conversation.screen.its);
      expect(screen.getByRole("img", { name: catalog.conversation.screen.screenAlt })).toBeInTheDocument();
    });
  }
});
