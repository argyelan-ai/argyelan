"use client";

/**
 * Insights — what the AI work is worth, and how much of it the own boxes did.
 * Four blocks: this week (InsightsHero), when (UsageHeatmap), where from
 * (UsageSources) and which models (UsageModels). One answer from the backend
 * feeds all of them, so no two numbers on the page can disagree. The switch
 * All · Cloud · Local moves everything together. Numbers and shapes carry the
 * page; what they mean and what is missing stands in one sheet (UsageInfo).
 * Days and weeks are counted in the browser's time zone.
 */

import { useState } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import AppShell from "@/components/layout/AppShell";
import { PAGE_WIDE } from "@/components/layout/AppShellWidth";
import { api } from "@/lib/api";
import { NEW_CHAT_HREF } from "@/lib/chatLinks";
import { C, STATUS_TEXT } from "@/lib/colors";
import { browserTimeZone, hasUsage, type HeatMetric, type UsageOverview } from "@/lib/insights";
import { useAppStore } from "@/lib/store";
import { MetricSwitch } from "@/components/insights/MetricSwitch";
import { InsightsHero } from "@/components/insights/InsightsHero";
import { UsageHeatmap } from "@/components/insights/UsageHeatmap";
import { UsageModels } from "@/components/insights/UsageModels";
import { UsageInfo } from "@/components/insights/UsageInfo";
import { UsageSources } from "@/components/insights/UsageSources";
import { measuredDate } from "@/components/insights/words";

const DAYS = 371; // 53 weeks: the desktop grid shows 52 plus the running one
const WEEKS = 12;

export default function InsightsPage() {
  const t = useTranslations("insights");
  const tz = browserTimeZone();
  const isAdmin = useAppStore((s) => s.currentUser?.role === "admin");
  const [metric, setMetric] = useState<HeatMetric>("all");
  const overview = useQuery({
    queryKey: ["intelligence", "overview", DAYS, WEEKS, tz],
    queryFn: () => api.intelligence.overview(DAYS, WEEKS, tz),
    refetchInterval: 5 * 60_000,
  });
  const data = overview.data;
  const failed = !data && overview.isError;
  const empty = data !== undefined && isEmpty(data);

  const switchable = !failed && !empty;

  return (
    <AppShell mobileAction={switchable ? <MetricSwitch value={metric} onChange={setMetric} compact /> : undefined}>
      <div className={PAGE_WIDE}>
        {/* The phone has both, title and switch, in its app bar. */}
        <div className="hidden md:flex items-center justify-between gap-3">
          <h1 className="hidden md:block display tracking-tight text-title font-semibold" style={{ color: C.textPrimary }}>
            {t("title")}
          </h1>
          {/* Rendered at once, not after the data: the switch is part of the
              title row, and appearing late moved the row (CLS 0.51). */}
          {switchable && <MetricSwitch value={metric} onChange={setMetric} />}
        </div>

        {failed ? (
          <div className="mt-6" role="alert" data-testid="insights-failed">
            <p className="text-sm" style={{ color: C.textSecondary }}>{t("loadFailed")}</p>
            <button
              type="button"
              onClick={() => overview.refetch()}
              disabled={overview.isFetching}
              className="mt-4 min-h-11 px-4 rounded-md text-sm font-medium cursor-pointer disabled:cursor-default"
              style={{ background: C.accent, color: C.onAccent }}
            >
              {t("retry")}
            </button>
          </div>
        ) : !data ? (
          <InsightsSkeleton />
        ) : empty ? (
          <div className="mt-6 max-w-prose" data-testid="insights-empty">
            <div className="flex items-center">
              <h2 className="text-base font-semibold" style={{ color: C.textPrimary }}>{t("empty.title")}</h2>
              <UsageInfo data={data} isAdmin={isAdmin} />
            </div>
            <StaleNote data={data} />
            <Link
              href={NEW_CHAT_HREF}
              className="mt-4 inline-flex items-center min-h-11 px-4 rounded-md text-sm font-medium"
              style={{ background: C.accent, color: C.onAccent }}
            >
              {t("empty.action")}
            </Link>
          </div>
        ) : (
          <>
            {overview.isError && <OldNumbers at={data.generated_at} again={() => overview.refetch()} busy={overview.isFetching} />}
            <StaleNote data={data} />
            <InsightsHero data={data} metric={metric} info={<UsageInfo data={data} isAdmin={isAdmin} />} />
            <div className="mt-12">
              <UsageHeatmap days={data.days} metric={metric} completeSince={data.complete_since} staleSince={staleDay(data)} />
            </div>
            <div className="mt-12 grid grid-cols-1 lg:grid-cols-2 gap-x-16 gap-y-12">
              <UsageSources data={data} metric={metric} />
              <UsageModels models={data.models} metric={metric} />
            </div>
          </>
        )}
      </div>
    </AppShell>
  );
}

/** The calendar day on which the first of the quiet sources stopped. */
function staleDay(data: UsageOverview): string | null {
  const at = data.sources.flatMap((s) => (s.stale && s.measured_at ? [s.measured_at] : [])).sort()[0];
  return at ? new Intl.DateTimeFormat("en-CA", { timeZone: data.tz }).format(new Date(at)) : null;
}

function isEmpty(data: UsageOverview): boolean {
  return !data.paid_week_usd && data.days.every((d) => !hasUsage(d.cloud) && !hasUsage(d.local));
}

/** Loading again failed: the numbers on the page stay, with their age and a way to try again. */
function OldNumbers({ at, again, busy }: { at: string; again: () => void; busy: boolean }) {
  const t = useTranslations("insights");
  const locale = useLocale();
  return (
    <div className="mb-2 flex flex-wrap items-center gap-x-2 text-sm md:mt-3" role="alert" data-testid="insights-old" style={{ color: C.textPrimary }}>
      <AlertTriangle size={16} aria-hidden className="shrink-0" style={{ color: STATUS_TEXT.warning }} />
      <span>{t("old", { date: measuredDate(at, locale) })}</span>
      <button type="button" onClick={again} disabled={busy} className="min-h-11 cursor-pointer underline underline-offset-2 disabled:cursor-default">
        {t("retry")}
      </button>
    </div>
  );
}

/** A source that went quiet looks like little usage — so it is said up here. */
function StaleNote({ data }: { data: UsageOverview }) {
  const t = useTranslations("insights");
  const locale = useLocale();
  const stale = data.sources.filter((s) => s.stale);
  if (stale.length === 0) return null;
  return (
    <div className="mb-2 flex flex-col gap-2 md:mt-3" role="status" data-testid="insights-stale">
      {stale.map((s) => (
        <p key={s.id} className="flex max-w-prose items-center gap-2 text-sm" style={{ color: C.textPrimary }}>
          <AlertTriangle size={16} aria-hidden className="shrink-0" style={{ color: STATUS_TEXT.warning }} />
          <span>{s.measured_at
              ? t("stale", { source: t(`sources.short.${s.id as "chats"}`), date: measuredDate(s.measured_at, locale, false) })
              : t("staleNever", { source: t(`sources.short.${s.id as "chats"}`) })}</span>
        </p>
      ))}
    </div>
  );
}

/** Placeholder at about the final height of the blocks (no jump on the phone). */
function InsightsSkeleton() {
  const block = "rounded-lg motion-safe:animate-pulse";
  const fill = { background: C.bgElevated };
  return (
    <div aria-busy="true" data-testid="insights-skeleton">
      <div className={`md:mt-6 h-124 lg:h-72 ${block}`} style={fill} />
      <div className={`mt-12 h-76 md:h-72 lg:h-80 ${block}`} style={fill} />
      <div className="mt-12 grid grid-cols-1 lg:grid-cols-2 gap-x-16 gap-y-12">
        <div className={`h-72 ${block}`} style={fill} />
        <div className={`h-72 ${block}`} style={fill} />
      </div>
    </div>
  );
}
