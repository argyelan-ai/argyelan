"use client";

/** Who was on the device and when. What a chat ran there opens below its line. */
import { useEffect, useId, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconChevronDown } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Caption, Skeleton } from "@/components/foundation/Indicators";
import { Unfold } from "@/components/ui/Unfold";
import { maskSecrets } from "@/lib/maskSecrets";
import { cn } from "@/lib/utils";
import { Statement, STROKE, useClock } from "./DeviceParts";
import { useDevices, type Device, type DeviceRun, type Visit } from "./devices";

export function useDay() {
  const t = useTranslations("devices.history");
  const locale = useLocale();
  return (at: number) => {
    const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(at).setHours(0, 0, 0, 0)) / 86_400_000);
    return days === 0 ? t("day.today") : days === 1 ? t("day.yesterday") : new Intl.DateTimeFormat(locale === "de" ? "de-CH" : "en-GB", { weekday: "long", day: "numeric", month: "long" }).format(at);
  };
}

export function DeviceHistory({ device }: { device: Device }) {
  const t = useTranslations("devices.history");
  const load = useDevices()!.loadVisits;
  const day = useDay();
  const { visits, nextBefore } = device;
  // eslint-disable-next-line react-hooks/exhaustive-deps -- once per opening
  useEffect(() => load(device.id), [device.id]);
  if (visits === "loading") return <div role="status" aria-label={t("loading")} className="flex flex-col gap-3"><Skeleton className="h-12" /><Skeleton className="h-12" /><Skeleton className="h-12" /></div>;
  if (visits === "failed") return <Statement live title={t("failed.title")} action={<Button variant="primary" onClick={() => load(device.id)}>{t("failed.do")}</Button>}>{t("failed.text")}</Statement>;
  if (!visits.length) return <Statement title={t("empty.title")}>{t("empty.text")}</Statement>;
  return (
    <div className="flex flex-col gap-8">
      {[...new Set(visits.map((v) => day(v.from)))].map((d) => (
        <section key={d} aria-label={d}>
          <Caption>{d}</Caption>
          <ul className="mt-1">{visits.filter((v) => day(v.from) === d).map((v) => <VisitLine key={v.id} visit={v} />)}</ul>
        </section>
      ))}
      {nextBefore ? <div className="flex justify-center"><Button variant="ghost" className="self-center" onClick={() => load(device.id, nextBefore)}>{t("more")}</Button></div> : null}
    </div>
  );
}

export function VisitLine({ visit }: { visit: Visit }) {
  const t = useTranslations("devices.history");
  const clock = useClock();
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <li className="hairline-b">
      <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)} className="flex min-h-13 w-full items-center gap-3 text-left">
        <span className="min-w-0 flex-1 truncate text-base">{visit.chat}</span>
        <span className="text-sm text-ui-muted-foreground tabular-nums">{t("visit", { time: clock(visit.from), count: visit.runs.length })}</span>
        <IconChevronDown aria-hidden className={cn("size-4 shrink-0 text-ui-dim transition-transform", open && "rotate-180")} stroke={STROKE} />
      </button>
      <div id={id}>
        <Unfold open={open}><ul className="pb-4">{visit.runs.map((run) => <Run key={run.id} run={run} />)}</ul></Unfold>
      </div>
    </li>
  );
}

/** Colour only for what needs the person: a script that failed is the chat's business. */
const LOUD = { unknown: "text-ui-warn" } as const;

/** A command in its own words, the answer below it on a tap. Only what did not go well gets a word. */
function Run({ run }: { run: DeviceRun }) {
  const t = useTranslations("devices.history");
  const [open, setOpen] = useState(false);
  const word = run.state === "ok" ? null : t(`state.${run.state}`);
  return (
    <li>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="flex min-h-9 w-full items-center gap-3 text-left text-xs touch:min-h-11">
        <span className={cn("min-w-0 flex-1 font-mono text-ui-muted-foreground", !open && "truncate")}>{maskSecrets(run.command)}</span>
        {word ? <span className={cn("shrink-0", run.state in LOUD ? LOUD[run.state as keyof typeof LOUD] : "text-ui-muted-foreground")}>{word}</span> : null}
      </button>
      <Unfold open={open}>
        <p className="mb-2 rounded-lg bg-ui-card px-4 py-3 font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">{run.output ? maskSecrets(run.output) : t(run.state === "unknown" ? "unknown" : "silent")}{run.cut ? `\n${t("cut")}` : ""}</p>
      </Unfold>
    </li>
  );
}
