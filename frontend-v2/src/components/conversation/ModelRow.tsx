"use client";

/**
 * Model, effort and context of a chat in the row under the message field: what
 * the chat's program confirmed, and nothing when it confirmed nothing.
 *
 * - The model is named without its technical prefix ("mc-openai/"); the whole
 *   id stays as its title. Choosing a model is not done here.
 * - Effort opens a sheet (phone) or a panel (desktop) with the levels this chat
 *   offers (`state.effort.levels`). A choice goes to the server; the row keeps the
 *   old value until the program confirms the new one (`state.effort.confirmed`),
 *   and says that it waits, or why it did not work.
 * - The ring opens the numbers the server has about the context of this chat.
 *   A number nobody reported is left out, never guessed. When the server has
 *   the program's own split (`context.breakdown`), the sheet shows what fills
 *   the window part by part; it is asked only while nothing runs, so during
 *   work it is the last split, and what came since is said as such.
 *
 * On a phone the model and its effort are one button with one small panel.
 * With too little room (a very large font) the effort and the ring go first,
 * and the model's name last; its logo stays.
 */
import { useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconChevronDown } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { EffortSlider } from "@/components/foundation/EffortSlider";
import { Popover, usePhone } from "@/components/foundation/Overlay";
import { Ring, Spinner } from "@/components/foundation/Indicators";
import { shortModelName } from "@/lib/modelName";
import { HarnessIcon } from "@/components/shared/HarnessIcon";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import type { ChatStateDoc } from "@/lib/chatCore/types";
import { useEffortWord } from "@/lib/effortWord";
import { cn } from "@/lib/utils";
import { reasonText } from "./format";

/** How long the program may take to say that it took the level. */
const CONFIRM_MS = 8_000;
/** "Off" by itself says nothing beside the name of a model. */
const OFF = new Set(["none", "off"]);

export function Model({ session, chat, tight = false }: { session: ChatSession; chat: ChatSnapshot; /** Something else stands in the row (phone). */ tight?: boolean }) {
  const t = useTranslations("conversation.composer");
  const state = chat.store.state;
  // Before the first message there is no state to confirm: it says what it will run.
  const model = state?.model?.confirmed ?? (state?.settingsFrom === "agent" ? state.model?.requested : null);
  const name = shortModelName(model);
  // On the phone the ring stands in the header (ConversationView), once.
  const phone = usePhone();
  // One state for both rows: turning the phone must not lose a choice under way.
  const effort = useEffort(session, chat, phone);
  if (phone) return model ? <ModelButton effort={effort} harness={state?.harness} name={name ?? model} tight={tight} /> : null;
  return (
    <>
      {model ? (
        <span className="flex min-w-0 items-center gap-1.5 px-2 text-sm">
          {state?.harness ? <HarnessIcon harness={state.harness} size={15} className="mr-0.5 shrink-0 @max-[10rem]:hidden" /> : null}
          <span title={model} className="truncate @max-[14rem]:sr-only"><span className="sr-only">{t("model", { name: "" })}</span>{name ?? model}</span>
        </span>
      ) : null}
      {model ? <Effort effort={effort} /> : null}
      <Context state={state} />
    </>
  );
}

/** What came of the last choice, as long as the sheet has not been left. */
type Result = { kind: "failed"; reason: string } | { kind: "other"; got: string; asked: string } | { kind: "slow" };
interface Asked {
  level: string;
  /** What was confirmed when it was asked: a change from it is an answer. */
  before: string | null;
  /** `sending`: the server has not answered yet. `waiting`: it took it. */
  phase: "sending" | "waiting";
}

/** The level of a chat, the choice that is under way, and the panel for both. */
function useEffort(session: ChatSession, chat: ChatSnapshot, narrow: boolean) {
  const t = useTranslations("conversation");
  const word = useEffortWord();
  const state = chat.store.state;
  const levels = state?.effort?.levels ?? [];
  const confirmed = state?.effort?.confirmed ?? null;
  const [open, setOpen] = useState(false);
  const [asked, setAsked] = useState<Asked | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  /** Where the grip stands while it is dragged: nothing is sent before it is let go. */
  const [draft, setDraft] = useState<string | null>(null);
  /** One choice at a time, also for two taps before the next drawing. */
  const busy = useRef(false);
  const seen = useRef(confirmed);
  seen.current = confirmed;

  // The program's word ends the waiting: the level asked for, or another one.
  useEffect(() => {
    if (asked?.phase !== "waiting") return;
    if (confirmed === asked.level) {
      setAsked(null);
      setResult(null);
      setOpen(false);
    } else if (confirmed !== asked.before) {
      setAsked(null);
      setResult({ kind: "other", got: confirmed ?? "", asked: asked.level });
    }
  }, [confirmed, asked]);
  useEffect(() => {
    if (asked?.phase !== "waiting") return;
    const id = setTimeout(() => {
      setAsked(null);
      setResult({ kind: "slow" });
    }, CONFIRM_MS);
    return () => clearTimeout(id);
  }, [asked]);
  // What the person is not looking at when it fails is shown to them. Only
  // "no word yet" does not open the sheet again: the row has the old value.
  useEffect(() => {
    if (result && result.kind !== "slow") setOpen(true);
  }, [result]);

  const label = confirmed ? (OFF.has(confirmed) ? t("composer.effortOff") : word(confirmed)) : t("effort.title");

  const locked = state?.canSend === false || state?.paused === true ? "locked" : state?.settingsFrom === "agent" ? "notYet" : null;
  const working = chat.timeline.working !== "no";
  const choose = async (level: string) => {
    setDraft(null);
    if (busy.current || asked || level === confirmed) return;
    busy.current = true;
    setResult(null);
    setAsked({ level, before: confirmed, phase: "sending" });
    const reason = await session.setEffort(level);
    busy.current = false;
    if (reason) {
      setAsked(null);
      setResult({ kind: "failed", reason });
    } else if (seen.current === level) {
      setAsked(null);
      setOpen(false);
    } else setAsked({ level, before: confirmed, phase: "waiting" });
  };
  const note = asked
    ? t(asked.phase === "sending" ? "effort.sending" : "effort.waiting", { level: word(asked.level) })
    : result?.kind === "failed"
      ? t(confirmed ? "effort.failed" : "effort.failedUnknown", { reason: reasonText(t, result.reason), level: word(confirmed) })
      : result?.kind === "other"
        ? t("effort.other", { got: result.got ? word(result.got) : "?", asked: word(result.asked) })
        : result?.kind === "slow"
          ? t(confirmed ? "effort.slow" : "effort.slowUnknown", { level: word(confirmed) })
          : null;

  return {
    /** The program said something about effort. */
    reported: !!state?.effort,
    confirmed,
    label,
    asked: !!asked,
    open,
    onOpenChange: (next: boolean) => {
      setOpen(next);
      if (!next) {
        setResult(null);
        setDraft(null);
      }
    },
    panel: (
      <div className="flex flex-col gap-2 pb-2">
        <p className="text-sm text-ui-muted-foreground">{t("effort.hint")}</p>
        {levels.length ? (
          <EffortSlider narrow={narrow} levels={levels.map((l) => l.value)} value={draft ?? asked?.level ?? confirmed ?? undefined} onValueChange={setDraft} onCommit={(l) => void choose(l)} disabled={!!locked || !!asked} />
        ) : (
          <p className="text-sm text-ui-muted-foreground">{t("effort.unknownLevels")}</p>
        )}
        {locked ? <p role="status" className="text-sm text-ui-muted-foreground">{t(`effort.${locked}`)}</p> : null}
        {working && !locked ? <p className="text-sm text-ui-muted-foreground">{t("effort.running")}</p> : null}
        {note ? <p role="status" className={cn("text-sm", asked ? "text-ui-muted-foreground" : "text-ui-warn")}>{note}</p> : null}
      </div>
    ),
  };
}

type EffortState = ReturnType<typeof useEffort>;

function Effort({ effort: { reported, confirmed, label, asked, open, onOpenChange, panel } }: { effort: EffortState }) {
  const t = useTranslations("conversation");
  if (!reported) return null;
  return (
    <Popover
      title={t("effort.title")}
      open={open}
      onOpenChange={onOpenChange}
      trigger={
        <Button variant="ghost" size="sm" aria-label={confirmed ? t("effort.change", { level: label }) : t("effort.changeUnknown")} aria-busy={asked ? true : undefined} className="text-ui-muted-foreground @max-xs:hidden">
          {asked ? <Spinner className="size-3" /> : null}
          {label}
        </Button>
      }
    >
      {panel}
    </Popover>
  );
}

function ModelButton({ effort: { reported, confirmed, label, asked, open, onOpenChange, panel }, harness, name, tight }: { effort: EffortState; harness?: string | null; name: string; tight: boolean }) {
  const t = useTranslations("conversation");
  const said = [t("composer.model", { name }), reported ? (confirmed ? t("effort.change", { level: label }) : t("effort.changeUnknown")) : null].filter(Boolean).join(", ");
  return (
    <Popover
      small
      clear="[data-composer]"
      title={t("composer.modelTitle")}
      open={open}
      onOpenChange={onOpenChange}
      trigger={
        <Button variant="ghost" size="sm" aria-label={said} aria-busy={asked ? true : undefined} className="min-w-0 shrink gap-1.5 rounded-full @max-[14rem]:px-0 @max-[14rem]:touch:px-0">
          {asked ? <Spinner className="size-3 shrink-0" /> : harness ? <HarnessIcon harness={harness} size={15} className="shrink-0" /> : null}
          <span className="min-w-0 truncate text-ui-foreground @max-[14rem]:sr-only">{name}</span>
          {confirmed && !tight ? <span className="shrink-0 @max-xs:hidden">{label}</span> : null}
          <IconChevronDown aria-hidden className="size-3.5 @max-[14rem]:hidden" stroke={1.75} />
        </Button>
      }
    >
      <p className="flex items-center gap-2.5 text-base">
        {harness ? <HarnessIcon harness={harness} size={18} className="shrink-0" /> : null}
        <span className="min-w-0 wrap-anywhere">{name}</span>
      </p>
      {reported ? (
        <>
          <div aria-hidden className="my-3 hairline-b" />
          <p className="mb-2 text-sm text-ui-muted-foreground">{t("effort.title")}</p>
          {panel}
        </>
      ) : null}
    </Popover>
  );
}

/** Whether the program has said anything about the context window. */
export function hasContext(state: ChatStateDoc | null | undefined): boolean {
  return state?.context?.usedPct != null || state?.context?.used != null;
}

/** The tones of the parts, in the order the program names them: one ink, lighter
 *  step by step. Colour would claim a state; these are only parts of one whole. */
const TONES = ["bg-ui-foreground", "bg-ui-foreground/75", "bg-ui-foreground/55", "bg-ui-foreground/40", "bg-ui-foreground/30", "bg-ui-foreground/25"];
/** Known parts by their id; another one keeps the label the program gave it. */
const PARTS = new Set(["system", "tools", "skills", "memory", "messages"]);

/** The ring and its sheet. `header`: the round 44 px button of the phone header. */
export function Context({ state, header = false }: { state: ChatStateDoc | null | undefined; header?: boolean }) {
  const t = useTranslations("conversation");
  const locale = useLocale();
  const context = state?.context;
  const split = context?.breakdown ?? null;
  const counted = split ? split.parts.reduce((n, p) => n + p.tokens, 0) : null;
  const used = context?.used ?? counted;
  const size = context?.size ?? null;
  const pct = context?.usedPct ?? (used != null && size ? (used / size) * 100 : null);
  if (pct == null && used == null) return null;
  // Counted earlier than the last total: what came since is the difference of two
  // reported numbers. Less than then (the chat was summarised): the parts are old.
  const since = split && counted != null && used != null ? used - counted : null;
  const parts = split && since != null && since >= 0 ? split : null;
  const number = new Intl.NumberFormat(locale);
  const share = (value: number) => (size ? (value / size < 0.001 && value > 0 ? `< ${new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 }).format(0.001)}` : new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 }).format(value / size)) : null);
  const time = (iso: string | null | undefined) => {
    const at = iso ? Date.parse(iso) : NaN;
    return Number.isNaN(at) ? null : new Intl.DateTimeFormat(locale, { timeStyle: "short" }).format(at);
  };
  const said = pct != null ? t("composer.context", { pct: Math.round(pct) }) : t("context.usedOnly", { count: number.format(used ?? 0) });
  const trigger = (
    <Button variant="ghost" size="sm" aria-label={`${t("context.aria")}: ${said}`} title={said} className={cn("shrink-0 gap-1.5 text-xs text-ui-muted-foreground tabular-nums touch:min-w-11", header ? "size-11 rounded-full" : "@max-xs:hidden")}>
      {pct != null ? <Ring pct={pct} /> : null}
      <span className="max-md:sr-only">{pct != null ? `${Math.round(pct)} %` : number.format(used ?? 0)}</span>
    </Button>
  );
  const head = <p className="text-lg font-semibold tabular-nums">{pct != null ? t("context.full", { pct: new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 }).format(pct / 100) }) : said}</p>;
  if (!parts || used == null) {
    // What the program did not split stays as it was: the totals it reported.
    const at = time(context?.at);
    const rows: [string, string][] = [
      ...(used != null ? [[t("context.used"), t("context.tokens", { count: number.format(used) })] as [string, string]] : []),
      [t("context.window"), size != null ? t("context.tokens", { count: number.format(size) }) : t("context.unknown")],
      ...(used != null && size != null ? [[t("context.free"), t("context.tokens", { count: number.format(Math.max(size - used, 0)) })] as [string, string]] : []),
      ...(at ? [[t("context.reported"), at] as [string, string]] : []),
    ];
    return (
      <Popover title={t("context.title")} trigger={trigger}>
        <div className="flex flex-col gap-3 pb-2">
          {head}
          {pct != null ? (
            <div role="meter" aria-label={t("context.title")} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.min(Math.max(pct, 0), 100)} className="h-2 overflow-hidden rounded-full bg-ui-muted">
              <div className="h-full rounded-full bg-ui-foreground" style={{ width: `${Math.min(Math.max(pct, 0), 100)}%` }} />
            </div>
          ) : null}
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-sm">
            {rows.map(([k, v]) => (
              <div key={k} className="contents">
                <dt className="text-ui-muted-foreground">{k}</dt>
                <dd className="text-right tabular-nums">{v}</dd>
              </div>
            ))}
          </dl>
          <p className="text-xs text-ui-muted-foreground">{t("context.note")}</p>
        </div>
      </Popover>
    );
  }
  const reserve = size != null && parts.reserve ? Math.min(parts.reserve, Math.max(size - used, 0)) : 0;
  const free = size != null ? Math.max(size - used - reserve, 0) : null;
  const counted_at = time(parts.at);
  // A split can be older than the total while nothing runs: it was not counted anew.
  const works = state?.working === "yes";
  const label = (p: { id: string; label?: string | null }) => (PARTS.has(p.id) ? t(`context.part.${p.id as "system"}`) : p.label || p.id);
  /** One row: a mark of its tone, its name, the number, its share of the window. */
  const Row = ({ mark, name, tokens, strong, whole }: { mark?: React.ReactNode; name: string; tokens: number; strong?: boolean; /** Its share is said above already, or is all of it. */ whole?: boolean }) => (
    <div className={cn("contents", strong ? "font-medium text-ui-foreground" : "")}>
      <dt className={cn("flex min-w-0 items-center gap-2", !strong && "text-ui-muted-foreground")}>{mark ?? <span aria-hidden className="size-2.5 shrink-0" />}<span className="min-w-0">{name}</span></dt>
      <dd className="text-right tabular-nums">{number.format(tokens)}</dd>
      <dd className="text-right text-ui-muted-foreground tabular-nums">{whole ? "" : (share(tokens) ?? "")}</dd>
    </div>
  );
  const swatch = (tone: string) => <span aria-hidden className={cn("size-2.5 shrink-0 rounded-sm", tone)} />;
  const width = (tokens: number) => (size ? `${(tokens / size) * 100}%` : "0%");
  return (
    <Popover title={t("context.title")} trigger={trigger}>
      <div className="flex flex-col gap-3 pb-2">
        <div className="flex flex-col gap-0.5">
          {head}
          {since ? <p role="status" className="text-xs text-ui-muted-foreground">{t(works ? "context.working" : "context.splitAt", { time: counted_at ?? "" })}</p> : null}
        </div>
        {/* The whole window; a part too small to see keeps a sliver. */}
        <div role="meter" aria-label={t("context.title")} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.min(Math.max(pct ?? 0, 0), 100)} className="flex h-2.5 gap-px overflow-hidden rounded-full bg-ui-muted">
          {parts.parts.map((p, i) => <span key={`${p.id}-${i}`} className={cn("h-full min-w-1 shrink-0", TONES[Math.min(i, TONES.length - 1)])} style={{ width: width(p.tokens) }} />)}
          {since ? <span className="h-full min-w-1 shrink-0 hairline border-ui-foreground/50" style={{ width: width(since) }} /> : null}
          {reserve ? <span className="h-full min-w-1 shrink-0 bg-ui-foreground/15" style={{ width: width(reserve) }} /> : null}
        </div>
        <dl className="grid grid-cols-[1fr_auto_auto] gap-x-4 gap-y-1.5 text-sm">
          {parts.parts.map((p, i) => <Row key={`${p.id}-${i}`} mark={swatch(TONES[Math.min(i, TONES.length - 1)])} name={label(p)} tokens={p.tokens} />)}
          {since ? <Row mark={<span aria-hidden className="size-2.5 shrink-0 rounded-sm hairline border-ui-foreground/50" />} name={t("context.since", { time: counted_at ?? "" })} tokens={since} /> : null}
          <div aria-hidden className="col-span-3 my-0.5 hairline-b" />
          <Row name={t("context.used")} tokens={used} strong whole />
          {reserve ? <Row mark={swatch("bg-ui-foreground/15")} name={t("context.reserve")} tokens={reserve} /> : null}
          {free != null ? <Row mark={swatch("bg-ui-muted hairline")} name={t("context.free")} tokens={free} /> : null}
          {size != null ? <Row name={t("context.window")} tokens={size} whole /> : null}
        </dl>
        <p className="text-xs text-ui-muted-foreground">{t(since && works ? "context.noteSince" : "context.noteParts", { time: counted_at ?? time(context?.at) ?? "" })}</p>
      </div>
    </Popover>
  );
}
