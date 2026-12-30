"use client";

/**
 * Insights → what the list price of the period is made of: one bar in one ink, a
 * line per kind below it. The bar shows money, not tokens: reading from the
 * cache is nearly all of the tokens and less than half of the price.
 * "Answers" stands first because it is the token number the rest of the page
 * counts in.
 */

import { useLocale, useTranslations } from "next-intl";
import { C, alpha } from "@/lib/colors";
import { SPLIT_KINDS, formatMoney, formatTokens, splitRows, type HeatMetric, type OverviewModel, type SplitKind } from "@/lib/insights";

/** The columns of the lists below; on the phone the price gives way to the longest name. */
const COLS = "grid grid-cols-[minmax(0,1fr)_4rem_3.75rem] md:grid-cols-[minmax(0,1fr)_4rem_4.5rem] items-center gap-2";

const SHADE: Record<SplitKind, string> = {
  answer: C.accent,
  fresh: alpha(C.accent, 0.75),
  cache_read: alpha(C.accent, 0.5),
  cache_write: alpha(C.accent, 0.28),
};

/**
 * `hold`: keep the height of all four lines, also when a kind did not occur or
 * the split is not known. While a day is picked, what lies below must not move
 * under the finger from one day to the next. Own boxes write no cache that
 * costs, so on Local that line is not kept.
 *
 * `nothing`: the period is known to hold nothing. Then the kept lines say 0,
 * which is true, instead of leaving a hole; a split that is not known stays empty.
 */
export function CostSplit({ models, metric, hold = false, nothing = false }: { models: OverviewModel[]; metric: HeatMetric; hold?: boolean; nothing?: boolean }) {
  const t = useTranslations("insights.split");
  const ts = useTranslations("insights.sources");
  const locale = useLocale();
  const rows = splitRows(models, metric) ?? [];
  if (rows.length === 0 && !hold) return null;
  const missing = hold ? SPLIT_KINDS.filter((kind) => !rows.some((r) => r.kind === kind) && !(metric === "local" && kind === "cache_write")) : [];
  const zeros = nothing && rows.length === 0;
  const priced = rows.filter((r) => (r.list_usd ?? 0) > 0);

  return (
    <div className="mt-4" data-testid={rows.length > 0 || zeros ? "cost-split" : undefined}>
      {priced.length === 0 && hold && <div className="h-2 rounded-sm" style={zeros ? { background: C.border } : undefined} aria-hidden />}
      {priced.length > 0 && (
        <div className="flex h-2 gap-px overflow-hidden rounded-sm" aria-hidden>
          {priced.map((r) => (
            <span key={r.kind} className="min-w-0.5" style={{ flex: `${r.list_usd} 0 0`, background: SHADE[r.kind] }} />
          ))}
        </div>
      )}
      <div className={`${COLS} mt-2 text-xs`} style={{ color: C.textMuted }} aria-hidden>
        <span />
        <span className={rows.length > 0 || zeros ? "text-right" : "invisible"}>{ts("tokens")}</span>
      </div>
      <ul aria-label={rows.length > 0 || zeros ? t("aria") : undefined}>
        {rows.map((r) => (
          <li key={r.kind} className={`${COLS} py-1 text-sm tabular-nums`} data-testid={`split-${r.kind}`}>
            <span className="flex min-w-0 items-center gap-2" style={{ color: C.textSecondary }}>
              <span aria-hidden className="size-2 shrink-0 rounded-sm" style={{ background: SHADE[r.kind] }} />
              {t(r.kind)}
            </span>
            <span className="text-right" style={{ color: C.textMuted }}>{formatTokens(r.tokens, locale)}</span>
            <span className="text-right" style={{ color: C.textPrimary }}>{r.list_usd === null ? "" : formatMoney(r.list_usd, locale)}</span>
          </li>
        ))}
        {missing.map((kind) => (
          <li key={kind} className={`${COLS} py-1 text-sm tabular-nums ${zeros ? "" : "invisible"}`} style={{ color: C.textMuted }} aria-hidden={!zeros} data-testid={zeros ? `split-${kind}` : undefined}>
            <span className="flex min-w-0 items-center gap-2"><span aria-hidden className="size-2 shrink-0 rounded-sm" style={{ background: SHADE[kind] }} />{t(kind)}</span>
            <span className="text-right">{formatTokens(0, locale)}</span>
            <span className="text-right">{formatMoney(0, locale)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
