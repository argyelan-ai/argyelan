"use client";

/** Small parts the device views share. */
import { useId, useState, type ReactNode, useEffect } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconChevronRight, IconInfoCircle } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { Dialog } from "@/components/foundation/Overlay";
import { Unfold } from "@/components/ui/Unfold";
import { cn } from "@/lib/utils";
import { openGrants, openWindowGrants, type Device, type Grant, type ListError, useDevices } from "./devices";

export const STROKE = 1.75;
const FACTS = ["can", "key", "ends"] as const;
type About = "access" | "address" | "command" | "leftover";

/** A command for the PC is given out only there: copied anywhere else it sits in the wrong clipboard. */
export const onWindows = () => /Windows/.test(navigator.userAgent);

function Facts() {
  const t = useTranslations("devices.info.access");
  return (
    <dl className="flex flex-col gap-3 text-sm">
      {FACTS.map((fact) => (
        <div key={fact}>
          <dt className="font-medium text-ui-foreground">{t(`${fact}.term`)}</dt>
          <dd className="text-ui-muted-foreground">{t(`${fact}.text`)}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The "i" of the card in the chat: a window, because the card keeps its size. */
export function DeviceInfo({ className }: { className?: string }) {
  const t = useTranslations("devices.info");
  return (
    <Dialog
      title={t("access.title")}
      trigger={
        <Button variant="ghost" size="icon" aria-label={t("access.title")} className={className}>
          <IconInfoCircle aria-hidden stroke={STROKE} className="size-5" />
        </Button>
      }
    >
      <Facts />
    </Dialog>
  );
}

/** A line with an "i" that opens its explanation right below it: never a window on a window. */
export function Explained({ of, children, more, below, open: held, onOpenChange, wide }: { of: About; children: ReactNode; /** After the explanation. */ more?: ReactNode; /** Stands between the line and the explanation (a field). */ below?: ReactNode; open?: boolean; onOpenChange?: (open: boolean) => void; /** The "i" at the right edge, not behind the last word. */ wide?: boolean }) {
  const t = useTranslations("devices.info");
  const [own, setOwn] = useState(false);
  const open = held ?? own;
  const id = useId();
  return (
    <div>
      <div className="flex min-h-9 items-center gap-1 touch:min-h-11">
        <div className={wide ? "min-w-0 flex-1" : "min-w-0"}>{children}</div>
        <Button type="button" variant="ghost" size="icon" className={cn("aria-expanded:bg-transparent", wide && "-mr-1.5 touch:-mr-3")} aria-label={t(`${of}.title`)} aria-expanded={open} aria-controls={id} onClick={() => (onOpenChange ?? setOwn)(!open)}>
          <IconInfoCircle aria-hidden stroke={STROKE} className="size-5" />
        </Button>
      </div>
      {below}
      <div id={id}><Unfold open={open}><div className="py-3">{of === "access" ? <Facts /> : <p className="text-sm leading-relaxed text-pretty text-ui-muted-foreground">{t(`${of}.text`, { account: "argyelan" })}</p>}{more}</div></Unfold></div>
    </div>
  );
}

/** A PC's address; where to find it opens below the field. */
export function AddressField({ id, value, onChange, children }: { id: string; value: string; onChange: (value: string) => void; children?: ReactNode }) {
  const t = useTranslations("devices.add");
  return (
    <div className="-mt-2">
      <Explained of="address" below={<Input id={id} value={value} placeholder="192.0.2.20" autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false} onChange={(e) => onChange(e.target.value)} />}>
        <label htmlFor={id} className="text-sm font-medium">{t("address")}</label>
      </Explained>
      {children}
    </div>
  );
}

/** The one thing a view says, clearly smaller than the name above it: a sentence, a quiet one below, then what to do. */
export function Statement({ title, children, action, live, warn }: { title: ReactNode; /** It needs the person: the colour the list uses for it too. */ warn?: boolean; children?: ReactNode; action?: ReactNode; live?: boolean }) {
  return (
    <div data-statement>
      <p role={live ? "status" : undefined} className={cn("text-base font-medium text-balance tabular-nums", warn && "text-ui-warn")}>{title}</p>
      {children ? <div className="mt-1 text-sm leading-relaxed text-pretty text-ui-muted-foreground">{children}</div> : null}
      {action ? <div className="mt-6 flex flex-col gap-2 md:flex-row md:items-center">{action}</div> : null}
    </div>
  );
}

const LINES = 60;

/** A visit from its start to its end, both named. What is left is lit, now is bright; within an hour every line is a minute. */
export function Countdown({ from, until, now, label }: { from: number; until: number; now: number; label: string }) {
  const clock = useClock();
  const left = Math.min(LINES, Math.max(0, Math.ceil((LINES * (until - now)) / (until - from))));
  return (
    <div>
      <div role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={Math.round((until - from) / 60_000)} aria-valuenow={Math.ceil((until - now) / 60_000)} className="flex h-8 gap-0.5">
        {Array.from({ length: LINES }, (_, i) => <span key={i} aria-hidden className={cn("min-w-0 flex-1 rounded-xs transition-colors duration-700", i < LINES - left ? "bg-ui-muted" : i === LINES - left ? "bg-ui-primary" : "bg-ui-dim")} />)}
      </div>
      <div className="mt-2 flex justify-between text-xs text-ui-muted-foreground tabular-nums"><span>{clock(from)}</span><span>{clock(until)}</span></div>
    </div>
  );
}

/** The device list on screen could not be read, or is old. */
export function ListProblem({ error, onRetry }: { error?: ListError | null; onRetry?: () => void }) {
  const t = useTranslations("devices.list");
  const root = useTranslations("devices");
  const clock = useClock();
  if (!error) return null;
  return (
    <div role="group" className="flex items-center gap-3">
      <p role="alert" className="min-w-0 flex-1 text-sm text-ui-warn">{error.kind === "stale" ? t("stale", { time: clock(error.at) }) : t("failed")}</p>
      {onRetry ? <Button variant="ghost" size="sm" disabled={error.kind === "failed" && error.retrying} className="-mr-2.5 touch:-mr-3 shrink-0 text-ui-foreground" onClick={() => onRetry()}>{root("retry")}</Button> : null}
    </div>
  );
}

/** A line that leads on: name left, its value and a chevron right. */
export function Row({ children, value, onClick, chevron = true, className }: { children: ReactNode; value?: ReactNode; onClick: () => void; chevron?: boolean; className?: string }) {
  return (
    <li className="hairline-b">
      <button type="button" onClick={onClick} className={cn("flex min-h-13 w-full items-center gap-3 text-left text-base", className)}>
        <span className="min-w-0 flex-1">{children}</span>
        {value ? <span className="text-sm text-ui-muted-foreground tabular-nums">{value}</span> : null}
        {chevron ? <IconChevronRight aria-hidden className="size-4 shrink-0 text-ui-dim" stroke={STROKE} /> : null}
      </button>
    </li>
  );
}

export function useClock() {
  const locale = useLocale();
  const format = new Intl.DateTimeFormat(locale === "de" ? "de-CH" : "en-GB", { timeStyle: "short" });
  return (at: number) => format.format(at);
}

/** When "today" ends, as the server counts it: at midnight, and never in less than an hour. */
const endOfToday = (now: number) => Math.max(new Date(now).setHours(24, 0, 0, 0), now + 3_600_000);

/** The end the longer yes names. `holds()` right before it is sent: over midnight the same yes would suddenly mean a whole
 *  day more, and a page that slept still shows the old time. Then only the words are renewed, and nothing is sent. */
export function useTonight(): { label: string; holds: () => boolean } {
  const clock = useClock();
  const [shown, setShown] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setShown(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  const end = endOfToday(shown);
  return {
    label: end === new Date(shown).setHours(24, 0, 0, 0) ? "24:00" : clock(end),
    holds: () => {
      const now = Date.now();
      if (Math.abs(endOfToday(now) - end) <= 120_000) return true;
      setShown(now);
      return false;
    },
  };
}

const minutesLeft = (grant: Grant, now: number) => Math.ceil((grant.until - now) / 60_000);

/** "42 min left", or until when once it is longer than an hour. From an old list only until when: nobody knows whether it still counts down. */
export function useLeft(now: number, old = false) {
  const t = useTranslations("devices.left");
  const clock = useClock();
  return (grant: Grant) => {
    if (grant.ending) return t(grant.ending);
    const remaining = grant.until - now;
    if (old) return t("until", { time: clock(grant.until) });
    if (remaining < 60_000) return t("less");
    const minutes = minutesLeft(grant, now);
    // `now` is a few seconds old: a fresh hour must not read as 61 minutes.
    return minutes > 61 ? t("until", { time: clock(grant.until) }) : t("minutes", { count: Math.min(60, minutes) });
  };
}

/** One state has one sentence: in the list and on the device's own page. */
export function useDeviceState(now: number) {
  const t = useTranslations("devices.state");
  const root = useTranslations("devices");
  const left = useLeft(now, useDevices()?.listError?.kind === "stale");
  const label = (grant: Grant) => (grant.chatId === null ? root("deletedChat") : grant.chat);
  return (device: Device): { words: string; left?: string; warn?: boolean; open?: boolean; note?: string } => {
    // `changed` stays first: nobody has access then.
    if (device.reach === "changed") return device.locked ? { words: t("lockedChanged") } : { words: t("changed"), warn: true };
    const note = device.reach === "trying" ? t("trying") : device.reach === "unreachable" ? t("unreachableLine") : undefined;
    const windows = openWindowGrants(device, now);
    if (windows.length > 1) return { words: t("openMany", { count: windows.length }), open: true, note };
    if (windows.length === 1) {
      const grant = windows[0];
      return { words: t("open", { chat: label(grant) }), left: left(grant), open: true, note };
    }
    const ending = openGrants(device, now).find((g) => g.ending);
    if (ending) return { words: t(ending.ending!), warn: ending.ending === "unsure", note: note ?? (ending.chatId === null ? root("deletedChat") : undefined) };
    if (device.setup !== "ready") return { words: t(device.setup), warn: device.setup === "waiting" };
    if (device.reach !== "ok") return { words: t(device.reach) };
    return { words: t(device.locked ? "locked" : "ready") };
  };
}
