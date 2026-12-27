"use client";

import { useTranslations } from "next-intl";
import { IconMaximize } from "@tabler/icons-react";
import { openComputer, useComputerWindow } from "@/lib/chatCore/computerWindow";
import { PointerDot } from "./PointerDot";
import { useScreen } from "./useScreen";
import { cn } from "@/lib/utils";

const STROKE = 1.75;

/** While the agent works: its screen, live. After the answer (`rest`) a small row, for as long as the browser
 *  stays open: that is when the agent asks somebody to take over. */
export function ScreenCard({ chatId, on, rest = false, mayTake = true }: { chatId: string; on: boolean; rest?: boolean; mayTake?: boolean }) {
  const t = useTranslations("conversation.screen");
  const win = useComputerWindow(chatId);
  const active = on && !win;
  const { frame, state, pointer, connection } = useScreen(chatId, active);
  if (!active || state?.screen !== "live" || !frame || connection === "closed") return null;
  const live = connection === "open"; // else the last picture of a line that is gone
  const stale = connection === "lost";
  if (rest) {
    const mine = state.control === "you";
    const hint = mine ? "restYouHint" : state.control === "other" ? "other" : mayTake ? "restHint" : "restWatch";
    return (
      <button
        type="button"
        data-testid="screen-rest"
        onClick={() => openComputer(chatId, "screen")}
        className="flex w-full items-center gap-3 rounded-xl hairline bg-ui-card p-2 text-left"
      >
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={frame} alt="" className={cn("block h-12 w-auto shrink-0 rounded-md", !live && "opacity-40")} />
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-sm">{t(mine ? "restYou" : "rest")}</span>
          <span className="truncate text-xs text-ui-muted-foreground">{stale ? t("lost") : t(hint)}</span>
        </span>
        <IconMaximize aria-hidden className="mr-1 size-4 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
      </button>
    );
  }
  return (
    <button
      type="button"
      aria-label={t("watch")}
      onClick={() => openComputer(chatId, "screen")}
      className="flex w-full flex-col gap-1.5 rounded-xl hairline bg-ui-card p-1.5 text-left"
    >
      <span className="relative block w-full overflow-hidden rounded-lg bg-ui-background">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={frame} alt={t("screenAlt")} className={cn("block h-auto w-full", !live && "opacity-40")} />
        {pointer && !stale ? <PointerDot pointer={pointer} testId="screen-pointer" /> : null}
      </span>
      <span className="flex w-full items-center gap-1.5 px-0.5 text-xs">
        {live ? (
          <>
            <span aria-hidden data-testid="screen-card-live" className="size-1.5 shrink-0 rounded-full bg-ui-ok" />
            <span className="shrink-0">{t("live")}</span>
            <span className="min-w-0 flex-1 truncate text-ui-muted-foreground">{t("its")}</span>
          </>
        ) : (
          <span className="min-w-0 flex-1 truncate text-ui-muted-foreground">{t("lost")}</span>
        )}
        <IconMaximize aria-hidden className="size-3.5 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
      </span>
    </button>
  );
}
