"use client";

/**
 * Insights → "Where from": chats in Argyelan, the terminal, requests straight
 * to a box, further services. One line each, numbers only, never a title or a
 * folder. Together they are the number at the top, under every position of the
 * switch. A source that went quiet says when it last answered; a service
 * nobody can measure says "not measured" instead of zero.
 */

import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronDown } from "lucide-react";
import { C, STATUS_TEXT } from "@/lib/colors";
import { formatMoney, formatTokens, serviceRows, sourceRows, type HeatMetric, type OverviewService, type UsageOverview, type UsageSlice } from "@/lib/insights";
import { Unfold } from "@/components/ui/Unfold";
import { measuredDate, useServiceName } from "./words";
import { UsageHead, UsageRow, rowLine } from "./UsageRow";

export function UsageSources({ data, metric, past = false, onResume, resuming = false, resumeFailed = false }: {
  data: UsageOverview;
  metric: HeatMetric;
  /** Picked days: nothing counted then stays nothing. */
  past?: boolean;
  onResume?: () => void;
  resuming?: boolean;
  resumeFailed?: boolean;
}) {
  const t = useTranslations("insights.sources");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const rows = sourceRows(data, metric);
  const services = serviceRows(data, metric);

  // Picked days without anything: the head has said so, and the money paid.
  if (past && rows.length === 0 && !services.slice && !data.paid_week_usd) return null;
  const columns = !past || rows.length > 0 || services.slice !== null;

  return (
    <section data-region="sources" aria-labelledby="sources-heading" className="min-w-0">
      <UsageHead id="sources-heading" title={t("title")} columns={columns} />
      {rows.length + services.services.length === 0 && !services.slice ? (
        <p className="mt-3 text-sm" style={{ color: C.textSecondary }}>{past ? tp("hero.none") : t("empty")}</p>
      ) : (
        <ul className="mt-1">
          {rows.map(({ id, slice, source }) => (
            <li key={id} style={rowLine}>
              <UsageRow
                testId={`source-${id}`}
                name={t(id)}
                note={
                  source.ended_at ? (
                    <span className="block text-xs" style={{ color: C.textSecondary }}>
                      {t("until", { date: measuredDate(source.ended_at, locale, false) })}
                      {source.id === "terminal" && onResume && (
                        <button
                          type="button"
                          onClick={onResume}
                          disabled={resuming}
                          className="relative ml-2 cursor-pointer underline underline-offset-2 before:absolute before:-inset-x-2 before:-inset-y-3.5 before:content-[''] disabled:cursor-default disabled:opacity-50"
                          style={{ color: C.textSecondary }}
                        >
                          {t("countAgain")}
                        </button>
                      )}
                      {source.id === "terminal" && resumeFailed && (
                        <span role="alert" className="ml-2" style={{ color: STATUS_TEXT.error }}>{tp("saveFailed")}</span>
                      )}
                    </span>
                  ) : source.stale ? (
                    <span className="block text-xs" style={{ color: STATUS_TEXT.warning }}>
                      {source.measured_at ? t("lastRead", { date: measuredDate(source.measured_at, locale) }) : t("noRead")}
                    </span>
                  ) : null
                }
                {...numbers(slice, locale, tp("noPrice"))}
              />
            </li>
          ))}
          {(services.slice || services.services.length > 0) && <Services {...services} paid={data.paid_week_usd} />}
        </ul>
      )}
    </section>
  );
}

/** Tokens and list price of one line; without tokens there is no price to miss. */
function numbers(slice: UsageSlice, locale: string, noPrice: string) {
  return {
    tokens: formatTokens(slice.tokens, locale),
    price: slice.list_usd !== null ? formatMoney(slice.list_usd, locale) : slice.tokens > 0 ? noPrice : "",
  };
}

/** What the services wrote counts at the top, so it stands in the columns; a bill alone, or nothing measured, takes both. */
function Services({ slice, services, paid }: { slice: UsageSlice | null; services: OverviewService[]; paid: number | null }) {
  const t = useTranslations("insights.sources");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const nameOf = useServiceName();
  const [open, setOpen] = useState(false);
  const paidText = (usd: number) => t("paid", { usd: formatMoney(usd, locale) });

  return (
    <li style={rowLine}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        aria-controls="insights-services"
        data-testid="source-services"
        className="w-full text-left cursor-pointer"
      >
        <UsageRow
          name={
            <span className="flex items-center gap-1">
              {t("services")}
              <ChevronDown
                size={16}
                aria-hidden
                className="shrink-0 transition-transform"
                style={{ color: C.textMuted, transform: open ? "rotate(180deg)" : undefined }}
              />
            </span>
          }
          {...(slice ? numbers(slice, locale, tp("noPrice")) : { wide: paid === null ? tp("notMeasured") : paidText(paid) })}
        />
      </button>
      <Unfold open={open}>
        <ul id="insights-services" className="pb-2 pl-4">
          {services.map((s) => (
            <li key={s.id}>
              <UsageRow
                testId={`service-${s.id}`}
                name={nameOf(s)}
                {...(!s.measured
                  ? { wide: tp("notMeasured") }
                  : s.paid_usd !== null
                    ? { wide: paidText(s.paid_usd) }
                    : numbers({ tokens: s.tokens ?? 0, list_usd: s.list_usd }, locale, tp("noPrice")))}
              />
            </li>
          ))}
        </ul>
      </Unfold>
    </li>
  );
}
