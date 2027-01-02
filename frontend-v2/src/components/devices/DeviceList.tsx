"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { IconDeviceDesktop, IconPlus } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { LiveDot } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { cn } from "@/lib/utils";
import { AddDevice } from "./AddDevice";
import { Row, Statement, STROKE, useDeviceState } from "./DeviceParts";
import { useDevices, type Device } from "./devices";

/** Every PC in one line: its name and the one sentence that is true right now. */
export function DeviceList({ onOpen }: { onOpen: (device: Device) => void }) {
  const t = useTranslations("devices");
  const { devices, listError } = useDevices()!;
  const now = useNow(10_000);
  const state = useDeviceState(now);
  const [adding, setAdding] = useState(false);
  const add = <AddDevice open={adding} onOpenChange={setAdding} onAdded={(id) => onOpen({ id } as Device)} />;
  if (!devices.length)
    return (
      <>
        <Statement title={t("empty.title")} action={<Button variant="primary" onClick={() => setAdding(true)}>{t("add.open")}</Button>}>{t("empty.text")}</Statement>
        {add}
      </>
    );
  return (
    <>
      <p className="max-w-[60ch] text-sm leading-relaxed text-pretty text-ui-muted-foreground">{t("lead")}</p>
      <ul className="mt-5">
        {devices.map((device) => {
          const { words, warn, open, left, note } = state(device);
          return (
            <Row key={device.id} value={left ? <span className="flex items-center gap-2">{warn || listError ? null : <LiveDot className="size-1.5" />}{left}</span> : undefined} onClick={() => onOpen(device)} className="min-h-17 py-3">
              <span className="flex items-center gap-4 pl-0.5 md:pl-0">
                <IconDeviceDesktop aria-hidden className="size-5 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
                <span className="min-w-0 flex-1">
                  <span className="line-clamp-2 text-pretty">{device.name}</span>
                  <span className={cn("block text-sm text-pretty tabular-nums", warn ? "text-ui-warn" : open ? "text-ui-foreground" : "text-ui-muted-foreground")}>
                    {words}
                  </span>
                  {note ? <span className="block text-xs text-pretty text-ui-muted-foreground">{note}</span> : null}
                </span>
              </span>
            </Row>
          );
        })}
      </ul>
      {/* In the columns of the rows above and, on the phone, of the head: sign under sign, word under word. */}
      <button type="button" onClick={() => setAdding(true)} className="flex min-h-13 w-full items-center gap-4 pl-0.5 text-left text-base text-ui-muted-foreground md:pl-0 transition-colors hover:text-ui-foreground">
        <IconPlus aria-hidden className="size-5 shrink-0" stroke={STROKE} />{t("add.open")}
      </button>
      {add}
    </>
  );
}
