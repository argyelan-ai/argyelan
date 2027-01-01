"use client";

/**
 * Insights — what the AI work is worth, and how much of it the own boxes did.
 * Four blocks: the period (InsightsHero), when (UsageHeatmap), where from
 * (UsageSources) and which models (UsageModels). A click on a day of the map or
 * a week's bar filters all of them (useInsightsFilter); a second click, Esc or
 * the way back at the top returns to this week. The days are already here, so
 * the big numbers follow at once; the lists are asked for and step back until
 * they come. One answer from the backend
 * feeds all of them, so no two numbers on the page can disagree. The switch
 * All · Cloud · Local moves everything together. Numbers and shapes carry the
 * page; what they mean and what is missing stands in one sheet (UsageInfo).
 * Days and weeks are counted in the browser's time zone.
 */

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import AppShell from "@/components/layout/AppShell";
import { PAGE_WIDE } from "@/components/layout/AppShellWidth";
import { api, getStoredUser } from "@/lib/api";
import { NEW_CHAT_HREF } from "@/lib/chatLinks";
import { C, STATUS_TEXT } from "@/lib/colors";
import { answeredEarly, browserTimeZone, formatMoney, hasUsage, knownPeriod, periodEnd, periodTotals, pick as side, type HeatMetric, type Period, type UsageOverview } from "@/lib/insights";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useAppStore } from "@/lib/store";
import { MetricSwitch } from "@/components/insights/MetricSwitch";
import { InsightsHero, fade } from "@/components/insights/InsightsHero";
import { PeriodHead } from "@/components/insights/PeriodHead";
import { useInsightsFilter } from "@/components/insights/useInsightsFilter";
import { UsageHeatmap } from "@/components/insights/UsageHeatmap";
import { UsageModels } from "@/components/insights/UsageModels";
import { UsageInfo } from "@/components/insights/UsageInfo";
import { UsageSources } from "@/components/insights/UsageSources";
import { measuredDate, usePeriodName } from "@/components/insights/words";

const DAYS = 371; // 53 weeks: the desktop grid shows 52 plus the running one
const WEEKS = 12;
const REFRESH = 5 * 60_000;
/** A period that is over hardly changes (a late booking can), so going back to it asks nobody for a while. */
const PAST_KEPT = 30 * 60_000;

/**
 * What an account may see differs (paid money, the terminal), and signing out
 * and in keeps the cache of the tab: the account is part of the key. It is read
 * where the sign-in writes it, because the store still holds the account before
 * until the shell has drawn once.
 */
const overviewKey = () => ["intelligence", "overview", getStoredUser()?.id ?? null, DAYS, WEEKS];

/** The server is older than the page: it answered, but about this week. Asking again changes nothing. */
class PeriodNotKnown extends Error {}

/** End the terminal source, or count it again; every overview query asks the server afterwards. */
function useEndSource() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ended }: { id: "terminal"; ended: boolean }) =>
      api.intelligence.setSourceEnded(id, ended),
    onSuccess: () => client.invalidateQueries({ queryKey: ["intelligence", "overview"] }),
  });
}

export default function InsightsPage() {
  const t = useTranslations("insights");
  const tz = browserTimeZone();
  const isAdmin = useAppStore((s) => s.currentUser?.role === "admin");
  const [metric, setMetric] = useState<HeatMetric>("all");
  const overview = useQuery({
    queryKey: [...overviewKey(), tz],
    queryFn: () => api.intelligence.overview(DAYS, WEEKS, tz),
    refetchInterval: REFRESH,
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
            <Numbers data={data} metric={metric} tz={tz} isAdmin={isAdmin} />
          </>
        )}
      </div>
    </AppShell>
  );
}

/** Everything the filter moves. */
function Numbers({ data, metric, tz, isAdmin }: { data: UsageOverview; metric: HeatMetric; tz: string | undefined; isAdmin: boolean }) {
  const t = useTranslations("insights");
  const locale = useLocale();
  const { filter, ...change } = useInsightsFilter();
  const below = useRef<HTMLDivElement>(null);
  const pick = (p: Period | null) => {
    keepPlace(below.current);
    change.pick(p);
  };
  const toggle = (p: Period) => {
    keepPlace(below.current);
    change.toggle(p);
  };
  const period = knownPeriod(data.days, filter.period);
  const range = period && { from: period.date, to: periodEnd(period) };
  const today = data.days[data.days.length - 1].date;
  const name = usePeriodName(today);
  const number = useRef<HTMLParagraphElement>(null);

  const picked = useQuery({
    queryKey: [...overviewKey(), tz, range?.from, range?.to],
    // The signal ends the request of a pick that was left again: tapping along the map leaves one running, not ten.
    queryFn: async ({ signal }) => {
      const answer = await api.intelligence.overview(DAYS, WEEKS, tz, range!, signal);
      // A server from before the parameter answers with this week: that is not this day.
      if (answer.period?.from !== range!.from || answer.period.to !== range!.to) throw new PeriodNotKnown();
      return answer;
    },
    enabled: range !== null,
    retry: (failures, error) => failures < 1 && !(error instanceof PeriodNotKnown),
    // Judged by the answer, not by the clock: a page left open over midnight
    // asks once more for the day that has ended since.
    staleTime: ({ state }) => (state.data && range && !answeredEarly(state.data, range.to) ? PAST_KEPT : 0),
    refetchInterval: ({ state }) => (state.data && range && answeredEarly(state.data, range.to) ? REFRESH : false),
    gcTime: PAST_KEPT,
  });
  // The last numbers that stood here: they stay, stepped back, until the new ones come.
  const settled = period ? picked.data : data;
  const [last, setLast] = useState(data);
  useEffect(() => {
    if (settled) setLast(settled);
  }, [settled]);
  // A day that is over can still grow (a late booking). The map hears of it with
  // the next refresh, so the head follows the newer answer at once, and the
  // lists are asked for again.
  const outdated = period !== null && !!picked.data && Date.parse(data.generated_at) > Date.parse(picked.data.generated_at)
    && JSON.stringify(periodTotals(data.days, period, null, null).now) !== JSON.stringify(periodTotals(picked.data.days, period, null, null).now);
  const { refetch } = picked;
  useEffect(() => {
    if (outdated) void refetch({ cancelRefetch: false });
  }, [outdated, data.generated_at, refetch]);
  const failed = period !== null && (!picked.data || outdated) && picked.isError && !picked.isFetching;
  const lists = failed ? null : (settled ?? last);
  const busy = !settled && !failed;

  useEscapeKey((e) => {
    if (!e.defaultPrevented && !document.querySelector('[role="dialog"],[role="menu"]')) pick(null);
  }, period !== null);

  const end = period && periodEnd(period);
  const endSource = useEndSource();
  const missing = period && end ? [
    ...(data.complete_since && period.date < data.complete_since
      ? [t("hero.incompleteBefore", { date: new Intl.DateTimeFormat(locale, { day: "numeric", month: "long", timeZone: "UTC" }).format(new Date(`${data.complete_since}T00:00:00Z`)) })]
      : []),
    ...data.sources.flatMap((s) => (s.stale && s.measured_at && dayOf(s.measured_at, data.tz) <= end
      ? [t("stale", { source: t(`sources.short.${s.id as "chats"}`), date: measuredDate(s.measured_at, locale, false) })]
      : [])),
  ] : [];
  const totals = periodTotals((outdated || !settled ? data : settled).days, period, data.complete_since, staleDay(data));
  const shown = side(totals.now, metric);
  const value = !hasUsage(shown)
    ? t("hero.none")
    : shown.list_usd === null ? t("noPrice") : formatMoney(shown.list_usd, locale);

  return (
    <>
      <PeriodHead name={period && name(period)} value={value} number={number} info={<UsageInfo data={{ ...data, ...(lists && !busy ? { sources: lists.sources, services: lists.services, models: lists.models } : notKnown(data)) }} period={period} isAdmin={isAdmin} />} onBack={() => pick(null)} />
      <InsightsHero
        totals={totals}
        missing={missing}
        parts={lists && { models: lists.models, paid: lists.paid_week_usd }}
        bills={data.paid_week_usd !== null}
        busy={busy}
        metric={metric}
        // Weeks before counting was complete would show a share of something else.
        weeks={data.weeks.filter((w) => !data.complete_since || w.week_start >= data.complete_since)}
        period={period}
        onPick={(p) => (knownPeriod(data.days, p) ? toggle(p) : pick(null))}
        number={number}
      />
      <div className="mt-12">
        <UsageHeatmap
          days={data.days}
          metric={metric}
          completeSince={data.complete_since}
          staleSince={staleDay(data)}
          period={period}
          onPick={toggle}
          onStep={(p) => pick(knownPeriod(data.days, p))}
        />
      </div>
      <div ref={below} className="mt-12">
        {lists ? (
          <div className={`grid grid-cols-1 lg:grid-cols-2 gap-x-16 gap-y-12 ${fade(busy)}`} aria-busy={busy} data-testid="insights-lists">
            {/* Whether a source is quiet is about now, not about the picked days. */}
            <UsageSources
              data={lists}
              metric={metric}
              past={period !== null}
              onResume={() => endSource.mutate({ id: "terminal", ended: false })}
              resuming={endSource.isPending && endSource.variables?.id === "terminal"}
              resumeFailed={endSource.isError && endSource.variables?.id === "terminal"}
            />
            <UsageModels models={lists.models} metric={metric} />
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-x-2 text-sm" role="alert" data-testid="insights-lists-failed" style={{ color: C.textSecondary }}>
            <span>{t("loadFailed")}</span>
            <button type="button" onClick={() => picked.refetch()} className="min-h-11 cursor-pointer underline underline-offset-2" style={{ color: C.textPrimary }}>
              {t("retry")}
            </button>
          </div>
        )}
      </div>
    </>
  );
}

/** Until the lists are here the sheet says nothing about their days: no model without a price, no estimate. */
const notKnown = (data: UsageOverview) => ({ models: [], sources: data.sources.map((s) => ({ ...s, estimate: null })) });

/**
 * A day with little to list makes the page shorter, and a page scrolled down
 * would then jump: the map would leave the finger. So the lists keep at least
 * the part of the screen they fill right now.
 */
function keepPlace(lists: HTMLElement | null) {
  const pane = lists?.closest("main");
  if (!lists || !pane) return;
  const end = pane.getBoundingClientRect().bottom - parseFloat(getComputedStyle(pane).paddingBottom || "0");
  lists.style.minHeight = `${Math.max(0, Math.floor(end - lists.getBoundingClientRect().top))}px`;
}

/** The calendar day on which the first of the quiet sources stopped. */
function staleDay(data: UsageOverview): string | null {
  const at = data.sources.flatMap((s) => (s.stale && s.measured_at ? [s.measured_at] : [])).sort()[0];
  return at ? dayOf(at, data.tz) : null;
}

const dayOf = (at: string, timeZone: string) => new Intl.DateTimeFormat("en-CA", { timeZone }).format(new Date(at));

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
  const end = useEndSource();
  const stale = data.sources.filter((s) => s.stale);
  if (stale.length === 0) return null;
  return (
    <div className="mb-2 flex flex-col gap-2 md:mt-3" role="status" data-testid="insights-stale">
      {stale.map((s) => (
        <p key={s.id} className="flex max-w-prose flex-wrap items-center gap-x-2 gap-y-1 text-sm" style={{ color: C.textPrimary }}>
          <AlertTriangle size={16} aria-hidden className="shrink-0" style={{ color: STATUS_TEXT.warning }} />
          <span>{s.measured_at
              ? t("stale", { source: t(`sources.short.${s.id as "chats"}`), date: measuredDate(s.measured_at, locale, false) })
              : t("staleNever", { source: t(`sources.short.${s.id as "chats"}`) })}</span>
          {s.id === "terminal" && (
            <button
              type="button"
              onClick={() => end.mutate({ id: "terminal", ended: true })}
              disabled={end.isPending && end.variables?.id === "terminal"}
              className="min-h-11 cursor-pointer text-sm underline underline-offset-2 disabled:cursor-default disabled:opacity-50"
              style={{ color: C.textSecondary }}
            >
              {t("notUsed")}
            </button>
          )}
          {end.isError && end.variables?.id === "terminal" && (
            <span role="alert" className="text-sm" style={{ color: STATUS_TEXT.error }}>{t("saveFailed")}</span>
          )}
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
