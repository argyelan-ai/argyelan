"use client";

/**
 * The way between the results of a chat inside the Result tab: the file name
 * in the bottom bar becomes a button that opens every result, newest first,
 * each with its time.
 */
import { useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconCheck, IconSelector } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Popover } from "@/components/foundation/Overlay";
import { formatClockTime } from "@/lib/clockTime";
import { openResult } from "@/lib/chatCore/computerWindow";
import { nameOf } from "@/lib/chatCore/result";
import { cn } from "@/lib/utils";
import { KindIcon } from "./ResultCard";
import { useChatResults, useChoiceAsked } from "./chatResults";

type Results = { path: string; at: string | null }[];

export function PickByName({ chatId, path, all, truncated }: { chatId: string; path: string; all: Results; truncated: boolean }) {
  const t = useTranslations("conversation.result");
  const locale = useLocale();
  const [open, setOpen] = useState(false);
  useChoiceAsked(chatId, () => setOpen(true));
  // Far down a long list: the open one is in sight at once.
  const list = useRef<HTMLUListElement>(null);
  useEffect(() => {
    if (!open) return;
    const frame = requestAnimationFrame(() => list.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest" }));
    return () => cancelAnimationFrame(frame);
  }, [open]);
  const names = useChatResults()?.names;
  const nameFor = (p: string) => names?.get(p) ?? nameOf(p);
  const name = nameFor(path);
  const at = all.findIndex((r) => r.path === path);
  return (
    <Popover
      small
      side="top"
      title={truncated ? t("pickTitleTruncated") : t("pickTitle", { count: all.length })}
      open={open}
      onOpenChange={setOpen}
      className="w-80"
      trigger={
        <Button variant="ghost" size="sm" data-testid="result-name" title={path} aria-label={truncated ? t("pickNameTruncated", { name }) : t("pickName", { name, count: all.length })} className="-ml-2.5 min-w-0 shrink justify-start gap-1 px-2.5 font-mono text-xs font-normal text-ui-muted-foreground hover:text-ui-foreground">
          <span className="min-w-0 truncate">{name}</span>
          {!truncated && at >= 0 ? (
            <span data-testid="result-position" className="shrink-0 text-xs text-ui-muted-foreground tabular-nums">
              {t("pickPosition", { at: at + 1, count: all.length })}
            </span>
          ) : null}
          <IconSelector aria-hidden className="size-3.5" stroke={1.75} />
        </Button>
      }
    >
      {/* Hundreds of results: the list scrolls in a bounded height, the heading stays. */}
      <ul ref={list} data-testid="result-pick-list" className="-mx-2 flex max-h-[min(22rem,55dvh)] flex-col overflow-y-auto overscroll-contain">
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
                <span className={cn("min-w-0 flex-1 truncate font-mono text-xs", !here && "text-ui-muted-foreground")} title={r.path}>{nameFor(r.path)}</span>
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
