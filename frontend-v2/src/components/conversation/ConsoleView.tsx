"use client";

import { memo, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { commandsOf, type ConsoleCommand } from "@/lib/chatCore/console";
import { serverNow } from "@/lib/chatCore/transport";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import { maskSecrets } from "@/lib/maskSecrets";
import { clock } from "./format";

const LINES = 40;
const NEAR = 24;
const FIELDS = ["key", "command", "output", "status", "exitCode", "began", "ended"] as const;

function RunningFor({ since }: { since: string | null | undefined }) {
  const t = useTranslations("conversation.step");
  useNow(1000);
  const from = since ? Date.parse(since) : NaN;
  if (Number.isNaN(from)) return <>{t("runningPlain")}</>;
  return <>{clock(serverNow() - from)}</>;
}

function State({ entry }: { entry: ConsoleCommand }) {
  const t = useTranslations("conversation");
  const c = useTranslations("conversation.console");
  if (entry.status === "done") return null;
  if (entry.status === "running") {
    return (
      <div className="flex items-center gap-1.5 text-ui-muted-foreground">
        <Spinner />
        <RunningFor since={entry.began} />
      </div>
    );
  }
  if (entry.status === "failed") {
    return <div className="text-ui-destructive">{entry.exitCode != null ? c("exitCode", { code: entry.exitCode }) : t("step.failed")}</div>;
  }
  return <div className="text-ui-muted-foreground">{t(`step.${entry.status}`)}</div>;
}

/** Drawn anew only when something of it changed, not with every step of the turn. */
const Entry = memo(function Entry({ entry }: { entry: ConsoleCommand }) {
  const c = useTranslations("conversation.console");
  const message = useTranslations("conversation.message");
  const [open, setOpen] = useState(false);
  const output = entry.output === undefined ? "" : maskSecrets(entry.output);
  const lines = output ? output.split("\n") : [];
  const cut = lines.length > LINES;
  const shown = cut && !open ? lines.slice(-LINES) : lines;
  return (
    <div data-console-entry className="flex flex-col gap-1">
      <div className="whitespace-pre-wrap wrap-anywhere text-ui-foreground">{`${entry.device ? `${entry.device}>` : "$"} ${maskSecrets(entry.command)}`}</div>
      {cut ? (
        <Button variant="ghost" size="sm" className="-ml-2.5 self-start font-sans touch:-ml-3" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
          {open ? message("less") : c("showAll", { count: lines.length })}
        </Button>
      ) : null}
      {shown.length ? (
        <pre className="font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere text-ui-muted-foreground">{shown.join("\n")}</pre>
      ) : null}
      <State entry={entry} />
    </div>
  );
}, (a, b) => FIELDS.every((field) => a.entry[field] === b.entry[field]));

/** The commands of the chat's computer, on the tab's own ground (no box in
 *  the panel). `more`: the conversation has older entries that are not loaded, so this list may not be all. */
export function ConsoleView({ items, active, more = false }: { items: TimelineItem[]; active: boolean; more?: boolean }) {
  const c = useTranslations("conversation.console");
  const result = useMemo(() => (active ? commandsOf(items) : { commands: [], cut: false }), [active, items]);
  const scroller = useRef<HTMLDivElement>(null);
  const atEnd = useRef(true);
  const onScroll = () => {
    const el = scroller.current;
    if (el) atEnd.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR;
  };
  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && atEnd.current) el.scrollTop = el.scrollHeight;
  }, [result]);
  return (
    <div ref={scroller} onScroll={onScroll} data-console className="flex max-h-[70vh] min-h-0 flex-1 flex-col gap-3 overflow-x-hidden overflow-y-auto px-4 py-3 font-mono text-xs leading-relaxed md:max-h-none">
      {result.cut || more ? <p className="text-ui-muted-foreground">{c(result.cut ? "cut" : "part")}</p> : null}
      {result.commands.length ? (
        result.commands.map((entry) => <Entry key={entry.key} entry={entry} />)
      ) : more ? null : (
        <p className="text-ui-muted-foreground">{c("empty")}</p>
      )}
    </div>
  );
}
