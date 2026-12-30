import { useMemo } from "react";
import { useLocale, useTranslations } from "next-intl";
import { UNKNOWN_MODEL, isoWeek, periodEnd, type OverviewModel, type OverviewService, type Period } from "@/lib/insights";
import { modelDisplayName } from "@/lib/modelDisplayName";

/** The page's own word for a service it knows, else the name the server sends. */
export function useServiceName() {
  const t = useTranslations("insights.sources.service");
  return (s: Pick<OverviewService, "id" | "name">) => (t.has(s.id as "voice") ? t(s.id as "voice") : s.name);
}

/** A model as people call it; usage whose model nobody knows gets a word of its own. */
export function useModelName() {
  const t = useTranslations("insights.models");
  return (m: OverviewModel) => (m.model === UNKNOWN_MODEL ? t("unknown") : (modelDisplayName(m.model, m.name) ?? m.model));
}

/** "25 Dec, 00:10" — when a source last answered. */
export function measuredDate(iso: string, locale: string, withTime = true): string {
  return new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {}) } as const).format(new Date(iso));
}

/** What the page calls a day or a week: "Thu, Dec 24", "Week 51 · Dec 14 – 20". `short` is the word on an arrow: "Dec 24", "Week 51". */
export function usePeriodName(today: string) {
  const t = useTranslations("insights.hero");
  const locale = useLocale();
  // The map names a year of days on every render: one formatter each, not one per day.
  const forms = useMemo(() => {
    const make = (form: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", timeZone: "UTC", ...form });
    return { short: make({}), dated: make({ year: "numeric" }), day: make({ weekday: "short" }), datedDay: make({ weekday: "short", year: "numeric" }) };
  }, [locale]);
  const at = (iso: string) => new Date(`${iso}T00:00:00Z`);
  return (p: Period, short = false): string => {
    const thisYear = p.date.slice(0, 4) === today.slice(0, 4);
    if (p.kind === "week") {
      const week = isoWeek(p.date);
      return short ? t("weekNo", { week }) : t("weekDates", { week, dates: (thisYear ? forms.short : forms.dated).formatRange(at(p.date), at(periodEnd(p))) });
    }
    if (short) return forms.short.format(at(p.date));
    if (p.date === today) return t("today");
    return (thisYear ? forms.day : forms.datedDay).format(at(p.date));
  };
}
