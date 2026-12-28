"use client";

/**
 * Insights → "Models": the five that wrote most this week, the rest one tap
 * away. A model without a price says so in its line; the sheet behind the "i"
 * names it too, because it is missing from the list price at the top.
 */

import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronDown } from "lucide-react";
import { C } from "@/lib/colors";
import { formatMoney, formatTokens, modelRows, type HeatMetric, type OverviewModel } from "@/lib/insights";
import { useModelName } from "./words";
import { UsageHead, UsageRow, rowLine } from "./UsageRow";

const TOP = 5;

export function UsageModels({ models, metric }: { models: OverviewModel[]; metric: HeatMetric }) {
  const t = useTranslations("insights.models");
  const tp = useTranslations("insights");
  const locale = useLocale();
  const modelName = useModelName();
  const [all, setAll] = useState(false);
  const shown = modelRows(models, metric);
  if (shown.length === 0) return null;

  return (
    <section data-region="models" aria-labelledby="models-heading" className="min-w-0">
      <UsageHead id="models-heading" title={t("title")} />
      <ul className="mt-1">
        {(all ? shown : shown.slice(0, TOP)).map((m) => (
          <li key={m.model} style={rowLine}>
            <UsageRow
              testId={`model-${m.model}`}
              name={modelName(m)}
              tokens={formatTokens(m.tokens, locale)}
              price={m.list_usd === null ? tp("noPrice") : formatMoney(m.list_usd, locale)}
            />
          </li>
        ))}
      </ul>
      {shown.length > TOP && (
        <button
          type="button"
          onClick={() => setAll((a) => !a)}
          aria-expanded={all}
          className="flex min-h-11 items-center gap-1 text-sm cursor-pointer"
          style={{ color: C.textSecondary }}
          data-testid="models-more"
        >
          {all ? t("less") : t("more", { count: shown.length - TOP })}
          <ChevronDown size={16} aria-hidden className="transition-transform" style={{ color: C.textMuted, transform: all ? "rotate(180deg)" : undefined }} />
        </button>
      )}
    </section>
  );
}
