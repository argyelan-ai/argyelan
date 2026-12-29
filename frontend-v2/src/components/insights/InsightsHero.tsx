"use client";

/**
 * Insights → the head: what this week's AI work is worth and how much of it
 * the own boxes did. Numbers with a word or two; every explanation stands in
 * the sheet behind the "i" (UsageInfo).
 *
 *   This week (i)
 *   $3,962  list price             26 %  on your own boxes        $24
 *   5× last week                   ▁▂▂▃▄▄▁▁▂▂▃▄
 *   ▇▇▇▇▇▇▇▇▇▇▇▇▇▇                 $0.29  paid
 *   Answers …  four kinds
 *
 * List price and paid money are never added up. On Local the tokens lead and
 * the price stands small beside them.
 */

import type { ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import { C, alpha } from "@/lib/colors";
import { weekNumber } from "@/lib/usage";
import { formatMoney, formatPercent, formatTokens, hasUsage, localShare, pick, weekSoFar, type HeatMetric, type OverviewWeek, type UsageOverview } from "@/lib/insights";
import { CostSplit } from "./CostSplit";

export function InsightsHero({ data, metric, info }: { data: UsageOverview; metric: HeatMetric; info: ReactNode }) {
  const t = useTranslations("insights.hero");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const { now, before } = weekSoFar(data.days, data.complete_since);
  const slice = pick(now, metric);
  const share = localShare(now);
  // Weeks before counting was complete would show a share of something else.
  const weeks = data.weeks.filter((w) => !data.complete_since || w.week_start >= data.complete_since);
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

  return (
    <section data-region="hero" aria-labelledby="hero-heading">
      <div className="flex items-center">
        <h2 id="hero-heading" className="text-sm" style={{ color: C.textMuted }}>{t("week")}</h2>
        {info}
      </div>
      <div className="mt-1 grid grid-cols-1 lg:grid-cols-2 gap-x-16 gap-y-8 lg:grid-rows-[auto_1fr]">
        {metric === "local" ? (
          <div className="lg:row-span-2" data-testid="hero-local">
            <Fact value={formatTokens(now.local.tokens, locale)} word={t("tokens")} loud end={localPrice} />
            {share !== null && <Below>{t("share", { share: formatPercent(share, locale) })}</Below>}
            <CostSplit models={data.models} metric={metric} />
          </div>
        ) : (
          <div className="lg:row-span-2" data-testid="hero-list">
            {!hasUsage(slice) ? (
              <Fact value={tp("sources.empty")} word={null} loud />
            ) : (
              <Fact value={slice.list_usd === null ? tp("noPrice") : formatMoney(slice.list_usd, locale)} word={slice.list_usd === null ? null : t("list")} loud />
            )}
            <Change now={slice.list_usd} before={before && pick(before, metric).list_usd} />
            <CostSplit models={data.models} metric={metric} />
          </div>
        )}

        {metric === "cloud" ? (
          <div data-testid="hero-cloud">
            <Fact value={formatTokens(now.cloud.tokens, locale)} word={t("tokens")} />
            {share !== null && <Below>{t("share", { share: formatPercent(1 - share, locale) })}</Below>}
          </div>
        ) : (
          <div data-testid="hero-share">
            {metric === "all" && share !== null && <Fact value={formatPercent(share, locale)} word={t("local")} end={localPrice} />}
            <WeekBars weeks={weeks} />
          </div>
        )}

        {/* Own boxes send no bill, so there is nothing to say on Local. */}
        {metric !== "local" && data.paid_week_usd !== null && (
          <div data-testid="hero-paid">
            <Fact value={formatMoney(data.paid_week_usd, locale)} word={t("paid")} />
          </div>
        )}
      </div>
    </section>
  );
}

function Fact({ value, word, loud = false, end = null }: { value: string; word: string | null; loud?: boolean; end?: ReactNode }) {
  return (
    <p className="flex items-baseline gap-x-2">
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

/** Against the same weekdays of last week; nothing when one side is unknown. */
function Change({ now, before }: { now: number | null; before: number | null }) {
  const t = useTranslations("insights.hero");
  const locale = useLocale();
  if (now === null || before === null || before <= 0) return null;
  const change = now / before - 1;
  const pct = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 0 }).format(Math.abs(change));
  const text =
    Math.abs(change) < 0.005 ? t("same") : change < 0 ? t("down", { pct }) : change >= 1 ? t("times", { times: Math.round(change + 1) }) : t("up", { pct });
  return <Below testId="hero-change">{text}</Below>;
}

/** The direction (local first, ADR-086): one bar per week, this week bright. */
function WeekBars({ weeks }: { weeks: OverviewWeek[] }) {
  const t = useTranslations("insights.hero");
  const locale = useLocale();
  if (weeks.length < 2) return null;
  const shares = weeks.map((w) => localShare(w));
  const max = Math.max(0.05, ...shares.map((s) => s ?? 0));
  const label = (w: OverviewWeek) => t("weekNo", { week: weekNumber(w.week) });
  return (
    <div className="mt-4">
      <ol className="flex items-end gap-1 h-16" style={{ borderBottom: `1px solid ${C.border}` }} aria-label={t("weeksAria")} data-testid="hero-weeks">
        {weeks.map((w, i) => (
          <li key={w.week} className="flex-1 h-full flex flex-col justify-end" aria-label={`${label(w)}: ${formatPercent(shares[i] ?? 0, locale)}`} title={`${label(w)}: ${formatPercent(shares[i] ?? 0, locale)}`}>
            <span
              className="block rounded-t-sm"
              style={{ height: `${Math.max(3, ((shares[i] ?? 0) / max) * 100)}%`, background: i === weeks.length - 1 ? C.accent : alpha(C.accent, 0.42) }}
            />
          </li>
        ))}
      </ol>
      <div className="mt-1 flex justify-between text-xs tabular-nums" style={{ color: C.textMuted }} aria-hidden>
        <span>{label(weeks[0])}</span>
        <span>{label(weeks[weeks.length - 1])}</span>
      </div>
    </div>
  );
}
