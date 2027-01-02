"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Dialog } from "@/components/foundation/Overlay";
import { Leftover } from "./Leftover";
import { useDevices, type Device } from "./devices";

/** Asks once. Chats are out with the tap; the PC is cleaned up when it is on, without anybody waiting for it. */
export function RemoveDialog({ device, open, onOpenChange }: { device: Device; open: boolean; onOpenChange: (open: boolean) => void }) {
  const t = useTranslations("devices.remove");
  const d = useTranslations("devices");
  const common = useTranslations("common");
  const all = useDevices()!;
  const late = device.setup === "removing";
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState(false);
  const go = async () => {
    if (busy) return;
    setProblem(false);
    setBusy(true);
    try {
      await (late ? all.forget : all.remove)(device.id);
      onOpenChange(false);
    } catch {
      setProblem(true);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog title={t(late ? "late.title" : "title")} open={open} onOpenChange={onOpenChange}>
      <Leftover><p className="text-sm leading-relaxed text-pretty text-ui-muted-foreground">{t(late ? "late.text" : "text", { name: device.name })}</p></Leftover>
      {problem ? <p role="alert" className="mt-4 text-sm text-ui-warn">{d("ask.failed")}</p> : null}
      <div className="mt-6 flex flex-col gap-2 md:flex-row-reverse">
        <Button variant={late ? "primary" : "destructive"} disabled={busy} onClick={() => void go()}>{t(late ? "late.do" : "do")}</Button>
        <Button variant="secondary" onClick={() => onOpenChange(false)}>{common("cancel")}</Button>
      </div>
    </Dialog>
  );
}
