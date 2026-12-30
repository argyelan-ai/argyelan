"use client";

/**
 * Insights → the head: what the AI work of the period is worth and how much of
 * it the own boxes did. The period (this week, a picked day or week) stands in
 * the line above (PeriodHead). Numbers with a word or two; every explanation
 * stands in the sheet behind the "i" (UsageInfo).
 *
 *   $3,962  list price             26 %  on your own boxes        $24
 *   5× last week                   ▁▂▂▃▄▄▁▁▂▂▃▄
 *   ▇▇▇▇▇▇▇▇▇▇▇▇▇▇                 $0.29  paid
 *   Answers …  four kinds
 *
 * List price and paid money are never added up. On Local the tokens lead and
 * the price stands small beside them.
 */

import { useRef, type CSSProperties, type KeyboardEvent, type ReactNode, type Ref } from "react";
import { useLocale, useTranslations } from "next-intl";
import { C, alpha } from "@/lib/colors";
import { weekNumber } from "@/lib/usage";
import { formatMoney, formatPercent, formatTokens, hasUsage, localShare, mondayOf, pick, type HeatMetric, type OverviewModel, type OverviewWeek, type Period, type UsagePair } from "@/lib/insights";
import { CostSplit } from "./CostSplit";
import { Incomplete } from "./Incomplete";

/** What the lists hold for the period; null while nothing could be loaded for it. */
export interface HeroParts {
  models: OverviewModel[];
  paid: number | null;
}

export function InsightsHero({
  totals,
  missing,
  parts,
  bills,
  busy,
  metric,
  weeks,
  period,
  onPick,
  number,
}: {
  totals: { now: UsagePair; before: UsagePair | null; incomplete: boolean };
  /** Why the numbers are incomplete, one sentence each. */
  missing: string[];
  parts: HeroParts | null;
  /** Bills are measured here: their line keeps its place while its number is not known. */
  bills: boolean;
  /** `parts` still belong to the period before: they step back until the new ones are here. */
  busy: boolean;
  metric: HeatMetric;
  weeks: OverviewWeek[];
  period: Period | null;
  onPick: (p: Period) => void;
  /** Set on the big number, so the line above knows when it left the screen. */
  number: Ref<HTMLParagraphElement>;
}) {
  const t = useTranslations("insights.hero");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const { now, before, incomplete } = totals;
  const slice = pick(now, metric);
  const share = localShare(now);
  const nothing = period ? t("none") : tp("sources.empty");
  const localUsd = now.local.list_usd;
  const localPrice =
    now.local.tokens > 0 ? (
      <span
        className="ml-auto text-sm tabular-nums"
        style={{ color: C.textMuted }}
        aria-label={localUsd === null ? undefined : t("localPriceAria", { usd: formatMoney(localUsd, locale) })}
      >
        {localUsd === null ? tp("noPrice") : formatMoney(localUsd, locale)}
      </span>
    ) : null;
  // The days know at once that there is nothing; the lists are not waited for.
  const zero = period !== null && !hasUsage(slice);
  const split = (
    <div className={fade(busy && !zero)}>
      <CostSplit models={zero && busy ? [] : (parts?.models ?? [])} metric={metric} hold={period !== null} nothing={zero} />
    </div>
  );
  // One line, kept free when there is nothing to say while a day is picked: nothing below may move.
  const below = incomplete ? <Below testId="hero-incomplete"><Incomplete why={missing} /></Below> : null;
  const kept = period ? <Below>{"\u00a0"}</Below> : null;

  return (
    <section data-region="hero" aria-labelledby="hero-heading">
      <div className="mt-1 grid grid-cols-1 lg:grid-cols-2 gap-x-16 gap-y-8 lg:grid-rows-[auto_1fr]">
        {metric === "local" ? (
          <div className="lg:row-span-2" data-testid="hero-local">
            <Fact value={period && !hasUsage(slice) ? nothing : formatTokens(now.local.tokens, locale)} word={period && !hasUsage(slice) ? null : t("tokens")} loud end={localPrice} at={number} />
            {share !== null ? <Below>{t("share", { share: formatPercent(share, locale) })}{incomplete && <> · <Incomplete why={missing} /></>}</Below> : (below ?? kept)}
            {split}
          </div>
        ) : (
          <div className="lg:row-span-2" data-testid="hero-list">
            {!hasUsage(slice) ? (
              <Fact value={nothing} word={null} loud at={number} />
            ) : (
              <Fact value={slice.list_usd === null ? tp("noPrice") : formatMoney(slice.list_usd, locale)} word={slice.list_usd === null ? null : t("list")} loud at={number} />
            )}
            {below ?? <Change now={slice.list_usd} before={before && pick(before, metric).list_usd} kind={period?.kind ?? null} none={kept} />}
            {split}
          </div>
        )}

        {metric === "cloud" ? (
          <div data-testid="hero-cloud">
            <Fact value={formatTokens(now.cloud.tokens, locale)} word={t("tokens")} />
            {share !== null ? <Below>{t("share", { share: formatPercent(1 - share, locale) })}</Below> : kept}
          </div>
        ) : (
          <div data-testid="hero-share">
            {metric === "all" && share !== null && <Fact value={formatPercent(share, locale)} word={t("local")} end={localPrice} />}
            {metric === "all" && share === null && period && <Fact value={"\u00a0"} word={null} />}
            <WeekBars weeks={weeks} period={period} onPick={onPick} />
          </div>
        )}

        {/* Own boxes send no bill, so there is nothing to say on Local. */}
        {metric !== "local" && (parts && parts.paid !== null ? (
          <div data-testid="hero-paid" className={fade(busy)}>
            <Fact value={formatMoney(parts.paid, locale)} word={t("paid")} />
          </div>
        ) : bills && period && <Fact value={"\u00a0"} word={null} />)}
      </div>
    </section>
  );
}

/** Numbers of the period before, until the new ones are here: still in place, stepped back. */
export const fade = (busy: boolean) => `transition-opacity motion-reduce:transition-none ${busy ? "opacity-40" : ""}`;

function Fact({ value, word, loud = false, end = null, at }: { value: string; word: string | null; loud?: boolean; end?: ReactNode; at?: Ref<HTMLParagraphElement> }) {
  return (
    <p ref={at} className="flex items-baseline gap-x-2">
      <span className={`display font-medium tabular-nums ${loud ? "text-2xl" : "text-xl"}`} style={{ color: C.textPrimary }}>
        {value}
      </span>
      {word && <span className="text-sm" style={{ color: C.textSecondary }}>{word}</span>}
      {end}
    </p>
  );
}

function Below({ children, testId }: { children: ReactNode; testId?: string }) {
  return <p className="mt-1 text-sm tabular-nums" style={{ color: C.textMuted }} data-testid={testId}>{children}</p>;
}

/**
 * This week against the same weekdays of last week, a day against the day
 * before, an earlier week against the one before it; `none` when one side is unknown.
 */
function Change({ now, before, kind, none }: { now: number | null; before: number | null; kind: Period["kind"] | null; none: ReactNode }) {
  const t = useTranslations("insights.hero");
  const locale = useLocale();
  if (now === null || before === null || before <= 0) return none;
  const change = now / before - 1;
  const pct = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 0 }).format(Math.abs(change));
  const word = Math.abs(change) < 0.005 ? "same" : change < 0 ? "down" : change >= 1 ? "times" : "up";
  const text = t(`${word}${kind === "day" ? "Day" : kind === "week" ? "Before" : ""}`, { pct, times: Math.round(change + 1) });
  return <Below testId="hero-change">{text}</Below>;
}

/**
 * The direction (local first, ADR-086): one bar per week. Bright is the week
 * the page shows; with a day picked, its week stands out less than a picked one.
 * A bar can be a few pixels high, so the whole column takes the click, from
 * above the chart down to the labels. One stop for Tab, the arrow keys move.
 */
function WeekBars({ weeks, period, onPick }: { weeks: OverviewWeek[]; period: Period | null; onPick: (p: Period) => void }) {
  const t = useTranslations("insights.hero");
  const locale = useLocale();
  const list = useRef<HTMLOListElement>(null);
  if (weeks.length < 2) return null;
  const last = weeks.length - 1;
  const shares = weeks.map((w) => localShare(w));
  const max = Math.max(0.05, ...shares.map((s) => s ?? 0));
  const label = (w: OverviewWeek) => t("weekNo", { week: weekNumber(w.week) });
  const at = period ? weeks.findIndex((w) => w.week_start === mondayOf(period.date)) : last;
  const value = (i: number) => `${label(weeks[i])}: ${formatPercent(shares[i] ?? 0, locale)}`;
  /** Where the marked bar stands, 0 to 1: its name goes below it and takes the place of the end it would touch. */
  const middle = period && at >= 0 ? (at + 0.5) / weeks.length : null;
  const tone = (i: number) => (i !== at ? (period ? 0.28 : 0.42) : period?.kind === "day" ? 0.66 : 1);
  const move = (e: KeyboardEvent, i: number) => {
    const to = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: last }[e.key];
    if (to === undefined) return;
    e.preventDefault();
    list.current?.querySelectorAll("button")[Math.min(last, Math.max(0, to))]?.focus();
  };
  return (
    <div className="mt-4">
      <ol ref={list} className="flex items-end gap-1 h-16" style={{ borderBottom: `1px solid ${C.border}` }} aria-label={t("weeksAria")} data-testid="hero-weeks">
        {weeks.map((w, i) => (
          <li key={w.week} className="group relative flex-1 h-full flex flex-col justify-end">
            <span
              className="block rounded-t-sm bg-(--bar) transition-colors group-hover:bg-(--bar-over) motion-reduce:transition-none"
              style={{
                height: `${Math.max(3, ((shares[i] ?? 0) / max) * 100)}%`,
                "--bar": alpha(C.accent, tone(i)),
                "--bar-over": alpha(C.accent, Math.min(1, tone(i) + 0.16)),
              } as CSSProperties}
            />
            <button
              type="button"
              onClick={() => onPick({ kind: "week", date: w.week_start })}
              onKeyDown={(e) => move(e, i)}
              tabIndex={i === (at < 0 ? last : at) ? 0 : -1}
              aria-pressed={i === at && period?.kind !== "day"}
              aria-label={value(i)}
              title={value(i)}
              className="absolute -top-4 -bottom-6 -inset-x-0.5 cursor-pointer rounded-md"
            />
          </li>
        ))}
      </ol>
      <div className="relative mt-1 flex justify-between text-xs tabular-nums" style={{ color: C.textMuted }} aria-hidden>
        <span className={middle !== null && middle < 0.28 ? "invisible" : ""}>{label(weeks[0])}</span>
        {middle !== null && (
          <span
            className="absolute whitespace-nowrap"
            style={{ color: C.textPrimary, ...(middle < 0.14 ? { left: 0 } : middle > 0.86 ? { right: 0 } : { left: `${middle * 100}%`, transform: "translateX(-50%)" }) }}
            data-testid="hero-week-name"
          >
            {/* A picked week has its share above the bars; with a day picked that is the day's, so the bar says its own. */}
            {period?.kind === "day" ? value(at) : label(weeks[at])}
          </span>
        )}
        <span className={middle !== null && middle > 0.72 ? "invisible" : ""}>{label(weeks[last])}</span>
      </div>
    </div>
  );
}
