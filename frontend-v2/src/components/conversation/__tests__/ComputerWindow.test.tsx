import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import type { ChatPlace } from "@/lib/chatCore/types";
import { closeComputer, openComputer, openResult, useComputerWindow } from "@/lib/chatCore/computerWindow";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { DevicesProvider } from "@/components/devices/DevicesProvider";

vi.unmock("next-intl");

const screenCalls = vi.hoisted(() => [] as { chatId: string; active: boolean }[]);

const LIVE = {
  frame: "blob:live",
  state: { screen: "live" as const, reason: null, width: 1280, height: 800, page: null, control: "agent" as const },
  pointer: null,
  connection: "open" as const,
};
const drawn = vi.hoisted(() => ({ live: false, off: false }));
const OFF = {
  frame: null,
  state: { screen: "off" as const, reason: null, width: 1280, height: 800, page: null, control: "agent" as const },
  pointer: null,
  connection: "open" as const,
  send: { take: () => {}, done: () => {}, input: () => {} },
};

vi.mock("../useScreen", () => ({
  useScreen: (chatId: string, active: boolean) => {
    screenCalls.push({ chatId, active });
    if (drawn.live) return LIVE;
    if (drawn.off) return OFF;
    return { frame: null, state: null, pointer: null, connection: "closed" as const };
  },
}));

vi.mock("../usePlaceFiles", () => ({
  usePlaceFiles: () => ({ status: "ready", list: { files: [], truncated: false }, reason: null, reload: () => {} }),
}));

const { NextIntlClientProvider } = await import("next-intl");
const { ComputerWindow, ComputerScreenStrip } = await import("../ComputerWindow");
const { setSidebarYield, useSidebarYield, COMPUTER_PANEL_WIDTH_KEY } = await import("@/lib/computerPanel");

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

function YieldProbe() {
  return <span data-testid="yield">{useSidebarYield() ? "aside" : "shown"}</span>;
}

function setWidth(width: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: width });
}

beforeEach(() => {
  closeComputer();
  setSidebarYield(false);
  setWidth(1440);
  window.localStorage.clear();
  screenCalls.length = 0;
  drawn.live = false;
  drawn.off = false;
  setPhone(false);
});

afterEach(() => {
  closeComputer();
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ComputerWindow", () => {
  it.each(["screen", "files"] as const)("opens on the requested tab: %s", async (tab) => {
    openComputer("c1", tab);
    renderWindow();
    const dialog = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    const label = tab === "screen" ? en.conversation.screen.tab : en.conversation.computerFiles.title;
    expect(within(dialog).getByRole("tab", { name: label })).toHaveAttribute("aria-selected", "true");
  });

  it("draws nothing without a place or without a window for this chat", () => {
    openComputer("c1", "screen");
    renderWindow({ place: null });
    expect(screen.queryByRole("complementary")).toBeNull();
    cleanup();
    closeComputer();
    openComputer("other", "screen");
    renderWindow({ chatId: "c1" });
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("switching to Files closes the screen's socket", async () => {
    openComputer("c1", "screen");
    renderWindow({ running: true });
    const dialog = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(screenCalls.at(-1)).toEqual({ chatId: "c1", active: true });
    await userEvent.click(within(dialog).getByRole("tab", { name: en.conversation.computerFiles.title }));
    await waitFor(() => expect(screenCalls.at(-1)).toEqual({ chatId: "c1", active: false }));
  });

  it("closes when the chat id changes and when the component goes away", async () => {
    openComputer("c1", "screen");
    const probe = render(<Probe chatId="c2" />);
    const { rerender, view } = renderWindow({ chatId: "c1" });
    expect(await screen.findByRole("complementary", { name: en.conversation.computer.title })).toBeInTheDocument();
    rerender({ chatId: "c2", place: place(), turnEnd: 0, running: false, isAdmin: true });
    await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
    expect(probe.getByTestId("probe")).toHaveTextContent("closed");

    closeComputer();
    openComputer("c2", "files");
    rerender({ chatId: "c2", place: place(), turnEnd: 0, running: false, isAdmin: true });
    expect(await screen.findByRole("complementary", { name: en.conversation.computer.title })).toBeInTheDocument();
    expect(probe.getByTestId("probe")).toHaveTextContent("files");
    view.unmount();
    await waitFor(() => expect(probe.getByTestId("probe")).toHaveTextContent("closed"));
  });

  it("does not come back by itself after the computer was gone", async () => {
    openComputer("c1", "screen");
    const { rerender } = renderWindow({ chatId: "c1" });
    await screen.findByRole("complementary");
    rerender({ chatId: "c1", place: null, turnEnd: 0, running: false, isAdmin: true });
    await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
    rerender({ chatId: "c1", place: place(), turnEnd: 0, running: false, isAdmin: true });
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("a non-admin sees no switches; an admin does: behind the panel's ⋯, not under the picture", async () => {
    openComputer("c1", "screen");
    renderWindow({ isAdmin: false });
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(within(panel).queryByText(en.conversation.computer.states.on)).toBeNull();
    await userEvent.click(within(panel).getByRole("button", { name: en.conversation.computer.more }));
    const page = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(within(page).getByText(en.conversation.computer.states.on)).toBeInTheDocument();
    expect(within(page).queryByRole("switch")).toBeNull();
    expect(within(page).queryByTestId("computer-turn-off")).toBeNull();
    cleanup();
    closeComputer();
    openComputer("c1", "screen");
    renderWindow({ isAdmin: true });
    const admin = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    await userEvent.click(within(admin).getByRole("button", { name: en.conversation.computer.more }));
    const adminPage = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(within(adminPage).getByRole("switch", { name: en.conversation.computer.github })).toBeInTheDocument();
  });

  for (const locale of ["en", "de"] as const) {
    const catalog = locale === "de" ? de : en;

    it(`shows title, tabs and the watching sentence in ${locale}`, async () => {
      drawn.live = true;
      openComputer("c1", "screen");
      renderWindow({ running: true }, locale);
      const dialog = await screen.findByRole("complementary", { name: catalog.conversation.computer.title });
      expect(within(dialog).getByRole("tab", { name: catalog.conversation.screen.tab })).toBeInTheDocument();
      expect(within(dialog).getByRole("tab", { name: catalog.conversation.computerFiles.title })).toBeInTheDocument();
      expect(within(dialog).getByText(catalog.conversation.screen.watching)).toBeInTheDocument();
      expect(within(dialog).getByRole("button", { name: catalog.conversation.computer.more })).toHaveAttribute("title", catalog.conversation.computer.more);
    });
  }
});

describe("the computer panel beside the chat", () => {
  it("is a column with its own head: tabs, ⋯, full screen and close; close closes it", async () => {
    drawn.live = true;
    openComputer("c1", "screen");
    const probe = render(<Probe chatId="c1" />);
    renderWindow({ running: true });
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(screen.queryByRole("dialog")).toBeNull();
    // The ⋯ has its own name and tooltip: never the panel's (or the head button's) name.
    const more = within(panel).getByRole("button", { name: en.conversation.computer.more });
    expect(more).toHaveAttribute("title", en.conversation.computer.more);
    expect(within(panel).queryByRole("button", { name: en.conversation.computer.title })).toBeNull();
    expect(within(panel).getByTestId("computer-fullscreen")).toBeEnabled();
    expect(within(panel).getByTestId("computer-resize-handle")).toHaveAttribute("role", "separator");
    await userEvent.click(within(panel).getByTestId("computer-close"));
    expect(probe.getByTestId("probe")).toHaveTextContent("closed");
  });

  it("full screen waits for a picture, and only the Screen tab has it", async () => {
    openComputer("c1", "screen");
    renderWindow();
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(within(panel).getByTestId("computer-fullscreen")).toBeDisabled();
    await userEvent.click(within(panel).getByRole("tab", { name: en.conversation.computerFiles.title }));
    await waitFor(() => expect(within(panel).queryByTestId("computer-fullscreen")).toBeNull());
  });

  it("Escape closes full screen first, then the panel", async () => {
    drawn.live = true;
    openComputer("c1", "screen");
    const probe = render(<Probe chatId="c1" />);
    renderWindow({ running: true });
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    await userEvent.click(within(panel).getByTestId("computer-fullscreen"));
    expect(await screen.findByTestId("screen-fullscreen")).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("screen-fullscreen")).toBeNull());
    expect(probe.getByTestId("probe")).toHaveTextContent("screen");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(probe.getByTestId("probe")).toHaveTextContent("closed"));
  });

  it("asks for devices only when the computer's options are opened", async () => {
    openComputer("c1", "screen");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/devices")) return new Response("[]", { status: 200 });
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <QueryClientProvider client={qc}>
          <DevicesProvider><ComputerWindow chatId="c1" place={place()} turnEnd={0} running={false} isAdmin /></DevicesProvider>
        </QueryClientProvider>
      </NextIntlClientProvider>,
    );
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/v1/devices"))).toHaveLength(0);
    await userEvent.click(within(panel).getByRole("button", { name: en.conversation.computer.more }));
    await screen.findByRole("dialog", { name: en.conversation.computer.title });
    await waitFor(() => expect(fetchMock.mock.calls.filter(([u]) => String(u).endsWith("/api/v1/devices")).length).toBeGreaterThan(0));
  });

  it("the computer options ask nothing while closed and stop polling after closing", async () => {
    openComputer("c1", "screen");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    let gets = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/devices")) {
        gets++;
        return new Response("[]", { status: 200 });
      }
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <QueryClientProvider client={qc}>
          <DevicesProvider><ComputerWindow chatId="c1" place={place()} turnEnd={0} running={false} isAdmin /></DevicesProvider>
        </QueryClientProvider>
      </NextIntlClientProvider>,
    );
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    const panel = screen.getByRole("complementary", { name: en.conversation.computer.title });
    expect(gets).toBe(0);
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(gets).toBe(0);
    const more = within(panel).getByRole("button", { name: en.conversation.computer.more });
    await act(async () => { fireEvent.click(more); await vi.advanceTimersByTimeAsync(100); });
    expect(screen.getByRole("dialog", { name: en.conversation.computer.title })).toBeTruthy();
    expect(gets).toBeGreaterThan(0);
    const opened = gets;
    await act(async () => { await vi.advanceTimersByTimeAsync(15_500); });
    expect(gets).toBe(opened + 1);
    await act(async () => { fireEvent.click(more); await vi.advanceTimersByTimeAsync(100); });
    expect(screen.queryByRole("dialog", { name: en.conversation.computer.title })).toBeNull();
    const closed = gets;
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(gets).toBe(closed);
  });

  it("the Result tab is there only with a result, and shows it through the slot", async () => {
    openComputer("c1", "screen");
    const { rerender } = renderWindow();
    const panel = await screen.findByRole("complementary", { name: en.conversation.computer.title });
    expect(within(panel).queryByRole("tab", { name: en.conversation.computer.result })).toBeNull();
    act(() => openResult("c1", "site/index.html"));
    rerender();
    const tab = await within(panel).findByRole("tab", { name: en.conversation.computer.result });
    expect(tab).toHaveAttribute("aria-selected", "true");
    expect(within(panel).getByText("index.html")).toBeInTheDocument();
    // Another tab and back: the result stays a tab of this chat.
    await userEvent.click(within(panel).getByRole("tab", { name: en.conversation.computerFiles.title }));
    await userEvent.click(within(panel).getByRole("tab", { name: en.conversation.computer.result }));
    expect(within(panel).getByText("index.html")).toBeInTheDocument();
  });

  it("the Result tab in German", async () => {
    openResult("c1", "a.svg");
    renderWindow({}, "de");
    const panel = await screen.findByRole("complementary", { name: de.conversation.computer.title });
    expect(within(panel).getByRole("tab", { name: de.conversation.computer.result })).toHaveAttribute("aria-selected", "true");
  });

  it("a narrow window puts the chat list aside while the panel is open, and back on closing", async () => {
    setWidth(900);
    const probe = render(<YieldProbe />);
    openComputer("c1", "files");
    renderWindow();
    await screen.findByRole("complementary");
    expect(probe.getByTestId("yield")).toHaveTextContent("aside");
    act(() => closeComputer());
    await waitFor(() => expect(probe.getByTestId("yield")).toHaveTextContent("shown"));
  });

  it("a wide window keeps the chat list, and the person's list width is not touched", async () => {
    setWidth(1440);
    window.localStorage.setItem("mc.sidebar.width", "320");
    const probe = render(<YieldProbe />);
    openComputer("c1", "files");
    renderWindow();
    await screen.findByRole("complementary");
    expect(probe.getByTestId("yield")).toHaveTextContent("shown");
    expect(window.localStorage.getItem("mc.sidebar.width")).toBe("320");
  });

  it("its width is remembered on this device: a key step stores it", async () => {
    window.localStorage.setItem(COMPUTER_PANEL_WIDTH_KEY, "500");
    openComputer("c1", "files");
    renderWindow();
    const panel = await screen.findByRole("complementary");
    expect(panel.style.width).toBe("500px");
    const handle = within(panel).getByTestId("computer-resize-handle");
    handle.focus();
    await userEvent.keyboard("{ArrowLeft}");
    expect(window.localStorage.getItem(COMPUTER_PANEL_WIDTH_KEY)).toBe("516");
    expect(panel.style.width).toBe("516px");
  });
});

describe("on a phone", () => {
  function renderStrip(locale: "en" | "de" = "en") {
    return render(
      <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
        <ComputerScreenStrip chatId="c1" place={place()} running isAdmin />
        <ComputerWindow chatId="c1" place={place()} turnEnd={0} running isAdmin />
      </NextIntlClientProvider>,
    );
  }

  for (const locale of ["en", "de"] as const) {
    it(`the Screen tab is the picture in the page, no window (${locale})`, async () => {
      const catalog = locale === "de" ? de : en;
      setPhone(true);
      drawn.live = true;
      openComputer("c1", "screen");
      renderStrip(locale);
      const strip = await screen.findByRole("region", { name: catalog.conversation.computer.title });
      expect(within(strip).getByRole("img", { name: catalog.conversation.screen.screenAlt })).toBeInTheDocument();
      // One short word in the phone's row, not the sentence.
      expect(within(strip).getByTestId("screen-status")).toHaveTextContent(catalog.conversation.screen.live);
      expect(within(strip).getByRole("button", { name: catalog.conversation.screen.fullscreen })).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screenCalls.at(-1)).toEqual({ chatId: "c1", active: true });
      await userEvent.click(within(strip).getByRole("button", { name: catalog.common.close }));
      await waitFor(() => expect(screen.queryByRole("region", { name: catalog.conversation.computer.title })).toBeNull());
    });
  }

  it("the picture is never taller than a share of the view", async () => {
    setPhone(true);
    drawn.live = true;
    openComputer("c1", "screen");
    renderStrip();
    const picture = await screen.findByTestId("screen-picture");
    // jsdom drops container units; the browser run checks the drawn size.
    expect(picture).toHaveAttribute("data-fit", "30cqh");
  });

  it("closing the picture gives the focus to the chat's ⋯, never to nowhere (no keyboard popping up)", async () => {
    setPhone(true);
    const media = window.matchMedia;
    Object.defineProperty(window, "matchMedia", { configurable: true, writable: true, value: (q: string) => ({ ...media(q), matches: q.includes("max-width") || q.includes("coarse") }) });
    drawn.live = true;
    openComputer("c1", "screen");
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <button type="button" data-testid="chat-header-more">more</button>
        <div data-conversation><div data-composer><textarea aria-label="field" /></div></div>
        <ComputerScreenStrip chatId="c1" place={place()} running isAdmin />
      </NextIntlClientProvider>,
    );
    const strip = await screen.findByRole("region", { name: en.conversation.computer.title });
    const close = within(strip).getByTestId("computer-close");
    close.focus();
    await userEvent.click(close);
    await waitFor(() => expect(screen.queryByRole("region", { name: en.conversation.computer.title })).toBeNull());
    expect(document.activeElement).toBe(screen.getByTestId("chat-header-more"));
  });

  it("Files and Console stay a sheet", async () => {
    setPhone(true);
    openComputer("c1", "files");
    renderStrip();
    const sheet = await screen.findByRole("dialog", { name: en.conversation.computer.title });
    expect(within(sheet).getByRole("tab", { name: en.conversation.computerFiles.title })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("region", { name: en.conversation.computer.title })).toBeNull();
    // Back to the screen: the sheet goes, the picture comes into the page.
    await userEvent.click(within(sheet).getByRole("tab", { name: en.conversation.screen.tab }));
    await screen.findByRole("region", { name: en.conversation.computer.title });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: en.conversation.computer.title })).toBeNull());
  });
});

describe("what the screen line says of a computer that is not awake", () => {
  // Only a resting computer is woken by the next message; nothing is taken
  // over where no computer runs.
  const CASES: { name: string; place: Partial<ChatPlace>; says: "asleep" | "off"; take: boolean }[] = [
    { name: "paused", place: { state: "paused" }, says: "asleep", take: false },
    { name: "off", place: { state: "off" }, says: "asleep", take: false },
    { name: "new", place: { state: "new" }, says: "asleep", take: false },
    { name: "off with a full disk", place: { state: "off", disk: "low" }, says: "off", take: false },
    { name: "off with an unreadable disk", place: { state: "off", disk: "unknown" }, says: "off", take: false },
    { name: "paused with an unreadable disk", place: { state: "paused", disk: "unknown" }, says: "off", take: false },
    { name: "failed", place: { state: "failed" }, says: "off", take: false },
    { name: "disabled", place: { state: "disabled" }, says: "off", take: false },
    { name: "gone", place: { state: "gone" }, says: "off", take: false },
    { name: "on", place: { state: "on" }, says: "off", take: true },
    { name: "starting", place: { state: "starting" }, says: "off", take: true },
  ];
  for (const locale of ["en", "de"] as const) {
    const words = (locale === "de" ? de : en).conversation.screen;
    for (const c of CASES) {
      for (const where of ["panel", "phone strip"] as const) {
        it(`${c.name}, ${where} (${locale})`, () => {
          drawn.off = true;
          setPhone(where === "phone strip");
          openComputer("c1", "screen");
          const at = place(c.place);
          render(
            <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
              {where === "panel" ? <ComputerWindow chatId="c1" place={at} turnEnd={0} running={false} isAdmin /> : <ComputerScreenStrip chatId="c1" place={at} running={false} isAdmin />}
            </NextIntlClientProvider>,
          );
          expect(screen.getByTestId("screen-status")).toHaveTextContent(words[c.says]);
          expect(screen.queryAllByRole("button", { name: words.take })).toHaveLength(c.take ? 1 : 0);
        });
      }
    }
  }
});
