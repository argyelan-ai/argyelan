"use client";

/**
 * Insights → "Models": the five that wrote most this week, the rest one tap
 * away. A model without a price says so in its line; the sheet behind the "i"
 * names it too, because it is missing from the list price at the top. A tap on
 * a line shows what its price is made of, each kind with its own price.
 */

import { useId, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronDown } from "lucide-react";
import { Unfold } from "@/components/ui/Unfold";
import { C } from "@/lib/colors";
import { formatMoney, formatTokens, formatUnitPrice, modelRows, splitKind, type HeatMetric, type OverviewModel, type PartKind, type UsagePart } from "@/lib/insights";
import { useModelName } from "./words";
import { UsageHead, UsageRow, rowLine } from "./UsageRow";

const TOP = 5;

export function UsageModels({ models, metric }: { models: OverviewModel[]; metric: HeatMetric }) {
  const t = useTranslations("insights.models");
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
            <Model model={m} name={modelName(m)} />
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

const PART_ORDER: PartKind[] = ["answer", "fresh", "cache_read", "cache_write_1h", "cache_write_5m"];

/** One model. Without a known split it is a plain line, not a button that opens nothing. */
function Model({ model, name }: { model: OverviewModel; name: string }) {
  const tp = useTranslations("insights");
  const locale = useLocale();
  const id = useId();
  const [open, setOpen] = useState(false);
  const numbers = {
    testId: `model-${model.model}`,
    tokens: formatTokens(model.tokens, locale),
    noPrice: model.list_usd === null,
    price: model.list_usd === null ? tp("noPrice") : formatMoney(model.list_usd, locale),
  };
  const parts = PART_ORDER.flatMap((kind) => model.parts?.filter((p) => p.kind === kind && p.tokens > 0) ?? []);
  if (parts.length === 0) return <UsageRow name={name} {...numbers} />;

  return (
    <>
      <button type="button" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-controls={id} className="w-full text-left cursor-pointer">
        <UsageRow
          name={
            <span className="flex items-center gap-1">
              {name}
              <ChevronDown size={16} aria-hidden className="shrink-0 transition-transform" style={{ color: C.textMuted, transform: open ? "rotate(180deg)" : undefined }} />
            </span>
          }
          {...numbers}
        />
      </button>
      <Unfold open={open}>
        <Parts id={id} parts={parts} />
      </Unfold>
    </>
  );
}

/**
 * The tokens stand beside their price, not in the column above: that column
 * counts written tokens only, and what was read is a hundred times as much.
 * How long a cache entry is kept is said only where both prices occur, else it
 * would be a word without a use.
 */
function Parts({ id, parts }: { id: string; parts: UsagePart[] }) {
  const t = useTranslations("insights.split");
  const locale = useLocale();
  const both = parts.filter((p) => p.kind.startsWith("cache_write")).length > 1;
  const kept = (kind: PartKind) => (both && kind === "cache_write_1h" ? t("hour") : both && kind === "cache_write_5m" ? t("minutes") : null);

  return (
    <ul id={id} className="pb-2 pl-2 md:pl-4">
      {parts.map((p) => (
        <li key={p.kind}>
          <div className="flex min-h-11 items-center gap-4 text-sm tabular-nums" data-testid={`part-${p.kind}`}>
            <div className="min-w-0 flex-1 py-2" style={{ color: C.textSecondary }}>
              {t(splitKind(p.kind))}
              <span className="block text-xs" style={{ color: C.textMuted }}>
                {[
                  kept(p.kind),
                  t("tokens", { tokens: formatTokens(p.tokens, locale) }),
                  p.usd_per_million !== null && t("perMillion", { usd: formatUnitPrice(p.usd_per_million, locale) }),
                ].filter(Boolean).join(" · ")}
              </span>
            </div>
            <span style={{ color: C.textSecondary }}>{p.list_usd === null ? "" : formatMoney(p.list_usd, locale)}</span>
          </div>
        </li>
      ))}
    </ul>
  );
}
