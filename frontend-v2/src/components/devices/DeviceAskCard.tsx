"use client";

/**
 * The chat asks for a device. The card comes from the chat's state document
 * (ADR-129), not from an entry: its ask outlives the turn. The choices are
 * only how long the door stays open; the answer names the visit the person
 * saw. The card goes once the document says so.
 */
import { useContext, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { IconChevronDown } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { MayWrite } from "@/components/conversation/PermissionCard";
import { useSteadyTap } from "@/hooks/useSteadyTap";
import { exact } from "@/lib/chatCore/steps";
import type { ChatDevice } from "@/lib/chatCore/types";
import { api, refusalOf } from "@/lib/api";
import { cn } from "@/lib/utils";
import { browserTimeZone } from "./DevicesProvider";
import { DeviceInfo, STROKE, useTonight } from "./DeviceParts";
import { useDevices, useDevicesReload, type Span } from "./devices";

const CHOICES = ["hour", "today"] as const;
/** Lines of the command shown before it is opened. */
const PREVIEW_LINES = 4;

export function DeviceAskCard({ chatId, item }: { chatId: string; item: ChatDevice }) {
  const t = useTranslations("devices.ask");
  const root = useTranslations("devices");
  const may = useContext(MayWrite);
  const all = useDevices();
  const reload = useDevicesReload();
  const ask = item.ask;
  const tap = useSteadyTap(ask?.visit ?? null, may && !!ask);
  const [busy, setBusy] = useState(false);
  const [fail, setFail] = useState<"failed" | "over" | "locked" | "not_ready" | "noAnswer" | "noFailed" | null>(null);
  const [open, setOpen] = useState(false);
  const sending = useRef(false);
  const tonight = useTonight();
  if (!ask) return null;
  const owner = all?.devices.find((d) => d.id === item.id);
  const name = owner?.name ?? item.name;
  const command = ask.command ? exact(ask.command) : "";
  const lines = command ? command.split("\n") : [];
  const long = lines.length > PREVIEW_LINES;
  const shown = long && !open ? lines.slice(0, PREVIEW_LINES).join("\n") : command;
  const more = lines.length - PREVIEW_LINES;
  const answer = async (span?: Span) => {
    if (sending.current || fail === "over") return;
    if (span === "today" && !tonight.holds()) return;
    sending.current = true;
    setBusy(true);
    setFail(null);
    try {
      if (span) await api.devices.allow(chatId, item.id, { visit: ask.visit, span, tz: browserTimeZone() });
      else await api.devices.decline(chatId, item.id, ask.visit);
      // The card stays quiet until the state document takes it away.
    } catch (e) {
      const r = refusalOf(e);
      sending.current = false;
      if (!span && r?.reason !== "visit_over") setFail("noFailed");
      else if (!r) setFail("noAnswer");
      else if (r.reason === "visit_over") setFail("over");
      else if (span && r.reason === "locked") setFail("locked");
      else if (span && r.reason === "not_ready") setFail("not_ready");
      else setFail("failed");
      setBusy(false);
    } finally {
      reload?.(true);
    }
  };
  const shut = (yes: boolean) => ({
    "aria-disabled": (yes ? tap.shut || !tap.read : tap.shutLight) || undefined,
    disabled: busy || fail === "over",
    className: "w-full px-3 transition-opacity duration-150 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 aria-disabled:active:scale-100 md:w-auto",
  });
  const heading = t(`${ask.wants}.heading`, { name });
  const failText = fail === "over" ? t("over")
    : fail === "failed" ? t("failed")
    : fail === "noFailed" ? t("noFailed")
    : fail === "noAnswer" ? root("allowNoAnswer")
    : fail === "locked" ? root("locked")
    : fail === "not_ready" ? root(`state.${owner && owner.setup !== "ready" ? owner.setup : "waiting"}`)
    : null;
  return (
    <section ref={tap.card} data-permission-open={may || undefined} data-waits={may || undefined} data-device-ask={ask.wants} aria-label={heading} className="flex flex-col gap-3 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 text-sm">
      <div className="-my-1.5 flex items-center gap-2">
        <h3 className="min-w-0 flex-1 text-base font-medium text-balance wrap-anywhere">{heading}</h3>
        <DeviceInfo className="-mr-2.5" />
      </div>
      <div ref={tap.wanted} className="flex min-w-0 flex-col gap-2">
        {ask.why ? <p className="wrap-anywhere">{exact(ask.why)}</p> : null}
        {command ? (
          <>
            <pre className="rounded-md bg-ui-muted px-3 py-2 font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">{shown}</pre>
            {long ? (
              <Button type="button" variant="ghost" size="sm" className="-ml-2.5 self-start text-ui-foreground touch:-ml-3" aria-expanded={open} onClick={() => setOpen(!open)}>
                {open ? t("less") : t("moreLines", { count: more })}
                <IconChevronDown aria-hidden className={cn("size-4 transition-transform", open && "rotate-180")} stroke={STROKE} />
              </Button>
            ) : null}
          </>
        ) : null}
        <p>{t("followUp")}</p>
      </div>
      {may ? (
        <div ref={tap.buttons} {...tap.watch} className="grid grid-cols-[1fr_1fr_auto] gap-2 md:flex">
          {CHOICES.map((choice) => (
            <Button key={choice} variant="outline" {...shut(true)} onClick={tap.press(true, () => void answer(choice))}>{t(`yes.${choice}`, { time: tonight.label })}</Button>
          ))}
          <Button variant="outline" {...shut(false)} onClick={tap.press(false, () => void answer(), true)}>{t("choice.no")}</Button>
        </div>
      ) : null}
      {busy ? <Spinner /> : null}
      {failText ? <p role="alert" className="text-sm text-ui-warn">{failText}</p> : null}
    </section>
  );
}
