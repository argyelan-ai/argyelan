"use client";

/**
 * A chat's computer (ADR-121), in the side panel (package 1):
 * - from md up a column beside the conversation, the same height, with its own
 *   head (tabs, full screen, close) and a width the person drags;
 * - on a phone the Screen tab is the live picture above the conversation
 *   (`ComputerScreenStrip`, the same conversation and message field below);
 *   Files and Console stay a sheet.
 * Watching only watches: nothing here starts the browser.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconDots, IconMaximize, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Dialog, Popover, usePhone } from "@/components/foundation/Overlay";
import { TabPanel, Tabs } from "@/components/foundation/Tabs";
import { ResizeSeparator } from "@/components/shared/ResizeSeparator";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import type { ChatPlace } from "@/lib/chatCore/types";
import { closeComputer, openComputer, openResult, useComputerWindow, type ComputerResult, type ComputerTab, type ComputerView } from "@/lib/chatCore/computerWindow";
import {
  COMPUTER_PANEL_MIN,
  COMPUTER_PANEL_STEP,
  computerPanelMax,
  computerPanelWidth,
  currentSidebarWidth,
  loadComputerPanelWidth,
  panelFitsBeside,
  saveComputerPanelWidth,
  setSidebarYield,
  sidebarMustYield,
} from "@/lib/computerPanel";
import { cn } from "@/lib/utils";
import { ChatFilesPage } from "./ChatFilesPage";
import { ComputerPage } from "./ComputerPage";
import { ConsoleView } from "./ConsoleView";
import { ScreenView } from "./ScreenView";
import { usePlaceFiles } from "./usePlaceFiles";

const STROKE = 1.75;
/** Something else answers Escape first: a window, a menu, a list. */
const OTHER_LAYER = "[role=dialog], [role=alertdialog], [role=menu], [role=listbox]";

/** A layer that is on its way out (closing animation) no longer counts. */
const otherLayerOpen = () =>
  [...document.querySelectorAll(OTHER_LAYER)].some((el) => !el.closest("[data-ending-style], [data-closed], [hidden]"));

const asTab = (value: string): ComputerTab =>
  value === "result" || value === "files" || value === "console" ? value : "screen";

/** A tab chosen: the Result tab shows the result this window has, also the
 *  chat's newest one that was never opened yet. */
const choose = (chatId: string, win: ComputerView, value: string) =>
  value === "result" && win.result ? openResult(chatId, win.result.path) : openComputer(chatId, asTab(value));

const baseName = (path: string) => path.slice(path.lastIndexOf("/") + 1);

export interface ComputerWindowProps {
  chatId: string;
  place: ChatPlace | null;
  turnEnd: number;
  running: boolean;
  isAdmin: boolean;
  items?: TimelineItem[];
  /** Older entries of the conversation are not loaded. */
  more?: boolean;
  /** What the Result tab shows for a file; without it, the file's name. */
  result?: (result: ComputerResult) => ReactNode;
  /** The chat's newest result (below the files folder): the Result tab is
   *  there whenever the chat has one, also after a reload or a close. */
  newest?: string | null;
}

/** Esc closes the panel, after everything that lies above it, and never while
 *  the keys go to the computer's browser. */
function useEscCloses(open: boolean, onClose: () => void) {
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.repeat || event.isComposing || event.defaultPrevented) return;
      const target = event.target instanceof Element ? event.target : null;
      if (target?.closest('[data-testid="screen-input"]')) return;
      // A layer that holds the focus answers itself; from inside the panel the
      // panel is the top layer (a menu that just closed may still fade out).
      if (target?.closest(OTHER_LAYER)) return;
      if (!target?.closest("[data-computer-panel]") && otherLayerOpen()) return;
      onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
}

/** Focus goes back to where it came from (the ⋯ menu's button, the screen
 *  card); when that is gone, to the message field, and on a touch screen to
 *  the chat's ⋯ (the field would raise the keyboard).
 *  The cleanup runs before React takes the panel out of the page: the button
 *  that closed it still holds the focus there, so "inside what closes" counts
 *  as nowhere. */
export function useFocusReturn(open: boolean, root: React.RefObject<HTMLElement | null>) {
  const from = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!open) return;
    from.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const box = root.current;
    return () => {
      const back = from.current;
      from.current = null;
      const active = document.activeElement;
      const nowhere = !active || active === document.body || !active.isConnected || !!box?.contains(active);
      if (!nowhere) return;
      if (back && back !== document.body && back.isConnected && !box?.contains(back) && !back.closest("[data-computer-panel]")) return back.focus();
      const touch = window.matchMedia?.("(pointer: coarse)").matches === true;
      const next = touch
        ? document.querySelector<HTMLElement>('[data-testid="chat-header-more"]')
        : document.querySelector<HTMLElement>("[data-conversation] [data-composer] textarea");
      next?.focus();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per opening; the box is the one that was open
  }, [open]);
}

/** The computer runs: there can be a browser to take over. */
const awake = (place: ChatPlace) => place.state === "on" || place.state === "starting";
/** The computer rests and the next message wakes it: not when it is broken,
 *  switched off, gone, or its disk is full or cannot be read (then none starts). */
const asleep = (place: ChatPlace) => (place.state === "paused" || place.state === "off" || place.state === "new") && place.disk === null;

function ComputerMore({ chatId, place, isAdmin }: { chatId: string; place: ChatPlace; isAdmin: boolean }) {
  const t = useTranslations("conversation");
  const [open, setOpen] = useState(false);
  return (
    <Popover
      title={t("computer.title")}
      side="bottom"
      align="end"
      open={open}
      onOpenChange={setOpen}
      trigger={
        <Button variant="ghost" size="icon-sm" aria-label={t("computer.more")} title={t("computer.more")} data-testid="computer-more">
          <IconDots aria-hidden stroke={STROKE} />
        </Button>
      }
    >
      {open ? (
        <div className="-mx-3">
          <ComputerPage chatId={chatId} place={place} isAdmin={isAdmin} />
        </div>
      ) : null}
    </Popover>
  );
}

export function ComputerWindow(props: ComputerWindowProps) {
  const { chatId, place } = props;
  const phone = usePhone();
  const open = useComputerWindow(chatId);
  const newest = props.newest ?? null;
  const win = open && !open.result && newest ? { ...open, result: { path: newest } } : open;

  useEffect(() => () => closeComputer(), [chatId]);
  // Without a computer there is no window, and none may come back by itself.
  const gone = !place && !!win;
  useEffect(() => {
    if (gone) closeComputer();
  }, [gone]);

  if (!place || !win) return null;
  if (phone) return win.tab === "screen" ? null : <ComputerSheet {...props} place={place} win={win} />;
  return <ComputerPanel {...props} place={place} win={win} />;
}

function useTabs(win: ComputerView) {
  const t = useTranslations("conversation");
  return [
    // "Result" as in the approved picture; which file it is, on hover and in the line above it.
    ...(win.result ? [{ value: "result", label: <span title={baseName(win.result.path)}>{t("computer.result")}</span> }] : []),
    { value: "screen", label: t("screen.tab") },
    { value: "files", label: t("computerFiles.title") },
    { value: "console", label: t("screen.console") },
  ];
}

/** What shows the file fills the tab; its name stands in the view's own bar. */
function ResultSlot({ result, render }: { result: ComputerResult; render?: (result: ComputerResult) => ReactNode }) {
  if (render) return <div className="flex min-h-0 flex-1 flex-col [&>*]:min-h-0 [&>*]:flex-1">{render(result)}</div>;
  return (
    <p data-testid="result-name" title={result.path} className="truncate px-4 py-3 text-sm text-ui-muted-foreground">
      {baseName(result.path)}
    </p>
  );
}

/** Phone: Result, Files and Console as a sheet whose head is the one row of
 *  tabs and the close button; what the tab shows comes right under it. */
function ComputerSheet({ chatId, place, win, turnEnd, items = [], more = false, result }: ComputerWindowProps & { place: ChatPlace; win: ComputerView }) {
  const t = useTranslations("conversation");
  const common = useTranslations("common");
  const tabs = useTabs(win);
  const files = usePlaceFiles(chatId, win.tab === "files", turnEnd);
  void place;
  return (
    <Dialog
      open
      bare
      onOpenChange={(next) => {
        if (!next) closeComputer();
      }}
      title={t("computer.title")}
    >
      <Tabs
        items={tabs}
        value={win.tab}
        onValueChange={(value) => choose(chatId, win, value)}
        label={t("computer.title")}
        variant="pill"
        end={
          <Button variant="ghost" size="icon" aria-label={common("close")} title={common("close")} data-testid="computer-close" onClick={() => closeComputer()}>
            <IconX aria-hidden stroke={STROKE} />
          </Button>
        }
        headClassName="h-12 shrink-0 pr-1 pl-3"
        className="flex min-h-0 flex-col"
      >
        {win.result ? (
          <TabPanel value="result" className="flex h-[calc(100dvh-7rem)] min-h-0 flex-col hairline-t">
            <ResultSlot result={win.result} render={result} />
          </TabPanel>
        ) : null}
        <TabPanel value="files" className="hairline-t px-1 py-2">
          <ChatFilesPage chatId={chatId} files={files} reload={files.reload} />
        </TabPanel>
        <TabPanel value="console" className="hairline-t">
          <ConsoleView items={items} active={win.tab === "console"} more={more} />
        </TabPanel>
      </Tabs>
    </Dialog>
  );
}

/** The room the panel shares with the conversation (the box around both). */
function useRoom(panel: React.RefObject<HTMLElement | null>): number {
  const [room, setRoom] = useState(0);
  useLayoutEffect(() => {
    const box = panel.current?.parentElement;
    if (!box) return;
    const measure = () => setRoom(Math.round(box.getBoundingClientRect().width));
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    return () => observer.disconnect();
  }, [panel]);
  return room;
}

/** While the panel is open the chat list steps aside when the window is too
 *  narrow for list, conversation and panel; it comes back on closing. */
function useSidebarYield() {
  useEffect(() => {
    const decide = () => setSidebarYield(sidebarMustYield(window.innerWidth, currentSidebarWidth(window.innerWidth)));
    decide();
    window.addEventListener("resize", decide);
    return () => {
      window.removeEventListener("resize", decide);
      setSidebarYield(false);
    };
  }, []);
}

/** From md up: a column beside the conversation. */
function ComputerPanel({ chatId, place, win, turnEnd, running, isAdmin, items = [], more = false, result }: ComputerWindowProps & { place: ChatPlace; win: ComputerView }) {
  const t = useTranslations("conversation");
  const common = useTranslations("common");
  const shell = useTranslations("shell");
  const tabs = useTabs(win);
  const files = usePlaceFiles(chatId, win.tab === "files", turnEnd);
  const ref = useRef<HTMLElement>(null);
  const fullscreenButton = useRef<HTMLButtonElement>(null);
  const room = useRoom(ref);
  const [wanted, setWanted] = useState<number | null>(() => loadComputerPanelWidth());
  const [fullscreen, setFullscreen] = useState(false);
  const [picture, setPicture] = useState(false);
  const width = computerPanelWidth(wanted, room);
  // Not even without the list: the panel lies over the conversation.
  const over = room > 0 && !panelFitsBeside(room);
  const close = useCallback(() => closeComputer(), []);

  useSidebarYield();
  useEscCloses(!fullscreen, close);
  useFocusReturn(true, ref);
  useEffect(() => {
    if (win.tab !== "screen") setFullscreen(false);
  }, [win.tab]);

  // Focus into the panel on opening, on its chosen tab: keyboard people land there.
  useEffect(() => {
    ref.current?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll: true });
  }, []);

  const head = (
    <>
      <ComputerMore chatId={chatId} place={place} isAdmin={isAdmin} />
      {win.tab === "screen" ? (
        <Button
          ref={fullscreenButton}
          variant="ghost"
          size="icon-sm"
          disabled={!picture}
          aria-label={t("screen.fullscreen")}
          title={t("screen.fullscreen")}
          data-testid="computer-fullscreen"
          onClick={() => setFullscreen(true)}
        >
          <IconMaximize aria-hidden stroke={STROKE} />
        </Button>
      ) : null}
      <Button variant="ghost" size="icon-sm" aria-label={common("close")} title={common("close")} data-testid="computer-close" onClick={close}>
        <IconX aria-hidden stroke={STROKE} />
      </Button>
    </>
  );

  return (
    <aside
      ref={ref}
      aria-label={t("computer.title")}
      data-computer-panel
      data-esc-open
      data-over={over || undefined}
      className={cn("relative flex h-full min-h-0 shrink-0 flex-col hairline-l bg-ui-background", over && "absolute inset-y-0 right-0 z-20")}
      style={{ width: over ? Math.min(width, room) : width }}
    >
      <ResizeSeparator
        width={width}
        min={COMPUTER_PANEL_MIN}
        max={computerPanelMax(room)}
        step={COMPUTER_PANEL_STEP}
        grows="left"
        label={t("computer.resize")}
        hint={shell("resizeSidebarHint")}
        onResize={setWanted}
        onCommit={saveComputerPanelWidth}
        onReset={() => {
          setWanted(null);
          saveComputerPanelWidth(null);
        }}
        testId="computer-resize-handle"
        className="absolute inset-y-0 -left-1 z-10 w-2"
        lineClassName="inset-y-6 left-1 w-0.5 -translate-x-1/2 rounded-full bg-transparent group-hover:bg-ui-ring group-focus-visible:bg-ui-primary group-active:bg-ui-primary"
      />
      <Tabs
        items={tabs}
        value={win.tab}
        onValueChange={(value) => choose(chatId, win, value)}
        label={t("computer.title")}
        variant="pill"
        end={head}
        headClassName="h-12 shrink-0 hairline-b pr-2 pl-3"
        className="flex min-h-0 flex-1 flex-col"
      >
        {win.result ? (
          <TabPanel value="result" className="flex min-h-0 flex-1 flex-col">
            <ResultSlot result={win.result} render={result} />
          </TabPanel>
        ) : null}
        <TabPanel value="screen" className="flex min-h-0 flex-1 flex-col">
          <ScreenView
            chatId={chatId}
            active={win.tab === "screen"}
            running={running}
            mayRestart={isAdmin}
            awake={awake(place)}
            asleep={asleep(place)}
            layout="panel"
            fullscreen={{ open: fullscreen, onOpenChange: setFullscreen, trigger: fullscreenButton }}
            onPicture={setPicture}
          />
        </TabPanel>
        <TabPanel value="files" className="min-h-0 flex-1 overflow-y-auto px-1 py-3">
          <ChatFilesPage chatId={chatId} files={files} reload={files.reload} />
        </TabPanel>
        <TabPanel value="console" className="flex min-h-0 flex-1 flex-col">
          <ConsoleView items={items} active={win.tab === "console"} more={more} />
        </TabPanel>
      </Tabs>
    </aside>
  );
}

/**
 * Phone, Screen tab: the live picture above the conversation, which stays the
 * same one below it (same thread, same message field, same draft). The picture
 * is never taller than a share of the view, so the keyboard covers neither the
 * picture nor the field.
 */
export function ComputerScreenStrip({ chatId, place, running, isAdmin }: { chatId: string; place: ChatPlace | null; running: boolean; isAdmin: boolean }) {
  const t = useTranslations("conversation");
  const common = useTranslations("common");
  const phone = usePhone();
  const win = useComputerWindow(chatId);
  const shown = phone && !!place && win?.tab === "screen";
  const close = useCallback(() => closeComputer(), []);
  const box = useRef<HTMLDivElement>(null);
  useEscCloses(shown, close);
  useFocusReturn(shown, box);
  if (!shown || !place) return null;
  return (
    <div ref={box} data-computer-panel data-esc-open data-testid="computer-strip" role="region" aria-label={t("computer.title")} className="shrink-0 hairline-b">
      <ScreenView
        chatId={chatId}
        active
        running={running}
        mayRestart={isAdmin}
        awake={awake(place)}
        asleep={asleep(place)}
        fit="30cqh"
        actions={
          <>
            <ComputerMore chatId={chatId} place={place} isAdmin={isAdmin} />
            <Button variant="ghost" size="icon-sm" aria-label={common("close")} title={common("close")} data-testid="computer-close" onClick={close}>
              <IconX aria-hidden stroke={STROKE} />
            </Button>
          </>
        }
      />
    </div>
  );
}
