import { useLocale, useTranslations } from "next-intl";
import { serverNow } from "@/lib/chatCore/transport";

const dayOf = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

/** The day of a branch's newest change as a person says it: today, yesterday, "3 July"; `null` = not known. */
export function useDay(): (at: string | null) => string | null {
  const t = useTranslations("conversation.project");
  const locale = useLocale();
  return (at) => {
    const d = new Date(at ?? NaN);
    if (Number.isNaN(d.getTime())) return null;
    const now = new Date(serverNow());
    const ago = Math.round((dayOf(now) - dayOf(d)) / 86_400_000);
    if (ago === 0 || ago === 1) return t(ago ? "yesterday" : "today");
    return d.toLocaleDateString(locale === "de" ? "de-CH" : "en-GB", { day: "numeric", month: "long", ...(d.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }) });
  };
}
