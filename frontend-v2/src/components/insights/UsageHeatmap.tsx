"use client";

/**
 * Insights → "Activity": one cell per day like the GitHub
 * contribution graph — 26 weeks on the phone, 52 from 1024 px. Colour =
 * written tokens in five brightness steps of the accent by quartiles
 * (DESIGN.md: colour means status, so no green). The page's switch (All ·
 * Cloud · Local) picks which tokens colour the days and what the day row says.
 * With the wide scope a thin line marks where counting became complete; a day
 * left of it says "only Argyelan" when it is picked.
 *
 * A cell is ~12 px — too small to aim at on a phone — so the day row below
 * has 44 px arrows; tapping a cell selects it too. The day text starts on the
 * grid's edge (K9: two left edges).
 */

import { useMemo, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { C, alpha } from "@/lib/colors";
import {
  heatmapGrid,
  formatMoney, formatTokens,
  hasUsage,
  pick,
  shiftDay,
  type HeatLevel,
  type HeatMetric,
  type OverviewDay,
} from "@/lib/insights";

const CELL = 12;
const GAP = 3;
const PITCH = CELL + GAP;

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
}: {
  days: OverviewDay[];
  metric?: HeatMetric;
  /** Days before this one hold only work on Argyelan; null: no such line. */
  completeSince?: string | null;
  /** From this day on a source has been quiet: a share would be wrong. */
  staleSince?: string | null;
}) {
  const t = useTranslations("insights.heatmap");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const today = days[days.length - 1]?.date ?? "";
  const [selected, setSelected] = useState(today);
  const day = days.find((d) => d.date === selected);

  const dayLabel = (iso: string) =>
    new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", timeZone: "UTC" }).format(
      new Date(`${iso}T00:00:00Z`),
    );
  const slice = day ? pick(day, metric) : null;
  const stale = staleSince !== null && selected >= staleSince;
  const partial = completeSince !== null && selected < completeSince;

  return (
    <section data-region="heatmap" aria-labelledby="heatmap-heading" className="min-w-0">
      <h2 id="heatmap-heading" className="text-base font-semibold" style={{ color: C.textPrimary }}>
        {t("title")}
      </h2>

      <div className="mt-4 lg:hidden">
        <Grid days={days} completeSince={completeSince} weeks={26} metric={metric} selected={selected} onSelect={setSelected} />
      </div>
      <div className="mt-4 hidden lg:block">
        <Grid days={days} completeSince={completeSince} weeks={52} metric={metric} selected={selected} onSelect={setSelected} />
      </div>

      {/* The legend sits on the grid's own edge, not flush right (K9). */}
      <div className="mt-2 grid grid-cols-[2.75rem_1fr] text-xs" style={{ color: C.textMuted }} aria-hidden>
        <span />
        <span className="flex items-center gap-1">
          <span className="mr-1">{t("less")}</span>
          {([0, 1, 2, 3, 4] as const).map((l) => (
            <span key={l} className="inline-block size-3 rounded-dense" style={{ background: HEAT_FILL[l] }} />
          ))}
          <span className="ml-1">{t("more")}</span>
        </span>
      </div>

      <div
        className="mt-4 grid grid-cols-[2.75rem_1fr_2.75rem] items-center"
        style={{ borderTop: `1px solid ${C.border}`, borderBottom: `1px solid ${C.border}` }}
        data-testid="heatmap-day"
      >
        <button
          type="button"
          onClick={() => setSelected(shiftDay(days, selected, -1))}
          disabled={selected === days[0]?.date}
          aria-label={t("prev")}
          className="size-11 flex items-center justify-center cursor-pointer disabled:cursor-default disabled:opacity-40"
          style={{ color: C.textSecondary }}
        >
          <ChevronLeft size={18} aria-hidden />
        </button>
        <p className="flex min-w-0 items-baseline gap-2 py-1 text-sm tabular-nums" aria-live="polite">
          <span className="shrink-0 font-medium whitespace-nowrap" style={{ color: C.textPrimary }}>{selected && dayLabel(selected)}</span>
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
        <button
          type="button"
          onClick={() => setSelected(shiftDay(days, selected, 1))}
          disabled={selected === today}
          aria-label={t("next")}
          className="size-11 flex items-center justify-center cursor-pointer disabled:cursor-default disabled:opacity-40"
          style={{ color: C.textSecondary }}
        >
          <ChevronRight size={18} aria-hidden />
        </button>
      </div>
    </section>
  );
}

function Grid({
  days,
  completeSince,
  weeks,
  metric,
  selected,
  onSelect,
}: {
  days: OverviewDay[];
  completeSince: string | null;
  weeks: number;
  metric: HeatMetric;
  selected: string;
  onSelect: (date: string) => void;
}) {
  const t = useTranslations("insights.heatmap");
  const locale = useLocale();
  const grid = useMemo(() => heatmapGrid(days, weeks, metric), [days, weeks, metric]);
  const cellTitle = (date: string, value: number) => `${date} · ${formatTokens(value, locale)}`;
  const month = new Intl.DateTimeFormat(locale, { month: "short", timeZone: "UTC" });
  const weekday = new Intl.DateTimeFormat(locale, { weekday: "short", timeZone: "UTC" });
  // 2026-09-28 is a Monday: rows 0 (Mon), 2 (Wed), 4 (Fri) get a label.
  const rowLabel = (row: number) => weekday.format(new Date(Date.UTC(2026, 8, 28 + row)));
  const width = weeks * PITCH - GAP;
  const height = 7 * PITCH - GAP;
  const selectedCol = grid.columns.findIndex((cells) => cells.some((c) => c?.date === selected));
  const selectedAt =
    selectedCol < 0 ? null : { col: selectedCol, row: grid.columns[selectedCol].findIndex((c) => c?.date === selected) };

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
        viewBox={`-2 -2 ${width + 4} ${height + 4}`}
        className="w-full h-auto block"
        role="img"
        aria-label={t("gridAria", { weeks })}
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
                data-date={cell.date}
                data-level={cell.level}
                onClick={cell.inWindow ? () => onSelect(cell.date) : undefined}
                className={cell.inWindow ? "cursor-pointer" : undefined}
              >
                <title>{cellTitle(cell.date, cell.value)}</title>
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
        {selectedAt && (
          // A ring around the cell, not a stroke on it: a stroke vanishes on the brightest level.
          <rect
            x={selectedAt.col * PITCH - 2}
            y={selectedAt.row * PITCH - 2}
            width={CELL + 4}
            height={CELL + 4}
            rx={3}
            fill="none"
            stroke={C.textPrimary}
            strokeWidth={1.5}
            pointerEvents="none"
            data-testid="heatmap-selected"
          />
        )}
      </svg>
    </div>
  );
}
