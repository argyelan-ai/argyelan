"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { IconLock, IconMaximize, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { cn } from "@/lib/utils";
import { fullscreenLayout, type ScreenPointer, type ScreenState } from "@/lib/chatCore/screen";
import { PointerDot } from "./PointerDot";
import { useScreen, type ScreenConnection } from "./useScreen";

const STROKE = 1.75;
const FULLSCREEN_PADDING = 32;

export type ScreenViewProps =
  | ({ chatId: string; active: boolean } & Placed)
  | ({ frame: string | null; state: ScreenState | null; pointer: ScreenPointer | null; connection: ScreenConnection } & Placed);

function AddressLine({ url, label, notSecure, edge, dimmed }: { url: string; label: string; notSecure: string; edge?: boolean; dimmed?: boolean }) {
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
    <div data-testid="screen-address-line" className={cn("flex min-w-0 items-center gap-1.5 py-2 text-xs", edge ? "px-8" : "px-3", dimmed && "opacity-40")}>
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
}

interface ScreenSurfaceProps {
  frame: string | null;
  state: ScreenState | null;
  pointer: ScreenPointer | null;
  connection: ScreenConnection;
}

function ScreenSurface({ frame, state, pointer, connection, running, edge }: ScreenSurfaceProps & Placed) {
  const t = useTranslations("conversation.screen");
  const [fullscreen, setFullscreen] = useState(false);
  const [natural, setNatural] = useState<{ width: number; height: number } | null>(null);
  const [viewport, setViewport] = useState(() => ({
    width: typeof window === "undefined" ? 0 : window.innerWidth,
    height: typeof window === "undefined" ? 0 : window.innerHeight,
  }));
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!frame) setNatural(null); // a new picture has the size of the last one
  }, [frame]);

  useEffect(() => {
    if (!fullscreen) return;
    closeRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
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
    return () => {
      window.removeEventListener("keydown", onKey, true);
      triggerRef.current?.focus();
    };
  }, [fullscreen]);

  useEffect(() => {
    if (!fullscreen) return;
    const update = () => setViewport({ width: window.innerWidth, height: window.innerHeight });
    update();
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, [fullscreen]);

  useEffect(() => {
    if (!frame) setFullscreen(false);
  }, [frame]);

  const phase = state?.screen ?? null;
  const showPicture = !!frame && (phase === null || phase === "live");
  const dimmed = connection === "lost" || connection === "closed";

  const rememberNatural = (image: HTMLImageElement) => {
    if (image.naturalWidth > 0 && image.naturalHeight > 0) {
      setNatural({ width: image.naturalWidth, height: image.naturalHeight });
    }
  };

  const picture = state && state.width !== null && state.height !== null ? { width: state.width, height: state.height } : natural;
  const layout = picture
    ? fullscreenLayout(
        Math.max(1, viewport.width - FULLSCREEN_PADDING),
        Math.max(1, viewport.height - FULLSCREEN_PADDING),
        picture.width,
        picture.height,
      )
    : null;

  let status: string;
  if (phase === "off") status = t("off");
  else if (phase === "failed") status = t("failed");
  else if (connection === "closed") status = t("closed"); // for good: no picture may look live
  else if (connection === "lost") status = t("lost");
  else if (phase === "starting") status = t("starting");
  else if (phase === "live") status = t(running ? "watching" : "live");
  else status = t("connecting");

  const overlay = fullscreen && frame && typeof document !== "undefined"
    ? createPortal(
        <div ref={dialogRef} data-testid="screen-fullscreen" role="dialog" aria-modal="true" aria-label={t("fullscreenTitle")} className="ui-scope fixed inset-0 z-100 flex items-center justify-center bg-ui-background p-4 pt-safe">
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
                {pointer && !dimmed ? <PointerDot pointer={pointer} testId="screen-fullscreen-pointer" /> : null}
              </div>
            </div>
          ) : (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={frame} alt={t("screenAlt")} className={cn("max-h-full max-w-full object-contain", dimmed && "opacity-40")} />
          )}
          {dimmed ? <p role="status" className="absolute inset-x-4 bottom-6 text-center text-sm text-ui-foreground">{status}</p> : null}
          <Button ref={closeRef} variant="ghost" size="icon" aria-label={t("closeFullscreen")} title={t("closeFullscreen")} onClick={() => setFullscreen(false)} className="absolute top-3 right-3 z-10">
            <IconX aria-hidden stroke={STROKE} />
          </Button>
        </div>,
        document.body,
      )
    : null;

  return (
    <div className="flex w-full flex-col">
      {state?.page ? <AddressLine url={state.page.url} label={t("addressLocked")} notSecure={t("notSecure")} edge={edge} dimmed={dimmed} /> : null}
      {showPicture ? (
        <div className="relative w-full overflow-hidden bg-ui-background">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={frame} alt={t("screenAlt")} onLoad={(event) => rememberNatural(event.currentTarget)} className={cn("block h-auto w-full", dimmed && "opacity-40")} />
          {pointer && !dimmed ? <PointerDot pointer={pointer} testId="screen-pointer" /> : null}
        </div>
      ) : null}
      <div className={cn("flex items-center gap-2 py-2", edge ? "px-8" : "px-3")}>
        <p role="status" data-testid="screen-status" className="min-w-0 flex-1 text-sm text-ui-muted-foreground">
          {status}
        </p>
        {showPicture ? (
          <Button ref={triggerRef} variant="ghost" size="sm" onClick={() => setFullscreen(true)}>
            <IconMaximize aria-hidden stroke={STROKE} className="size-3.5" />
            {t("fullscreen")}
          </Button>
        ) : null}
      </div>
      {overlay}
    </div>
  );
}

function LiveScreen({ chatId, active, ...placed }: { chatId: string; active: boolean } & Placed) {
  const screen = useScreen(chatId, active);
  return <ScreenSurface {...screen} {...placed} />;
}

export function ScreenView(props: ScreenViewProps) {
  if ("chatId" in props) return <LiveScreen {...props} />;
  return <ScreenSurface {...props} />;
}
