"use client";

/**
 * Settings › Insights, first block (admin): Argyelan always, everything else on this
 * computer only with the switch, which is off in a fresh installation. The
 * sentence at the switch says what comes in and what is kept. When it is on, a
 * log Argyelan cannot read is named — a switch that is on
 * while a folder is not reachable would otherwise count nothing in silence.
 */
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { Switch } from "@/components/foundation/Choice";
import { api } from "@/lib/api";

const KEY = ["usage-scope"];

/** Never waits for the server: the card stands at once, only the switch is locked until its state is known. */
export function UsageScopeCard() {
  const t = useTranslations("usageScope");
  const client = useQueryClient();
  const scope = useQuery({ queryKey: KEY, queryFn: () => api.intelligence.usageScope() });
  const save = useMutation({
    mutationFn: (machine: boolean) => api.intelligence.setUsageScope(machine),
    onSuccess: (next) => client.setQueryData(KEY, next),
    // Asked again after every save: when the answer got lost the server may
    // have saved it all the same, and "on" must never be shown as "off".
    onSettled: () => {
      client.invalidateQueries({ queryKey: ["intelligence", "overview"] });
      return client.invalidateQueries({ queryKey: KEY });
    },
  });
  const on = save.isPending ? save.variables : (scope.data?.machine ?? false);
  const notSaved = save.isError && !scope.isFetching && scope.data?.machine !== save.variables;
  const unreadable = on && !save.isPending ? (scope.data?.readers ?? []).filter((r) => !r.readable) : [];

  return (
    <div className="ui-scope" data-region="settings-usage-scope" data-testid="settings-usage-scope">
      <h2 className="mb-4 text-base font-semibold">{t("title")}</h2>
      <div className="rounded-xl bg-ui-card hairline px-4 text-sm md:px-6">
        <p className="flex min-h-12 items-center justify-between gap-4 hairline-b">
          <span className="font-medium">{t("always")}</span>
          <span className="text-ui-muted-foreground">{t("alwaysOn")}</span>
        </p>
        <div className="flex items-center gap-4 py-3">
          <div className="min-w-0 flex-1">
            <p className="font-medium">{t("machine")}</p>
            <p id="usage-scope-hint" className="text-ui-muted-foreground">{t("machineHint")}</p>
          </div>
          <Switch
            checked={on}
            onCheckedChange={(next) => save.mutate(next)}
            label={t("machine")}
            describedBy="usage-scope-hint"
            disabled={!scope.data || scope.isError || save.isPending}
          />
        </div>
        {unreadable.length > 0 && (
          <ul className="hairline-t py-2" data-testid="usage-scope-readers">
            {unreadable.map((r) => (
              <li key={r.id} className="flex justify-between gap-4 py-1.5">
                <span>{t.has(`reader.${r.id}`) ? t(`reader.${r.id}`) : r.id}</span>
                <span className="text-ui-warn">{t("unreadable")}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      {(notSaved || scope.isError) && (
        <p role="alert" className="mt-3 text-sm text-ui-destructive">
          {t(scope.isError ? "loadFailed" : "saveFailed")}
          {scope.isError && (
            <button type="button" onClick={() => scope.refetch()} disabled={scope.isFetching} className="ml-2 min-h-11 cursor-pointer underline underline-offset-2 disabled:cursor-default">
              {t("retry")}
            </button>
          )}
        </p>
      )}
      <Link href="/insights" className="mt-4 inline-flex min-h-11 items-center text-sm text-ui-muted-foreground underline underline-offset-2">
        {t("open")}
      </Link>
    </div>
  );
}
