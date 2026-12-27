"use client";

/**
 * The way between the results of a chat inside the Result tab: only there
 * when the chat has more than one, newest first, each with its time. Two
 * drafts of where it sits:
 *  - `bar`: the file name in the bottom bar becomes a button that opens the
 *    list (nothing new on screen);
 *  - `top`: a slim row above the file with older / newer.
 */
import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconCheck, IconChevronLeft, IconChevronRight, IconSelector } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Popover } from "@/components/foundation/Overlay";
import { formatClockTime } from "@/lib/clockTime";
import { openResult } from "@/lib/chatCore/computerWindow";
import { nameOf } from "@/lib/chatCore/result";
import { cn } from "@/lib/utils";
import { KindIcon } from "./ResultCard";

export type PickPlace = "bar" | "top";
type Results = { path: string; at: string | null }[];

/** Draft only: `?resultPick=top` shows the second variant. */
export function pickPlace(): PickPlace {
  if (typeof window === "undefined") return "bar";
  return new URLSearchParams(window.location.search).get("resultPick") === "top" ? "top" : "bar";
}

/** Variant `bar`: the name, as a button that opens every result. */
export function PickByName({ chatId, path, all }: { chatId: string; path: string; all: Results }) {
  const t = useTranslations("conversation.result");
  const locale = useLocale();
  const [open, setOpen] = useState(false);
  const name = nameOf(path);
  return (
    <Popover
      small
      side="top"
      title={t("pickTitle", { count: all.length })}
      open={open}
      onOpenChange={setOpen}
      className="w-80"
      trigger={
        <Button variant="ghost" size="sm" data-testid="result-name" title={path} aria-label={t("pickName", { name, count: all.length })} className="-ml-2.5 min-w-0 shrink justify-start gap-1 px-2.5 font-mono text-xs font-normal text-ui-muted-foreground hover:text-ui-foreground">
          <span className="min-w-0 truncate">{name}</span>
          <IconSelector aria-hidden className="size-3.5" stroke={1.75} />
        </Button>
      }
    >
      <ul className="-mx-2 flex flex-col">
        {all.map((r) => {
          const here = r.path === path;
          return (
            <li key={r.path}>
              <button
                type="button"
                aria-current={here || undefined}
                onClick={() => {
                  openResult(chatId, r.path);
                  setOpen(false);
                }}
                className="ui-ring-inset flex min-h-10 w-full items-center gap-2.5 rounded-md px-2 text-left hover:bg-ui-muted touch:min-h-11"
              >
                <KindIcon path={r.path} className="size-4 shrink-0 text-ui-muted-foreground" />
                <span className={cn("min-w-0 flex-1 truncate font-mono text-xs", !here && "text-ui-muted-foreground")} title={r.path}>{nameOf(r.path)}</span>
                <span className="shrink-0 text-xs text-ui-muted-foreground tabular-nums">{formatClockTime(r.at, locale)}</span>
                <IconCheck aria-hidden className={cn("size-4 shrink-0", !here && "invisible")} stroke={1.75} />
              </button>
            </li>
          );
        })}
      </ul>
    </Popover>
  );
}

/** Variant `top`: a slim row above the file, older and newer. */
export function PickRow({ chatId, path, all }: { chatId: string; path: string; all: Results }) {
  const t = useTranslations("conversation.result");
  const locale = useLocale();
  const at = all.findIndex((r) => r.path === path);
  const here = at < 0 ? 0 : at;
  const newer = here > 0 ? all[here - 1] : null;
  const older = here < all.length - 1 ? all[here + 1] : null;
  const time = formatClockTime(all[here]?.at, locale);
  return (
    <div data-testid="result-pick-row" className="flex min-h-10 shrink-0 items-center gap-1 px-2 hairline-b">
      <Button variant="ghost" size="icon-sm" disabled={!older} aria-label={t("older")} onClick={() => older && openResult(chatId, older.path)} className="text-ui-muted-foreground">
        <IconChevronLeft aria-hidden stroke={1.75} />
      </Button>
      <p className="min-w-0 flex-1 truncate text-center text-xs text-ui-muted-foreground">
        {t("pickOf", { at: all.length - here, count: all.length })}
        {time ? ` · ${time}` : ""}
      </p>
      <Button variant="ghost" size="icon-sm" disabled={!newer} aria-label={t("newer")} onClick={() => newer && openResult(chatId, newer.path)} className="text-ui-muted-foreground">
        <IconChevronRight aria-hidden stroke={1.75} />
      </Button>
    </div>
  );
}
