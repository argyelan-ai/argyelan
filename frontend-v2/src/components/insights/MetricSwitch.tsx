"use client";

/**
 * Insights → the one switch in the title row: All · Cloud · Local — in the
 * page's row on the desktop, in the app bar beside the title on the phone
 * (`compact`: drawn 36 px high, the finger target stays 44 px). It moves
 * the cost at the top (hero) and the colour of the heatmap together, so the
 * number and the picture always answer the same question. One stop for Tab,
 * the arrow keys move the choice.
 */

import { Radio } from "@base-ui/react/radio";
import { RadioGroup } from "@base-ui/react/radio-group";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";
import { METRICS, type HeatMetric } from "@/lib/insights";

export function MetricSwitch({ value, onChange, compact = false }: { value: HeatMetric; onChange: (m: HeatMetric) => void; compact?: boolean }) {
  const t = useTranslations("insights.metric");
  if (compact) {
    return (
      <RadioGroup value={value} onValueChange={(m) => onChange(m as HeatMetric)} aria-label={t("aria")} className="relative mr-2 inline-flex h-11 shrink-0 items-center px-1">
        <span aria-hidden className="pointer-events-none absolute inset-x-0 inset-y-1 rounded-full" style={{ border: `1px solid ${C.border}` }} />
        {METRICS.map((m) => (
          <Radio.Root
            key={m}
            value={m}
            nativeButton
            render={<button type="button" />}
            className="relative flex h-11 min-w-11 items-center justify-center cursor-pointer"
          >
            <span
              className="flex h-7 w-full items-center justify-center rounded-full px-2 text-sm transition-colors"
              style={{ background: value === m ? C.bgElevated : "transparent", color: value === m ? C.textPrimary : C.textSecondary }}
            >
              {t(m)}
            </span>
          </Radio.Root>
        ))}
      </RadioGroup>
    );
  }
  return (
    <RadioGroup
      value={value}
      onValueChange={(m) => onChange(m as HeatMetric)}
      aria-label={t("aria")}
      className="inline-flex shrink-0 rounded-full p-1"
      style={{ border: `1px solid ${C.border}` }}
    >
      {METRICS.map((m) => (
        <Radio.Root
          key={m}
          value={m}
          nativeButton
          render={<button type="button" />}
          className="min-h-11 px-3 sm:px-4 rounded-full text-sm cursor-pointer transition-colors"
          style={{
            background: value === m ? C.bgElevated : "transparent",
            color: value === m ? C.textPrimary : C.textSecondary,
          }}
        >
          {t(m)}
        </Radio.Root>
      ))}
    </RadioGroup>
  );
}
