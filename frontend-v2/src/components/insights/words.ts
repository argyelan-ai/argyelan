import { useTranslations } from "next-intl";
import { UNKNOWN_MODEL, type OverviewModel, type OverviewService } from "@/lib/insights";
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
