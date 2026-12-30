"use client";

import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { IconKeyboard, IconLock, IconMaximize, IconMessagePlus, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { LineButton } from "./LineButton";
import { useAppStore } from "@/lib/store";
import { cn } from "@/lib/utils";
import { fullscreenLayout, type ScreenPointer, type ScreenRefused, type ScreenState } from "@/lib/chatCore/screen";
import { PointerDot } from "./PointerDot";
import { ScreenInput } from "./ScreenInput";
import { ScreenKeyboard } from "./ScreenKeyboard";
import { useScreen, type ScreenAsking, type ScreenConnection, type ScreenSend } from "./useScreen";

const STROKE = 1.75;
const FULLSCREEN_PADDING = 32;
/** Free above and below the picture in full screen: the cross; two lines and the buttons. */
const FULLSCREEN_BARS = 160;
/** The begun note between them: two lines, or a finger's button, and the gap. */
const FULLSCREEN_NOTE = 56;

export type ScreenViewProps =
  | ({ chatId: string; active: boolean } & Placed)
  | ({ frame: string | null; state: ScreenState | null; pointer: ScreenPointer | null; connection: ScreenConnection } & Placed);

function AddressLine({ url, label, notSecure, side, dimmed }: { url: string; label: string; notSecure: string; side: string; dimmed?: boolean }) {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  const secure = parsed.protocol === "https:";
  const host = parsed.host;
  const path = parsed.pathname;
  return (
    <div data-testid="screen-address-line" className={cn("flex min-w-0 items-center gap-1.5 py-2 text-xs", side, dimmed && "opacity-40")}>
      {secure ? (
        <IconLock data-testid="screen-lock" role="img" aria-label={label} stroke={STROKE} className="size-3.5 shrink-0 text-ui-muted-foreground" />
      ) : (
        <span data-testid="screen-not-secure" className="shrink-0 whitespace-nowrap text-ui-muted-foreground">
          {notSecure}
        </span>
      )}
      <span className="flex min-w-0 flex-1 items-baseline overflow-hidden">
        <span data-testid="screen-host" className="max-w-full shrink-0 truncate text-ui-foreground">
          {host}
        </span>
        <span data-testid="screen-path" className="min-w-0 flex-1 truncate text-ui-muted-foreground">
          {path}
        </span>
      </span>
    </div>
  );
}

interface Placed {
  /** A turn runs: the line under the picture says that the agent is working. */
  running?: boolean;
  /** The picture reaches the edges of a phone's sheet: the text keeps the sheet's inset. */
  edge?: boolean;
  /** This person may turn the computer off and on: only then is that the advice. */
  mayRestart?: boolean;
  /** The chat's computer runs (on or starting): only then can there be a
   *  browser to take over. */
  awake?: boolean;
  /** The chat's computer sleeps and the next message wakes it: the line says
   *  so in short. Not for one that is broken, switched off, gone, or has no
   *  room to start. */
  asleep?: boolean;
  /** The picture is never taller than this (a CSS length; `cqh` units measure
   *  the nearest size container). It keeps its proportions and stands centred. */
  fit?: string;
  /** `panel`: the picture fills the room it is given, the line with the
   *  buttons stands at the bottom (the computer panel beside a chat). */
  layout?: "inline" | "panel";
  /** Full screen is opened from outside (the panel's head): no own button. */
  fullscreen?: { open: boolean; onOpenChange: (open: boolean) => void; trigger?: RefObject<HTMLButtonElement | null> };
  /** Says whether there is a picture to show in full screen. */
  onPicture?: (shown: boolean) => void;
  /** Buttons at the end of the line under the picture (the phone's ⋯ and close);
   *  the line then stays one row and full screen is an icon. */
  actions?: ReactNode;
}

interface ScreenSurfaceProps {
  frame: string | null;
  state: ScreenState | null;
  pointer: ScreenPointer | null;
  connection: ScreenConnection;
  refused?: ScreenRefused | null;
  asking?: ScreenAsking;
  send?: ScreenSend;
}

/** Notes that were begun, by person and chat, until the browser is given back:
 *  another tab of the panel or a closed one costs no words. Only in this page's
 *  memory, never stored. */
const begunNotes = new Map<string, string>();

/** Where the person's keys went last. */
type Place = "picture" | "note" | "elsewhere" | null;

const insideScreenInput = (target: EventTarget | null) =>
  target instanceof Element && !!target.closest('[data-testid="screen-input"]');

function ScreenSurface({ frame, state, pointer, connection, refused, asking, send, running, edge, mayRestart, awake = true, asleep = false, fit, layout: shape = "inline", fullscreen: outside, onPicture, actions, noteKey = "" }: ScreenSurfaceProps & Placed & { noteKey?: string }) {
  const t = useTranslations("conversation.screen");
  const [ownFullscreen, setOwnFullscreen] = useState(false);
  const fullscreen = outside ? outside.open : ownFullscreen;
  const setFullscreen = outside ? outside.onOpenChange : setOwnFullscreen;
  const panel = shape === "panel";
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  const [draft, setDraft] = useState("");
  /** Words for the agent with giving back; `null` = no field. */
  const [note, setOnlyNote] = useState<string | null>(() => begunNotes.get(noteKey) ?? null);
  const setNote = (text: string | null) => {
    setOnlyNote(text);
    if (text === null || !noteKey) begunNotes.delete(noteKey);
    else begunNotes.set(noteKey, text);
  };
  const noteField = useRef<HTMLInputElement>(null);
  const openedNote = useRef(false);
  const place = useRef<Place>(null);
  /** The picture took keys, and stopped to without the browser being given
   *  back: a lost line, a refusal, another app. */
  const broken = useRef(false);
  /** Which of the two ways was pressed: only that button says that it is on its way. */
  const [resuming, setResuming] = useState(true);
  const refocusNote = useRef(false);
  const [touch, setTouch] = useState(false);
  const [handheld, setHandheld] = useState(false);
  const [natural, setNatural] = useState<{ width: number; height: number } | null>(null);
  const [viewport, setViewport] = useState(() => ({
    width: typeof window === "undefined" ? 0 : window.innerWidth,
    height: typeof window === "undefined" ? 0 : window.innerHeight,
  }));
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  const interactive = !!send;
  const control = state?.control ?? "agent";
  const inControl = interactive && control === "you";
  const canInput = inControl && asking !== "done" && connection === "open";

  useEffect(() => {
    const coarse =
      typeof window !== "undefined" &&
      ((typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches) ||
        (typeof navigator !== "undefined" && navigator.maxTouchPoints > 0));
    setTouch(coarse);
  }, []);

  useEffect(() => {
    // No state yet says nothing: whoever fetches a code from another app
    // comes back to the text they had typed.
    if (!state || control === "you") return;
    setKeyboardOpen(false);
    setDraft("");
    // On a new line the server first says "agent" while it starts, before it
    // knows more: that is no giving back, and costs no note.
    if (control === "agent" && (state.screen === "starting" || state.screen === "failed")) return;
    broken.current = false;
    setNote(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `setNote` only writes
  }, [state, control]);

  useEffect(() => {
    if (!frame) setNatural(null); // a new picture has the size of the last one
  }, [frame]);

  useEffect(() => {
    if (!fullscreen) return;
    if (!insideScreenInput(document.activeElement)) closeRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (insideScreenInput(event.target)) return;
      if (event.key === "Escape") {
        // One Escape, one layer: the window underneath stays open.
        event.stopImmediatePropagation();
        setFullscreen(false);
        return;
      }
      if (event.key !== "Tab") return;
      const root = dialogRef.current;
      if (!root) return;
      const focusables = root.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
      );
      if (focusables.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const inside = root.contains(document.activeElement);
      if (event.shiftKey && (!inside || document.activeElement === first)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (!inside || document.activeElement === last)) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey, true);
    const trigger = outside?.trigger ?? triggerRef;
    return () => {
      window.removeEventListener("keydown", onKey, true);
      const was = place.current;
      trigger.current?.focus();
      if (broken.current) place.current = was; // closed by the break, not by the person
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per opening; the setter may be a new function each render
  }, [fullscreen]);

  useEffect(() => {
    if (!fullscreen) return;
    const update = () => {
      setViewport({ width: window.innerWidth, height: window.innerHeight });
      // The main pointer is a finger: a PC with a touch screen is no phone.
      setHandheld(window.matchMedia?.("(pointer: coarse)").matches === true);
    };
    update();
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, [fullscreen]);

  useEffect(() => {
    if (!frame && fullscreen) setFullscreen(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only a picture that went away closes it
  }, [frame]);

  const phase = state?.screen ?? null;
  const words = state?.interrupted !== undefined ? note?.trim() : undefined;
  const showPicture = !!frame && (phase === null || phase === "live");
  const dimmed = connection === "lost" || connection === "closed";
  useEffect(() => {
    onPicture?.(showPicture);
  }, [onPicture, showPicture]);

  const rememberNatural = (image: HTMLImageElement) => {
    if (image.naturalWidth > 0 && image.naturalHeight > 0) {
      setNatural({ width: image.naturalWidth, height: image.naturalHeight });
    }
  };

  const picture = state && state.width !== null && state.height !== null ? { width: state.width, height: state.height } : natural;
  const layout = picture
    ? fullscreenLayout(
        Math.max(1, viewport.width - FULLSCREEN_PADDING),
        Math.max(1, viewport.height - FULLSCREEN_BARS - (words ? FULLSCREEN_NOTE : 0)),
        picture.width,
        picture.height,
        handheld,
      )
    : null;

  const showTake = !!send && control === "agent" && connection === "open" && (phase === "live" || (awake && (phase === "off" || phase === "starting")));
  const showDone = !!send && inControl;
  const showKeyboard = !!send && inControl && touch;

  let status: string;
  if (connection === "lost") status = interactive && control === "you" ? t("lostYou") : t("lost");
  else if (phase === "off") status = t(asleep ? "asleep" : "off");
  else if (phase === "failed") status = t(mayRestart ? failedText(state?.reason) : "failed");
  else if (connection === "closed") status = t("closed"); // for good: no picture may look live
  else if (interactive && control === "you") status = t("you");
  else if (interactive && control === "other") status = t("other");
  else if (phase === "starting") status = t("starting");
  // One row under the picture on the phone: the short word, the sentence would take three lines.
  else if (phase === "live") status = t(running && !actions ? "watching" : "live");
  else status = t("connecting");

  let refusedMessage: string | null = null;
  if (interactive && refused && refused.reason !== "too_fast") {
    switch (refused.reason) {
      case "not_allowed":
        refusedMessage = t("refusedNotAllowed");
        break;
      case "other_has_control":
        refusedMessage = t("refusedOtherHasControl");
        break;
      case "no_browser":
        refusedMessage = t("refusedNoBrowser");
        break;
      case "cut_unconfirmed":
        refusedMessage = t("refusedCutUnconfirmed");
        break;
      case "door_taken":
        refusedMessage = t("refusedDoorTaken");
        break;
      case "bad_note":
        refusedMessage = t("refusedBadNote");
        break;
      case "already_returned":
        refusedMessage = t("refusedAlreadyReturned");
        break;
      case "failed":
        refusedMessage = t("refusedFailed");
        break;
    }
  }

  // The server knows the two ways back only when it says `interrupted`, true or
  // false. Without that, one button, as before: no promise it would not keep.
  const choosing = showDone && state?.interrupted !== undefined;
  const noteShown = choosing && !fullscreen && note !== null;
  useEffect(() => {
    // Pressed open, or back after a break the person was typing here in. Never
    // from the picture: what was meant for the page would go into the chat.
    const nowhere = !document.activeElement || document.activeElement === document.body;
    if (noteShown && (openedNote.current || (place.current === "note" && nowhere))) noteField.current?.focus();
    openedNote.current = false;
  }, [noteShown, asking, connection, refused]);
  // Before the picture asks for the focus itself: that one counts, too.
  useLayoutEffect(() => {
    const onFocus = ({ target }: FocusEvent) => {
      place.current = insideScreenInput(target) ? "picture" : target === noteField.current ? "note" : "elsewhere";
    };
    const onBlur = ({ target }: FocusEvent) => {
      // Left by the person, not taken off the page and not with the whole window.
      setTimeout(() => {
        if (target instanceof Element && target.isConnected && document.activeElement === document.body) place.current = null;
      });
    };
    document.addEventListener("focusin", onFocus);
    document.addEventListener("focusout", onBlur);
    return () => {
      document.removeEventListener("focusin", onFocus);
      document.removeEventListener("focusout", onBlur);
    };
  }, []);
  const takesKeys = canInput && !!picture && showPicture;
  useEffect(() => {
    if (!takesKeys) return;
    broken.current = false; // after the picture itself has asked (`pictureFocus`)
    return () => void (broken.current = true);
  }, [takesKeys]);
  // After a break only back to where the keys went before. A server without
  // `interrupted` has no note beside the picture: there it takes them, as always.
  const pictureFocus = () => !choosing || !broken.current || place.current === "picture";
  const dropNote = () => {
    if (asking === "done") return; // on its way with the browser
    refocusNote.current = true;
    setNote(null);
  };
  const giveBack = (resume: boolean) => {
    setResuming(resume);
    send?.done(words ? { resume, note: words } : { resume });
  };
  // Cut off in its work, the agent goes on anyway, and words for it start it
  // too: only otherwise is there something to choose.
  const mayStay = choosing && !state?.interrupted && !words;
  const back = (resume: boolean) => (
    <Button key={resume ? "resume" : "stay"} variant={resume ? "primary" : "outline"} size="sm" disabled={asking === "done" || connection !== "open"} onClick={() => giveBack(resume)}>
      {asking === "done" && resuming === resume ? t("givingBack") : t(resume ? "resume" : "onlyBack")}
    </Button>
  );
  const takeoverButtons = () => (
    <>
      {showTake && send ? (
        <Button variant="primary" size="sm" disabled={asking === "take"} onClick={() => {
            broken.current = false;
            send.take();
          }}>
          {asking === "take" ? t("taking") : t("take")}
        </Button>
      ) : null}
      {/* The main one keeps its place when the other goes: at the right edge beside the chat, at the left on the phone. */}
      {mayStay && panel ? back(false) : null}
      {choosing ? back(true) : null}
      {showDone && !choosing && send ? (
        <Button variant="primary" size="sm" disabled={asking === "done" || connection !== "open"} onClick={() => send.done()}>
          {asking === "done" ? t("givingBack") : t("done")}
        </Button>
      ) : null}
      {mayStay && !panel ? back(false) : null}
      {showKeyboard ? (
        <Button variant="outline" size={choosing ? "icon-sm" : "sm"} aria-label={choosing ? t("keyboard") : undefined} title={choosing ? t("keyboard") : undefined} aria-expanded={keyboardOpen} onClick={() => setKeyboardOpen((open) => !open)}>
          {choosing ? <IconKeyboard aria-hidden stroke={STROKE} /> : t("keyboard")}
        </Button>
      ) : null}
    </>
  );

  const overlay = fullscreen && frame && typeof document !== "undefined"
    ? createPortal(
        <div ref={dialogRef} data-testid="screen-fullscreen" role="dialog" aria-modal="true" aria-label={t("fullscreenTitle")} className="ui-scope fixed inset-0 z-100 flex flex-col bg-ui-background px-4 pt-safe pb-safe">
          <div className="flex shrink-0 justify-end">
            <Button ref={closeRef} variant="ghost" size="icon" aria-label={t("closeFullscreen")} title={t("closeFullscreen")} onClick={() => setFullscreen(false)}>
              <IconX aria-hidden stroke={STROKE} />
            </Button>
          </div>
          <div className="relative flex min-h-0 flex-1 items-center justify-center">
            {layout ? (
              <div data-testid="screen-fullscreen-picture" className="relative" style={{ width: layout.width, height: layout.height }}>
                <div
                  data-testid="screen-fullscreen-rotated"
                  className="absolute top-1/2 left-1/2"
                  style={{
                    width: layout.rotated ? layout.height : layout.width,
                    height: layout.rotated ? layout.width : layout.height,
                    transform: layout.rotated ? "translate(-50%, -50%) rotate(90deg)" : "translate(-50%, -50%)",
                  }}
                >
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img src={frame} alt={t("screenAlt")} onLoad={(event) => rememberNatural(event.currentTarget)} className={cn("block h-full w-full", dimmed && "opacity-40")} />
                  {pointer && !dimmed && control !== "you" ? <PointerDot pointer={pointer} testId="screen-fullscreen-pointer" /> : null}
                  {canInput && send && picture ? (
                    <ScreenInput input={send.input} rotated={layout.rotated} width={picture.width} height={picture.height} label={t("control")} autoFocus={pictureFocus} />
                  ) : null}
                </div>
              </div>
            ) : (
              // eslint-disable-next-line @next/next/no-img-element
              <img src={frame} alt={t("screenAlt")} className={cn("max-h-full max-w-full object-contain", dimmed && "opacity-40")} />
            )}
            {keyboardOpen && inControl && send ? (
              // At the top: the phone's own keyboard comes from below.
              <div className="absolute inset-x-0 top-0 z-20 mx-auto max-w-lg">
                <ScreenKeyboard text={draft} setText={setDraft} input={send.input} active={canInput} />
              </div>
            ) : null}
          </div>
          <div data-testid="screen-fullscreen-buttons" className="flex min-h-11 shrink-0 flex-col items-center justify-center gap-2 text-sm">
            {refusedMessage ? (
              <p role="alert" className="text-center text-ui-destructive">{refusedMessage}</p>
            ) : dimmed || (interactive && control !== "agent") ? (
              <p role="status" className="text-center text-ui-foreground">{status}</p>
            ) : null}
            {inControl ? <p className="text-center text-xs text-ui-muted-foreground">{t("passwordHint")}</p> : null}
            {choosing && words ? (
              // What goes along can be read and left out here; written it is outside,
              // where the phone's keyboard does not cover it.
              <div className="flex max-w-full items-center gap-1">
                <IconMessagePlus aria-hidden stroke={STROKE} className="size-3.5 shrink-0 text-ui-muted-foreground" />
                <p className="line-clamp-2 min-w-0 wrap-anywhere">{words}</p>
                <Button variant="ghost" size="icon-sm" aria-label={t("noteCancel")} title={t("noteCancel")} disabled={asking === "done"} onClick={() => setNote(null)}>
                  <IconX aria-hidden stroke={STROKE} />
                </Button>
              </div>
            ) : null}
            {showTake || showDone ? <div className={cn("flex items-center justify-center gap-2", choosing && "flex-wrap")}>{takeoverButtons()}</div> : null}
          </div>
        </div>,
        document.body,
      )
    : null;

  const capped = fit ?? (panel ? "100cqh" : null);
  const box: CSSProperties | undefined =
    capped && picture ? { width: `min(100%, calc(${capped} * ${picture.width} / ${picture.height}))` } : undefined;
  const pictureBox = showPicture ? (
    <div data-testid="screen-picture" data-fit={box ? capped : undefined} className={cn("relative w-full overflow-hidden bg-ui-background", box && "mx-auto")} style={box}>
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={frame} alt={t("screenAlt")} onLoad={(event) => rememberNatural(event.currentTarget)} className={cn("block h-auto w-full", dimmed && "opacity-40")} />
      {pointer && !dimmed && control !== "you" ? <PointerDot pointer={pointer} testId="screen-pointer" /> : null}
      {canInput && send && picture && !fullscreen ? (
        <ScreenInput input={send.input} rotated={false} width={picture.width} height={picture.height} label={t("control")} autoFocus={pictureFocus} />
      ) : null}
    </div>
  ) : null;
  const statusLine = (
    <p role="status" data-testid="screen-status" className={cn("min-w-0 text-sm text-ui-muted-foreground", panel && !showPicture ? "max-w-sm text-center" : actions ? "flex-1 basis-0" : "basis-full md:flex-1 md:basis-0")}>
      {status}
    </p>
  );
  const openFullscreen = () => {
    setKeyboardOpen(false); // it would lie on the picture there
    setFullscreen(true);
  };
  const ownFullscreenButton = !showPicture || outside ? null : actions ? (
    <Button ref={triggerRef} variant="ghost" size="icon-sm" aria-label={t("fullscreen")} title={t("fullscreen")} onClick={openFullscreen}>
      <IconMaximize aria-hidden stroke={STROKE} />
    </Button>
  ) : (
    <Button ref={triggerRef} variant="ghost" size="sm" onClick={openFullscreen}>
      <IconMaximize aria-hidden stroke={STROKE} className="size-3.5" />
      {t("fullscreen")}
    </Button>
  );
  const side = edge ? "px-8" : "px-4"; // the phone strip starts at the chat's own 16 px edge
  const below = (
    <>
      {refusedMessage ? (
        <p role="alert" data-testid="screen-refused" className={cn("text-sm text-ui-destructive", side)}>
          {refusedMessage}
        </p>
      ) : null}
      {inControl ? (
        <p className={cn("pb-2 text-xs text-ui-muted-foreground", side)}>{t("passwordHint")}</p>
      ) : null}
      {/* Giving back says nothing in the chat; words for the agent are a choice. */}
      {choosing && !fullscreen && note === null ? (
        <div className={cn("-mt-1 pb-2", side)}>
          <LineButton ref={(button: HTMLElement | null) => {
            // The field that was just closed held the focus.
            if (button && refocusNote.current) button.focus();
            if (button) refocusNote.current = false;
          }} className="-ml-2.5 text-ui-muted-foreground touch:-ml-3" disabled={asking === "done"} onClick={() => {
            openedNote.current = true;
            setNote("");
          }}>
            <IconMessagePlus aria-hidden stroke={STROKE} className="size-3.5" />
            {t("addNote")}
          </LineButton>
        </div>
      ) : null}
      {noteShown ? (
        <form className={cn("flex items-center gap-1 pb-2", side)} onSubmit={(e) => {
          e.preventDefault();
          if (connection === "open") giveBack(true);
        }}>
          <Input ref={noteField} aria-label={t("note")} placeholder={t("note")} maxLength={2000} value={note} readOnly={asking === "done"} onChange={(e) => setNote(e.target.value)} onKeyDown={(e) => {
            if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
            e.preventDefault(); // one Escape, one layer: the panel stays open
            dropNote();
          }} />
          <Button type="button" variant="ghost" size="icon-sm" aria-label={t("noteCancel")} title={t("noteCancel")} disabled={asking === "done"} onClick={dropNote}>
            <IconX aria-hidden stroke={STROKE} />
          </Button>
        </form>
      ) : null}
      {keyboardOpen && inControl && send && !fullscreen ? (
        <div className={cn("pb-2", side)}>
          <ScreenKeyboard text={draft} setText={setDraft} input={send.input} active={canInput} />
        </div>
      ) : null}
    </>
  );

  if (panel) {
    const buttons = !fullscreen && (showTake || showDone || showKeyboard);
    return (
      <div className="flex h-full min-h-0 w-full flex-col">
        {state?.page ? <AddressLine url={state.page.url} label={t("addressLocked")} notSecure={t("notSecure")} side={side} dimmed={dimmed} /> : null}
        <div className="flex min-h-0 flex-1 flex-col p-4">
          <div className="flex min-h-0 flex-1 items-center justify-center [container-type:size]">{pictureBox ?? statusLine}</div>
        </div>
        {below}
        {showPicture || buttons ? (
          <div data-testid="screen-bar" className="flex min-h-12 shrink-0 flex-wrap items-center gap-2 hairline-t px-4 py-2">
            {showPicture ? statusLine : <span className="flex-1" />}
            {fullscreen ? null : takeoverButtons()}
          </div>
        ) : null}
        {overlay}
      </div>
    );
  }

  return (
    <div className="flex w-full flex-col">
      {state?.page ? <AddressLine url={state.page.url} label={t("addressLocked")} notSecure={t("notSecure")} side={side} dimmed={dimmed} /> : null}
      {pictureBox}
      <div className={cn("flex flex-wrap items-center gap-2 py-2", side, actions && inControl && "gap-x-1")}>
        {statusLine}
        {fullscreen || (actions && inControl) ? null : takeoverButtons()}
        {ownFullscreenButton}
        {actions}
        {/* In control on the phone the buttons do not fit beside the sentence: a row of their own. */}
        {!fullscreen && actions && inControl ? <div data-testid="screen-back-row" className="flex basis-full items-center gap-2">{takeoverButtons()}</div> : null}
      </div>
      {below}
      {overlay}
    </div>
  );
}

function LiveScreen({ chatId, active, ...placed }: { chatId: string; active: boolean } & Placed) {
  const screen = useScreen(chatId, active);
  const person = useAppStore((s) => s.currentUser?.id ?? "");
  return <ScreenSurface {...screen} {...placed} noteKey={`${person}:${chatId}`} />;
}

/** What a person can do about a screen that failed; codes from the computer's own keeper. */
function failedText(reason: string | null | undefined): "refusedDoorTaken" | "failedStart" | "failed" {
  switch (reason) {
    case "door_taken":
    case "display_taken":
    case "display_open":
      return "refusedDoorTaken";
    case "display_failed":
    case "browser_cannot_start":
    case "browser_not_answering":
    case "browser_keeps_ending":
      return "failedStart";
    default:
      return "failed";
  }
}

export function ScreenView(props: ScreenViewProps) {
  if ("chatId" in props) return <LiveScreen key={props.chatId} {...props} />; // picture, line and draft belong to one chat
  return <ScreenSurface {...props} />;
}
