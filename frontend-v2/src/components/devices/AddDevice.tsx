"use client";

import { useId, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { Dialog } from "@/components/foundation/Overlay";
import { refusalOf } from "@/lib/api";
import { AddressField } from "./DeviceParts";
import { useDevices } from "./devices";

/** A PC that is not in the list yet: what it is called and where it is. An address that is already there opens that PC. */
export function AddDevice({ open, onOpenChange, onAdded }: { open: boolean; onOpenChange: (open: boolean) => void; onAdded: (id: string) => void }) {
  const t = useTranslations("devices.add");
  const d = useTranslations("devices");
  const { add, devices } = useDevices()!;
  const [name, setName] = useState("");
  const [address, setAddress] = useState("");
  const id = useId();
  const same = devices.find((d) => d.address === address.trim());
  const ready = !!same || (!!name.trim() && !!address.trim());
  const plain = { autoComplete: "off", autoCapitalize: "off", autoCorrect: "off", spellCheck: false } as const;
  const sending = useRef(false);
  const [problem, setProblem] = useState<"nameTaken" | "deviceKnown" | "failed" | null>(null);
  const submit = async () => {
    if (!ready || sending.current) return;
    if (same) {
      onOpenChange(false);
      onAdded(same.id);
      return;
    }
    sending.current = true;
    setProblem(null);
    try {
      const id = await add(name.trim(), address.trim());
      onOpenChange(false);
      onAdded(id);
    } catch (e) {
      const reason = refusalOf(e)?.reason;
      setProblem(reason === "name_taken" ? "nameTaken" : reason === "device_known" ? "deviceKnown" : "failed");
    } finally {
      sending.current = false;
    }
  };
  return (
    <Dialog title={t("title")} open={open} onOpenChange={onOpenChange} dismissible={false}>
      <form className="flex flex-col gap-5" onSubmit={(e) => (e.preventDefault(), void submit())}>
        <div>
          <label htmlFor={`${id}-n`} className="mb-1.5 block text-sm font-medium">{t("name")}</label>
          <Input id={`${id}-n`} value={name} placeholder={t("nameExample")} {...plain} onChange={(e) => setName(e.target.value)} aria-invalid={problem === "nameTaken" || undefined} className="has-[[aria-invalid=true]]:border-ui-warn" />
          {problem === "nameTaken" ? <p role="alert" className="mt-1.5 text-sm text-ui-warn">{t("nameTaken")}</p> : null}
        </div>
        <AddressField id={`${id}-a`} value={address} onChange={setAddress}>
          {same ? <p role="status" className="mt-1.5 text-sm text-ui-muted-foreground">{t("same", { name: same.name })}</p> : null}
        </AddressField>
        {problem && problem !== "nameTaken" ? <p role="alert" className="text-sm text-ui-warn">{problem === "deviceKnown" ? t("deviceKnown") : d("ask.failed")}</p> : null}
        <Button type="submit" variant="primary" className="w-full" disabled={!ready}>{t(same ? "openSame" : "next")}</Button>
      </form>
    </Dialog>
  );
}
