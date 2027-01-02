"use client";

import { useEffect, useId, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Dialog } from "@/components/foundation/Overlay";
import { refusalOf } from "@/lib/api";
import { AddressField } from "./DeviceParts";
import { AddressRefusal, useDevices, type Device } from "./devices";

/** Where the PC is and as whom the chats work there. Nobody needs it until something moved. */
export function ConnectionDialog({ device, open, onOpenChange }: { device: Device; open: boolean; onOpenChange: (open: boolean) => void }) {
  const t = useTranslations("devices.connection");
  const d = useTranslations("devices");
  const { setAddress } = useDevices()!;
  const [value, setValue] = useState(device.address);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<"off" | "changed" | "failed" | "noAnswer" | null>(null);
  const id = useId();
  useEffect(() => {
    setValue(device.address);
    setProblem(null);
  }, [device.address, open]);
  const submit = async () => {
    if (busy || !value.trim() || value.trim() === device.address) return;
    setProblem(null);
    setBusy(true);
    try {
      await setAddress(device.id, value.trim());
      onOpenChange(false);
    } catch (e) {
      if (e instanceof AddressRefusal) setProblem(e.why === "changed" ? "changed" : "off");
      else setProblem(refusalOf(e) ? "failed" : "noAnswer");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog title={t("title")} open={open} onOpenChange={onOpenChange}>
      <form className="flex flex-col gap-5" onSubmit={(e) => (e.preventDefault(), void submit())}>
        <AddressField id={id} value={value} onChange={setValue} />
        <p className="text-sm text-ui-muted-foreground">{t("account", { account: device.account })}</p>
        {problem ? <p role="alert" className="text-sm text-ui-warn">{problem === "changed" ? t("otherPc") : problem === "off" ? t("noAnswer") : problem === "noAnswer" ? d("addressNoAnswer") : d("ask.failed")}</p> : null}
        <Button type="submit" variant="primary" className="w-full" disabled={busy || !value.trim() || value.trim() === device.address}>{t("save")}</Button>
      </form>
    </Dialog>
  );
}
