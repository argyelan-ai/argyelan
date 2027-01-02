"use client";

/**
 * Above the message field while a device is open for this chat: which one, how
 * long, and the way to shut it. One strip per device, in the look of the to-do
 * strip. The window, its end and the way to shut it come from the chat's state
 * document alone; the device list only adds the nice name and the reach.
 */
import { useContext, useState } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconChevronRight, IconDeviceDesktop } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { cn } from "@/lib/utils";
import type { ChatDevice } from "@/lib/chatCore/types";
import { api, refusalOf } from "@/lib/api";
import { useLeft, STROKE } from "./DeviceParts";
import { DeviceSheet } from "./DeviceSheet";
import { DevicesOffContext, grantOf, useDevices, useDevicesReload, type Device, type Grant } from "./devices";
import { parseTime } from "./map";

interface Open {
  item: ChatDevice;
  device: Device | null;
  grant: Grant;
}

export function DeviceLines({ chatId, devices: fromDoc }: { chatId: string; devices?: ChatDevice[] }) {
  if (fromDoc !== undefined && fromDoc.length === 0) return null;
  return <Lines chatId={chatId} fromDoc={fromDoc} />;
}

function Lines({ chatId, fromDoc }: { chatId: string; fromDoc?: ChatDevice[] }) {
  const all = useDevices();
  const now = useNow(10_000);
  const known = (id: string) => all?.devices.find((d) => d.id === id) ?? null;
  const open: Open[] = fromDoc !== undefined
    ? fromDoc.flatMap((item) => {
        const from = parseTime(item.from) ?? 0;
        const until = parseTime(item.until) ?? 0;
        const ending = item.ending ?? undefined;
        // An ask alone has no window yet.
        if (!ending && item.from === null && item.until === null) return [];
        const device = known(item.id);
        const chat = device?.name ?? item.name;
        return [{ item, device, grant: { chatId, chat, from, until, ...(ending ? { ending } : {}) } }];
      })
    : (all?.devices ?? []).flatMap((device) => {
        const grant = grantOf(device, chatId, now);
        return grant ? [{ item: { id: device.id, name: device.name, visit: "", from: null, until: null, ending: grant.ending ?? null, ask: null }, device, grant }] : [];
      });
  if (!open.length) return null;
  return (
    <div data-region="devices" className="mx-auto flex w-full max-w-[728px] shrink-0 flex-col gap-1.5 px-4 pb-1.5 md:px-6">
      {open.map(({ item, device, grant }) => <Line key={item.id} chatId={chatId} item={item} device={device} grant={grant} now={now} />)}
    </div>
  );
}

function Line({ chatId, item, device, grant, now }: { chatId: string; item: ChatDevice; device: Device | null; grant: Grant; now: number }) {
  const t = useTranslations("devices");
  const all = useDevices();
  const reload = useDevicesReload();
  const off = useContext(DevicesOffContext);
  const left = useLeft(now);
  const [sheet, setSheet] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<"end" | "lost" | null>(null);
  const sendEnd = async () => {
    if (busy) return;
    setProblem(null);
    setBusy(true);
    try {
      if (all) await all.end(item.id, chatId);
      else await api.devices.end(chatId, item.id);
    } catch (e) {
      setProblem(refusalOf(e) ? "end" : "lost");
    } finally {
      setBusy(false);
    }
  };
  const openSheet = () => {
    if (off || (!device && all && !all.listError)) return; // the list is there and does not know it: nothing to show
    setSheet(true);
    if (!device) reload?.(); // leaves a read alone that is on its way
  };
  const away = !grant.ending && device && device.reach !== "ok" ? device.reach : null;
  const warn = grant.ending === "unsure" || away === "changed";
  // A PC that does not answer changes nothing about the access: it is open, and it can be ended.
  const words = away === "changed" ? t("reach.changed") : away ? `${t(`reach.${away}`)} · ${left(grant)}` : left(grant);
  const Sign = warn ? IconAlertCircle : IconDeviceDesktop;
  const button =
    grant.ending === "running" ? null
    : grant.ending ? (device ? { word: t("look"), act: openSheet, disabled: false } : null)
    : away === "changed" ? { word: t("look"), act: openSheet, disabled: false }
    : { word: t("end"), act: () => void sendEnd(), disabled: busy };
  return (
    <>
      <div role="group" aria-label={grant.chat} data-device-line={away ?? grant.ending ?? "open"} className="flex min-h-9 items-center rounded-lg hairline bg-ui-card">
        <button type="button" aria-haspopup="dialog" onClick={openSheet} className="flex min-h-9 min-w-0 flex-1 items-center gap-2 rounded-lg pl-3 touch:min-h-11 text-left text-sm">
          {away === "trying" || grant.ending === "running" ? <Spinner /> : <Sign aria-hidden className={cn("size-4 shrink-0", warn ? "text-ui-warn" : "text-ui-muted-foreground")} stroke={STROKE} />}
          {/* A long name or a long word: the word goes below it, nothing is cut. */}
          <span className="flex min-w-0 flex-wrap gap-x-2 py-1 leading-tight">
            <span className="max-w-full truncate font-medium">{grant.chat}</span>
            <span role="status" className={cn("tabular-nums", warn ? "text-ui-warn" : "text-ui-muted-foreground")}>{words}</span>
          </span>
          {grant.ending === "unsure" ? null : <IconChevronRight aria-hidden className="size-3.5 shrink-0 text-ui-muted-foreground" stroke={STROKE} />}
        </button>
        {button ? <Button variant="ghost" size="sm" disabled={button.disabled} className="mr-1 text-ui-foreground touch:mr-0" onClick={button.act}>{button.word}</Button> : null}
      </div>
      {problem ? <p role="alert" className="px-3 text-sm text-ui-warn">{t(problem === "end" ? "endFailed" : "endNoAnswer")}</p> : null}
      {device || sheet ? <DeviceSheet device={device} chatId={chatId} item={item} open={sheet && !off} onOpenChange={setSheet} /> : null}
    </>
  );
}
