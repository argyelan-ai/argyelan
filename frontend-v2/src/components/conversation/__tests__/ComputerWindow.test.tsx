import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import type { ChatPlace } from "@/lib/chatCore/types";
import { closeComputer, openComputer, useComputerWindow } from "@/lib/chatCore/computerWindow";

vi.unmock("next-intl");

const screenCalls = vi.hoisted(() => [] as { chatId: string; active: boolean }[]);

const LIVE = {
  frame: "blob:live",
  state: { screen: "live" as const, reason: null, width: 1280, height: 800, page: null, control: "agent" as const },
  pointer: null,
  connection: "open" as const,
};
const drawn = vi.hoisted(() => ({ live: false }));

vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    screenCalls.push({ chatId, active });
    if (drawn.live) return LIVE;
    return { frame: null, state: null, pointer: null, connection: "closed" as const };
  },
}));

vi.mock("../usePlaceFiles", () => ({
  usePlaceFiles: () => ({ status: "ready", list: { files: [], truncated: false }, reason: null, reload: () => {} }),
}));

const { NextIntlClientProvider } = await import("next-intl");
const { ComputerWindow } = await import("../ComputerWindow");

const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({
  state: "on",
  waiting: 0,
  full: null,
  working: null,
  disk: null,
  github: false,
  renewedAt: null,
  installing: null,
  ...more,
});

function setPhone(phone: boolean) {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (q: string) => ({
      matches: phone && q.includes("max-width"),
      media: q,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    }),
  });
}

function renderWindow(
  props: Partial<{ chatId: string; place: ChatPlace | null; turnEnd: number; running: boolean; isAdmin: boolean }> = {},
  locale: "en" | "de" = "en",
) {
  const all = { chatId: "c1", place: place(), turnEnd: 0, running: false, isAdmin: true, ...props };
  const ui = (next = all) => (
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ComputerWindow {...next} />
    </NextIntlClientProvider>
  );
  const view = render(ui());
  return { view, rerender: (next = all) => view.rerender(ui(next)) };
}

function Probe({ chatId }: { chatId: string }) {
  const open = useComputerWindow(chatId);
  return <span data-testid="probe">{open ? open.tab : "closed"}</span>;
}

beforeEach(() => {
  closeComputer();
  screenCalls.length = 0;
  drawn.live = false;
  setPhone(false);
});

afterEach(() => {
  closeComputer();
  cleanup();
  vi.restoreAllMocks();
});

describe("ComputerWindow", () => {
  it.each(["screen", "files"] as const)("opens on the requested tab: %s", async (tab) => {
    openComputer("c1", tab);
    renderWindow();
    const dialog = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    const label = tab === "screen" ? en.conversation.screen.tab : en.conversation.computerFiles.title;
    expect(within(dialog).getByRole("tab", { name: label })).toHaveAttribute("aria-selected", "true");
  });

  it("draws nothing without a place or without a window for this chat", () => {
    openComputer("c1", "screen");
    renderWindow({ place: null });
    expect(screen.queryByRole("dialog")).toBeNull();
    cleanup();
    closeComputer();
    openComputer("other", "screen");
    renderWindow({ chatId: "c1" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("switching to Files closes the screen's socket", async () => {
    openComputer("c1", "screen");
    renderWindow({ running: true });
    const dialog = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(screenCalls.at(-1)).toEqual({ chatId: "c1", active: true });
    await userEvent.click(within(dialog).getByRole("tab", { name: en.conversation.computerFiles.title }));
    await waitFor(() => expect(screenCalls.at(-1)).toEqual({ chatId: "c1", active: false }));
  });

  it("closes when the chat id changes and when the component goes away", async () => {
    openComputer("c1", "screen");
    const probe = render(<Probe chatId="c2" />);
    const { rerender, view } = renderWindow({ chatId: "c1" });
    expect(await screen.findByRole("dialog", { name: en.conversation.computer.title })).toBeInTheDocument();
    rerender({ chatId: "c2", place: place(), turnEnd: 0, running: false, isAdmin: true });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(probe.getByTestId("probe")).toHaveTextContent("closed");

    closeComputer();
    openComputer("c2", "files");
    rerender({ chatId: "c2", place: place(), turnEnd: 0, running: false, isAdmin: true });
    expect(await screen.findByRole("dialog", { name: en.conversation.computer.title })).toBeInTheDocument();
    expect(probe.getByTestId("probe")).toHaveTextContent("files");
    view.unmount();
    await waitFor(() => expect(probe.getByTestId("probe")).toHaveTextContent("closed"));
  });

  it("does not come back by itself after the computer was gone", async () => {
    openComputer("c1", "screen");
    const { rerender } = renderWindow({ chatId: "c1" });
    await screen.findByRole("dialog");
    rerender({ chatId: "c1", place: null, turnEnd: 0, running: false, isAdmin: true });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    rerender({ chatId: "c1", place: place(), turnEnd: 0, running: false, isAdmin: true });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a non-admin sees no switches; an admin does", async () => {
    openComputer("c1", "screen");
    renderWindow({ isAdmin: false });
    const dialog = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(within(dialog).queryByRole("switch")).toBeNull();
    expect(within(dialog).queryByTestId("computer-turn-off")).toBeNull();
    cleanup();
    closeComputer();
    openComputer("c1", "screen");
    renderWindow({ isAdmin: true });
    const admin = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(within(admin).getByRole("switch", { name: en.conversation.computer.github })).toBeInTheDocument();
  });

  for (const locale of ["en", "de"] as const) {
    const catalog = locale === "de" ? de : en;

    it(`shows title, tabs and the watching sentence in ${locale}`, async () => {
      drawn.live = true;
      openComputer("c1", "screen");
      renderWindow({ running: true }, locale);
      const dialog = await screen.findByRole("dialog", { name: catalog.conversation.computer.title });
      expect(within(dialog).getByRole("tab", { name: catalog.conversation.screen.tab })).toBeInTheDocument();
      expect(within(dialog).getByRole("tab", { name: catalog.conversation.computerFiles.title })).toBeInTheDocument();
      expect(within(dialog).getByText(catalog.conversation.screen.watching)).toBeInTheDocument();
    });
  }
});

