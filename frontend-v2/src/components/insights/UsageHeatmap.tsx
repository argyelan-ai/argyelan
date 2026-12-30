"use client";

/**
 * Insights → "Activity": one cell per day like the GitHub
 * contribution graph — 26 weeks on the phone, 52 from 1024 px. Colour =
 * written tokens in five brightness steps of the accent by quartiles
 * (DESIGN.md: colour means status, so no green). The page's switch (All ·
 * Cloud · Local) picks which tokens colour the days and what the day row says.
 * With the wide scope a thin line marks where counting became complete.
 *
 * A click on a day filters the whole page to it, a second one takes it back.
 * What is picked keeps its colour and gets a ring, the rest steps back. A cell
 * is ~12 px, too small to aim at on a phone, so the row below has 44 px arrows.
 * Without a pick the row tells today; with one the top of the page tells the
 * day, so the row only names where its arrows lead: the day (or the week)
 * before and after.
 *
 * For the keyboard and a screen reader the map is one stop: the day the focus
 * stands on is a button with its name, its number and whether it is picked;
 * the arrow keys carry the focus from day to day.
 */

import { type CSSProperties, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { C, alpha } from "@/lib/colors";
import {
  heatmapGrid,
  formatMoney, formatTokens,
  hasUsage,
  neighbour,
  periodEnd,
  pick,
  shiftDay,
  type Period,
  type HeatLevel,
  type HeatMetric,
  type OverviewDay,
} from "@/lib/insights";
import { usePeriodName } from "./words";

const CELL = 12;
const GAP = 3;
const PITCH = CELL + GAP;

/** Days that are not picked, and the legend that explains them. */
const STEPPED_BACK = 0.4;

export const HEAT_FILL: Record<HeatLevel, string> = {
  0: C.borderActive,
  1: alpha(C.accent, 0.22),
  2: alpha(C.accent, 0.42),
  3: alpha(C.accent, 0.66),
  4: C.accent,
};

export function UsageHeatmap({
  days,
  metric = "all",
  completeSince = null,
  staleSince = null,
  period,
  onPick,
  onStep,
}: {
  days: OverviewDay[];
  metric?: HeatMetric;
  /** Days before this one hold only work on Argyelan; null: no such line. */
  completeSince?: string | null;
  /** From this day on a source has been quiet: a share would be wrong. */
  staleSince?: string | null;
  period: Period | null;
  /** A click on a day: picks it, or takes it back. */
  onPick: (p: Period) => void;
  /** An arrow: goes there. */
  onStep: (p: Period) => void;
}) {
  const t = useTranslations("insights.heatmap");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const today = days[days.length - 1]?.date ?? "";
  const day = days[days.length - 1];
  const name = usePeriodName(today);

  // Without a pick the row stands on today, so back is yesterday.
  const from: Period = period ?? { kind: "day", date: today };
  const steps = { prev: neighbour(days, from, -1), next: neighbour(days, from, 1) };
  const slice = day ? pick(day, metric) : null;
  const stale = staleSince !== null && today >= staleSince;
  const partial = completeSince !== null && today < completeSince;

  return (
    <section data-region="heatmap" aria-labelledby="heatmap-heading" className="min-w-0">
      <h2 id="heatmap-heading" className="text-base font-semibold" style={{ color: C.textPrimary }}>
        {t("title")}
      </h2>

      <div className="mt-4 lg:hidden">
        <Grid days={days} completeSince={completeSince} weeks={26} metric={metric} period={period} onPick={onPick} />
      </div>
      <div className="mt-4 hidden lg:block">
        <Grid days={days} completeSince={completeSince} weeks={52} metric={metric} period={period} onPick={onPick} />
      </div>

      {/* The legend sits on the grid's own edge, not flush right (K9). */}
      <div className="mt-2 grid grid-cols-[2.75rem_1fr] text-xs" style={{ color: C.textMuted }} aria-hidden>
        <span />
        <span className="flex items-center gap-1">
          <span className="mr-1">{t("less")}</span>
          {([0, 1, 2, 3, 4] as const).map((l) => (
            <span key={l} className="inline-block size-3 rounded-dense transition-opacity motion-reduce:transition-none" style={{ background: HEAT_FILL[l], opacity: period ? STEPPED_BACK : 1 }} />
          ))}
          <span className="ml-1">{t("more")}</span>
        </span>
      </div>

      <div
        className="mt-4 flex items-center justify-between"
        style={{ borderTop: `1px solid ${C.border}`, borderBottom: `1px solid ${C.border}` }}
        data-testid="heatmap-day"
      >
        <Step to={steps.prev} label={t(from.kind === "day" ? "prev" : "prevWeek")} name={period && steps.prev && name(steps.prev, true)} onStep={onStep} back />
        {!period && (
          <p className="flex min-w-0 flex-1 items-baseline gap-2 py-1 text-sm tabular-nums">
            <span className="shrink-0 font-medium whitespace-nowrap" style={{ color: C.textPrimary }}>{today && name(from, true)}</span>
            <span className="min-w-0 text-xs" style={{ color: C.textSecondary }}>
              {[
                ...(!slice || !hasUsage(slice)
                  ? [t("dayEmpty")]
                  : [t("dayTokens", { tokens: formatTokens(slice.tokens, locale) }), slice.list_usd === null ? tp("noPrice") : formatMoney(slice.list_usd, locale)]),
                partial ? t("dayPartial") : null,
                stale ? t("dayStale") : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </p>
        )}
        <Step to={steps.next} label={t(from.kind === "day" ? "next" : "nextWeek")} name={period && steps.next && name(steps.next, true)} onStep={onStep} />
      </div>
    </section>
  );
}

/** One arrow of the row: 44 px, with the name of the day it leads to while something is picked. */
function Step({ to, label, name, onStep, back = false }: { to: Period | null; label: string; name: string | null; onStep: (p: Period) => void; back?: boolean }) {
  const Arrow = back ? ChevronLeft : ChevronRight;
  return (
    <button
      type="button"
      onClick={to ? () => onStep(to) : undefined}
      disabled={!to}
      aria-label={name ? `${label}: ${name}` : label}
      className={`flex h-11 min-w-11 items-center text-sm tabular-nums cursor-pointer disabled:cursor-default disabled:opacity-40 ${back ? "" : "flex-row-reverse"}`}
      style={{ color: C.textSecondary }}
    >
      <span className="flex size-11 items-center justify-center"><Arrow size={18} aria-hidden /></span>
      {name}
    </button>
  );
}

function Grid({
  days,
  completeSince,
  weeks,
  metric,
  period,
  onPick,
}: {
  days: OverviewDay[];
  completeSince: string | null;
  weeks: number;
  metric: HeatMetric;
  period: Period | null;
  onPick: (p: Period) => void;
}) {
  const t = useTranslations("insights.heatmap");
  const svg = useRef<SVGSVGElement>(null);
  const locale = useLocale();
  const grid = useMemo(() => heatmapGrid(days, weeks, metric), [days, weeks, metric]);
  const month = new Intl.DateTimeFormat(locale, { month: "short", timeZone: "UTC" });
  const weekday = new Intl.DateTimeFormat(locale, { weekday: "short", timeZone: "UTC" });
  // 2026-09-28 is a Monday: rows 0 (Mon), 2 (Wed), 4 (Fri) get a label.
  const rowLabel = (row: number) => weekday.format(new Date(Date.UTC(2026, 8, 28 + row)));
  const width = weeks * PITCH - GAP;
  const height = 7 * PITCH - GAP;
  const today = days[days.length - 1]?.date ?? "";
  const name = usePeriodName(today);
  const find = (date: string) => {
    const col = grid.columns.findIndex((cells) => cells.some((c) => c?.date === date));
    return col < 0 ? null : { col, row: grid.columns[col].findIndex((c) => c?.date === date) };
  };
  const pickedAt = period && find(period.date);
  const isPicked = (date: string) => !!period && date >= period.date && date <= periodEnd(period);

  const cellName = (date: string, value: number) => `${name({ kind: "day", date })}: ${value > 0 ? t("dayTokens", { tokens: formatTokens(value, locale) }) : t("dayEmpty")}`;

  // One stop for Tab, on the picked day or today; the arrow keys walk, Enter picks.
  const [cursor, setCursor] = useState<string | null>(null);
  const start = period && find(periodEnd(period)) ? periodEnd(period) : today;
  const stop = cursor ?? start;
  const cursorAt = cursor ? find(cursor) : null;
  useLayoutEffect(() => {
    // The focus goes along, else nobody hears the day.
    if (cursor) svg.current?.querySelector<SVGRectElement>(`[data-date="${cursor}"]`)?.focus({ preventScroll: true });
  }, [cursor]);
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      onPick({ kind: "day", date: stop });
      return;
    }
    const by = { ArrowUp: -1, ArrowDown: 1, ArrowLeft: -7, ArrowRight: 7 }[e.key];
    if (by === undefined) return;
    e.preventDefault();
    let to = stop;
    for (let i = 0; i < Math.abs(by); i++) to = shiftDay(days, to, by < 0 ? -1 : 1);
    if (find(to)) setCursor(to);
  };

  // The first column whose Monday lies on or after the day counting became complete.
  const lineCol = completeSince ? grid.columns.findIndex((cells) => (cells[0]?.date ?? "") >= completeSince) : -1;

  return (
    <div className="grid grid-cols-[2.75rem_1fr]">
      <div />
      <div className="relative h-4 text-xs" style={{ color: C.textMuted }} aria-hidden>
        {grid.months.map((m) => (
          <span key={`${m.col}-${m.month}`} className="absolute top-0" style={{ left: `${(m.col / weeks) * 100}%` }}>
            {month.format(new Date(Date.UTC(2026, m.month, 1)))}
          </span>
        ))}
      </div>
      <div className="grid grid-rows-7 text-xs leading-none" style={{ color: C.textMuted }} aria-hidden>
        {[0, 1, 2, 3, 4, 5, 6].map((row) => (
          <span key={row} className="flex items-center">{row % 2 === 0 && row < 6 ? rowLabel(row) : ""}</span>
        ))}
      </div>
      <svg
        ref={svg}
        viewBox={`-2 -2 ${width + 4} ${height + 4}`}
        overflow="visible"
        style={{ "--cell-over": alpha(C.textPrimary, 0.5) } as CSSProperties}
        className="w-full h-auto block"
        role="group"
        aria-label={t("gridAria", { weeks })}
        onKeyDown={onKeyDown}
        onFocus={(e) => e.target.matches(":focus-visible") && setCursor(stop)}
        onBlur={(e) => !e.currentTarget.contains(e.relatedTarget) && setCursor(null)}
        data-testid={`heatmap-grid-${weeks}`}
      >
        {grid.columns.map((cells, col) =>
          cells.map((cell, row) =>
            cell ? (
              <rect
                key={cell.date}
                x={col * PITCH}
                y={row * PITCH}
                width={CELL}
                height={CELL}
                rx={2}
                fill={HEAT_FILL[cell.level]}
                // The gap around the cell takes the click too.
                strokeWidth={GAP}
                pointerEvents="all"
                {...(cell.date === stop
                  ? { role: "button", tabIndex: 0, "aria-label": cellName(cell.date, cell.value), "aria-pressed": period?.kind === "day" && isPicked(cell.date) }
                  : { "aria-hidden": true })}
                opacity={period && !isPicked(cell.date) ? STEPPED_BACK : 1}
                data-date={cell.date}
                data-level={cell.level}
                onClick={cell.inWindow ? () => onPick({ kind: "day", date: cell.date }) : undefined}
                className={`stroke-transparent outline-none ${cell.inWindow ? "cursor-pointer transition-opacity hover:stroke-(--cell-over) hover:opacity-100 motion-reduce:transition-none" : ""}`}
              >
                <title>{cellName(cell.date, cell.value)}</title>
              </rect>
            ) : null,
          ),
        )}
        {lineCol > 0 && (
          <line
            x1={lineCol * PITCH - GAP / 2}
            x2={lineCol * PITCH - GAP / 2}
            y1={-2}
            y2={height + 2}
            stroke={C.textMuted}
            strokeWidth={1}
            data-testid="heatmap-line"
          />
        )}
        {pickedAt && (
          // A ring around the day or the week, not a stroke on it: a stroke vanishes on the brightest level.
          <rect
            x={pickedAt.col * PITCH - 2}
            y={pickedAt.row * PITCH - 2}
            width={CELL + 4}
            height={(period?.kind === "week" ? height : CELL) + 4}
            rx={3}
            fill="none"
            stroke={C.textPrimary}
            strokeWidth={1.5}
            pointerEvents="none"
            data-testid="heatmap-selected"
          />
        )}
        {cursorAt && (
          <rect
            x={cursorAt.col * PITCH - 3.5}
            y={cursorAt.row * PITCH - 3.5}
            width={CELL + 7}
            height={CELL + 7}
            rx={4}
            fill="none"
            stroke={C.accent}
            strokeWidth={1.5}
            strokeDasharray="3 2"
            pointerEvents="none"
            data-testid="heatmap-cursor"
          />
        )}
      </svg>
    </div>
  );
}
