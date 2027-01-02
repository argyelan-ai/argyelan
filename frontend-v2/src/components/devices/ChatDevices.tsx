"use client";

/** "Devices" in the options of a chat's computer: which it may use, allow one, take it back. */
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Caption } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { refusalOf } from "@/lib/api";
import { cn } from "@/lib/utils";
import { ListProblem, useLeft, useTonight } from "./DeviceParts";
import { grantOf, openGrants, useDevices, useDevicesScreen, type Device } from "./devices";

export const DEVICES_HREF = "/settings?section=devices";

export function ChatDevices({ chatId }: { chatId: string }) {
  const t = useTranslations("devices");
  const all = useDevices();
  useDevicesScreen();
  const [gone, setGone] = useState<string | null>(null);
  const goneSawNotReady = useRef(false);
  const ready = all?.devices.filter((d) => d.setup === "ready" || openGrants(d).length > 0) ?? [];
  const goneDevice = gone ? all?.devices.find((d) => d.id === gone) : undefined;
  const showGone = !!goneDevice && goneDevice.setup !== "ready" && !ready.some((d) => d.id === gone);
  useEffect(() => {
    if (!gone) {
      goneSawNotReady.current = false;
      return;
    }
    if (goneDevice && goneDevice.setup !== "ready") goneSawNotReady.current = true;
    if (goneSawNotReady.current && (!goneDevice || goneDevice.setup === "ready")) setGone(null);
  }, [gone, goneDevice]);
  if (!all) return null;
  const failed = all.listError?.kind === "failed";
  return (
    <>
      {all.listError ? <div className="px-3 py-2"><ListProblem error={all.listError} onRetry={all.reloadList} /></div> : null}
      <div className="hairline-b" aria-hidden />
      {failed ? null : (
        <section aria-label={t("title")} className="flex flex-col px-3">
          <Caption>{t("title")}</Caption>
          {ready.length ? <ul>{ready.map((d) => <Row key={d.id} chatId={chatId} device={d} onGone={() => setGone(d.id)} />)}</ul> : (
            <div className="flex items-center gap-3">
              <p className="min-w-0 flex-1 text-xs text-ui-muted-foreground">{t("none")}</p>
              <Button variant="ghost" className="-mr-3 text-ui-foreground" nativeButton={false} render={<Link href={DEVICES_HREF} />}>{t("add.open")}</Button>
            </div>
          )}
          {showGone && goneDevice ? <p role="alert" className="text-sm text-ui-warn">{t(`state.${goneDevice.setup}`)}</p> : null}
        </section>
      )}
    </>
  );
}

function Row({ chatId, device, onGone }: { chatId: string; device: Device; onGone?: () => void }) {
  const t = useTranslations("devices");
  const all = useDevices()!;
  const now = useNow(10_000);
  const left = useLeft(now, all.listError?.kind === "stale");
  const tonight = useTonight();
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ what: "allow" | "allowNoAnswer" | "not_ready" | "end" | "lost"; at: number } | null>(null);
  const setProblem = (what: NonNullable<typeof said>["what"] | null) => setSaid(what && { what, at: Date.now() });
  const grant = grantOf(device, chatId, now);
  const away = device.reach !== "ok";
  const changed = device.reach === "changed";
  const allow = async (span: "hour" | "today") => {
    if (busy || (span === "today" && !tonight.holds())) return;
    setAsking(false);
    setProblem(null);
    setBusy(true);
    try {
      await all.allow(device.id, chatId, span);
    } catch (e) {
      const r = refusalOf(e);
      if (!r) setProblem("allowNoAnswer");
      else if (r.reason === "locked") setProblem(null); // the row says it
      else if (r.reason === "not_ready") {
        setProblem("not_ready");
        onGone?.();
      } else setProblem("allow");
    } finally {
      setBusy(false);
    }
  };
  const end = async () => {
    if (busy) return;
    setProblem(null);
    setBusy(true);
    try {
      await all.end(device.id, chatId);
    } catch (e) {
      setProblem(refusalOf(e) ? "end" : "lost");
    } finally {
      setBusy(false);
    }
  };
  const retry = async () => {
    if (busy) return;
    setProblem(null);
    setBusy(true);
    try {
      await all.retry(device.id);
    } catch {
      setProblem("allow");
    } finally {
      setBusy(false);
    }
  };
  // A sentence nobody was sure of goes with the next list, which knows; a refusal as soon as the row says otherwise.
  const known = !!said && (all.listAt ?? 0) > said.at;
  const problem = !said ? null
    : said.what === "allow" ? (grant ? null : said.what)
    : said.what === "end" ? (grant ? said.what : null)
    : known ? null : said.what;
  const status = device.locked && !grant ? t("locked") : changed ? t("reach.changed") : grant ? left(grant) : away ? t(`reach.${device.reach}`) : t("shut");
  const problemText = problem === "end" ? t("endFailed")
    : problem === "lost" ? t("endNoAnswer")
    : problem === "allowNoAnswer" ? t("allowNoAnswer")
    : problem === "not_ready" ? t(`state.${device.setup === "ready" ? "waiting" : device.setup}`)
    : t("ask.failed");
  return (
    <li className="flex flex-col gap-2">
      <div className="flex min-h-12 items-center gap-3">
        <div className="min-w-0 flex-1">
          <p className="truncate text-sm">{device.name}</p>
          <p className={cn("text-xs first-letter:uppercase", device.locked || changed ? "text-ui-warn" : "text-ui-muted-foreground")}>
            {status}
          </p>
          {grant && device.reach === "unreachable" ? <p className="text-xs text-ui-muted-foreground">{t("state.unreachableLine")}</p> : null}
        </div>
        {grant && !grant.ending ? <Button variant="ghost" disabled={busy} className="-mr-3 text-ui-foreground" aria-label={t("endFor", { chat: device.name })} onClick={() => void end()}>{t("end")}</Button> : null}
        {grant && !grant.ending && device.reach === "unreachable" ? <Button variant="ghost" disabled={busy} className="text-ui-foreground" onClick={() => void retry()}>{t("check")}</Button> : null}
        {!grant && !device.locked && !changed && !asking ? <Button variant="ghost" disabled={busy} className="-mr-3 text-ui-foreground" aria-label={t("allowDevice", { name: device.name })} onClick={() => setAsking(true)}>{t("allow")}</Button> : null}
      </div>
      {asking ? (
        <div role="group" aria-label={t("allowDevice", { name: device.name })} className="grid grid-cols-3 gap-2 pb-1">
          <Button variant="outline" disabled={busy} onClick={() => void allow("hour")}>{t("ask.choice.hour")}</Button>
          <Button variant="outline" disabled={busy} onClick={() => void allow("today")}>{t("ask.choice.today", { time: tonight.label })}</Button>
          <Button variant="ghost" disabled={busy} onClick={() => setAsking(false)}>{t("ask.choice.no")}</Button>
        </div>
      ) : null}
      {problem ? <p role="alert" className="text-sm text-ui-warn">{problemText}</p> : null}
    </li>
  );
}
