"use client";

import { useTranslations } from "next-intl";
import { Popover } from "@/components/foundation/Overlay";

/** The word, and behind it what is missing. The line keeps its height, only the finger's target is taller. */
export function Incomplete({ why }: { why: string[] }) {
  const t = useTranslations("insights.hero");
  return (
    <Popover
      title={t("incomplete")}
      hideTitle
      small
      side="bottom"
      trigger={
        <button type="button" className="relative cursor-pointer underline decoration-dotted underline-offset-4 before:absolute before:-inset-x-2 before:-inset-y-3 before:content-['']">
          {t("incomplete")}
        </button>
      }
    >
      {why.map((line) => <p key={line} className="text-sm">{line}</p>)}
    </Popover>
  );
}
