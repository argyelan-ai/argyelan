"use client";

/**
 * The "i" beside "This week" and the one sheet behind it: every explanation
 * of the page. What is counted (and, for an admin, the way to change it),
 * what list price and paid mean, what nobody measures, what has no price,
 * when each source last answered. The page itself carries numbers only.
 */

import type { ReactNode } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { IconInfoCircle } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Dialog } from "@/components/foundation/Overlay";
import { sectionHref } from "@/components/settings/sections";
import { api } from "@/lib/api";
import { UNKNOWN_MODEL, modelRows, type Period, type UsageOverview } from "@/lib/insights";
import { timeAgo } from "@/lib/utils";
import { measuredDate, useModelName, useServiceName } from "./words";

const LINK = "inline-block -my-3 py-3 text-ui-foreground underline underline-offset-2";

export function UsageInfo({ data, isAdmin, period = null }: { data: UsageOverview; isAdmin: boolean; period?: Period | null }) {
  const t = useTranslations("insights.info");
  const ts = useTranslations("insights.sources");
  const ti = useTranslations("insights");
  const locale = useLocale();
  const serviceName = useServiceName();
  const modelName = useModelName();
  const client = useQueryClient();
  const resume = useMutation({
    mutationFn: (source: "terminal") => api.intelligence.setSourceEnded(source, false),
    onSuccess: () => client.invalidateQueries({ queryKey: ["intelligence", "overview"] }),
  });
  const missing = data.services.filter((s) => !s.measured).map(serviceName).join(", ");
  const boxes = data.sources.find((s) => s.id === "boxes")?.estimate;
  // A box model that only read has no written tokens, but its price is missing all the same.
  const unpriced = modelRows(data.models, "all").filter((m) => m.list_usd === null && (m.tokens > 0 || (m.where === "local" && !!boxes?.unpriced_tokens)));
  // The sentence is about this week; with nothing estimated in it, about the
  // time before. Never a promise for the days after: "known since", not "measured".
  const since = data.box_models_known_since;
  const estimated = !!boxes && boxes.inferred_usd + boxes.cache_guessed_usd > 0;
  // A model with a price can still hold a part without one (a box hour from before its price).
  const boxesPart = !!boxes && boxes.unpriced_tokens > 0 && !unpriced.some((m) => m.where === "local");
  const names = [...(boxesPart ? [t("boxesPart")] : []), ...unpriced.map(modelName)].join(", ");
  const date = (iso: string) => new Intl.DateTimeFormat(locale, { day: "numeric", month: "long", timeZone: "UTC" }).format(new Date(`${iso}T00:00:00Z`));
  const sources = data.sources.filter((s) => s.id !== "services");
  const estimate = estimated
    ? since ? t("listKnownSince", { date: date(since) }) : t("listEstimated")
    : since && t("listEstimatedBefore", { date: date(since) });

  return (
    <span className="ui-scope">
      <Dialog
        title={t("title")}
        trigger={
          <Button variant="ghost" size="icon" aria-label={t("open")} data-testid="insights-info" className="size-11">
            <IconInfoCircle stroke={1.75} className="size-5" />
          </Button>
        }
      >
        <dl className="flex flex-col gap-3 text-sm" data-testid="insights-info-sheet">
          <Item term={t("counted")}>
            {t(data.scope)}{" "}
            {isAdmin && <Link href={sectionHref("intelligence")} aria-label={t("changeAria")} className={LINK}>{t("change")}</Link>}
          </Item>
          <Item term={t("tokens")}>{t("tokensText")}</Item>
          <Item term={t("list")}>{t("listText")}{estimate && ` ${estimate}`}</Item>
          {data.models.some((m) => m.parts) && <Item term={t("cache")}>{t("cacheText")}</Item>}
          {data.paid_week_usd !== null && <Item term={t("paid")}>{t("paidText")}</Item>}
          {/* A day is compared with the day before: nothing to explain. */}
          {period?.kind !== "day" && <Item term={t("before")}>{t("beforeText")}</Item>}
          <Item term={t("missing")}>{missing ? t("outsideWith", { names: missing }) : t("outside")}</Item>
          {names && (
            <Item term={t("unpriced")}>
              {t("unpricedText", { names })}{" "}
              {/* A price belongs to a model; usage without one cannot get any. */}
              {isAdmin && unpriced.some((m) => m.model !== UNKNOWN_MODEL) && <Link href={sectionHref("costs")} className={LINK}>{t("addPrice")}</Link>}
            </Item>
          )}
          {data.complete_since && <Item term={t("since", { date: date(data.complete_since) })}>{t("sinceText")}</Item>}
          {sources.length > 0 && (
            <Item term={t("last")}>
              {sources.map((s) => (
                <span key={s.id} className="flex flex-wrap items-baseline gap-x-2">
                  {s.ended_at ? (
                    <>
                      {`${ts(`short.${s.id as "chats"}`)}: ${ts("until", { date: measuredDate(s.ended_at, locale, false) })}`}
                      {s.id === "terminal" && (
                        <button
                          type="button"
                          onClick={() => resume.mutate("terminal")}
                          disabled={resume.isPending}
                          className="relative cursor-pointer underline underline-offset-2 before:absolute before:-inset-x-2 before:-inset-y-3.5 before:content-[''] disabled:cursor-default disabled:opacity-50"
                        >
                          {ts("countAgain")}
                        </button>
                      )}
                      {s.id === "terminal" && resume.isError && (
                        <span role="alert" className="text-ui-destructive">{ti("saveFailed")}</span>
                      )}
                    </>
                  ) : (
                    `${ts(`short.${s.id as "chats"}`)}: ${s.measured_at ? timeAgo(s.measured_at, locale) : t("never")}`
                  )}
                </span>
              ))}
            </Item>
          )}
        </dl>
      </Dialog>
    </span>
  );
}

function Item({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div>
      <dt className="font-medium">{term}</dt>
      <dd className="text-ui-muted-foreground">{children}</dd>
    </div>
  );
}
