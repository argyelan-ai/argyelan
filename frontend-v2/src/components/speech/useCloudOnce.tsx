"use client";

/**
 * "This time via the cloud" for a kept recording. With a key on the server the
 * tap writes it; without one the same tap asks for the key first. The chosen
 * recogniser is not touched, and nothing here goes to the cloud without a tap.
 */
import { useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconInfoCircle } from "@tabler/icons-react";
import type { Dictation, Platform, Recording, Status } from "@/components/conversation/useDictation";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { Dialog } from "@/components/foundation/Overlay";
import { api } from "@/lib/api";

/** The cloud recogniser of the server's register, and the secret it reads. */
const CLOUD = "elevenlabs";
const KEY = "elevenlabs_api_key";
const STROKE = 1.75;

function CloudInfo({ className }: { className?: string }) {
  const t = useTranslations("speechSetup.info");
  return (
    <Dialog
      title={t("title")}
      trigger={
        <Button variant="ghost" size="icon" aria-label={t("open")} className={className}>
          <IconInfoCircle aria-hidden stroke={STROKE} className="size-5" />
        </Button>
      }
    >
      <p className="text-sm text-ui-muted-foreground">{t("text")}</p>
    </Dialog>
  );
}

/** A new entry, or the value of the one that is there. */
const storeKey = (value: string) => api.secrets.create({ key: KEY, value, provider: CLOUD }).catch(() => api.secrets.update(KEY, { value }));

export function useCloudOnce(dict: Dictation, platform: Platform) {
  const t = useTranslations("speechSetup");
  /** The recording the key is asked for. */
  const [waiting, setWaiting] = useState<Recording | null>(null);
  const [value, setValue] = useState("");
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const looking = useRef(false);
  const kept = dict.state.kind === "kept" ? dict.state.recording : null;
  const open = waiting !== null && waiting === kept;
  // The answers come late: they act on the dictation as it is then.
  const now = useRef(dict);
  now.current = dict;
  const asked = useRef(waiting);
  asked.current = waiting;

  const close = () => {
    asked.current = null;
    setWaiting(null);
    setValue("");
    setFailed(false);
  };
  const ask = async (recording: Recording) => {
    if (looking.current) return;
    looking.current = true;
    // Asks this server only whether a key is stored. No answer: writing it says why.
    const status: Status | null = await platform.status(new AbortController().signal, CLOUD).catch(() => null);
    looking.current = false;
    if (status && !status.available && status.reason === "key_missing") return setWaiting(recording);
    now.current.retryVia(CLOUD, recording);
  };
  const write = async (event: FormEvent) => {
    event.preventDefault();
    const recording = waiting;
    if (!recording || !value.trim() || saving) return;
    setSaving(true);
    setFailed(false);
    const stored = await storeKey(value.trim()).then(() => true, () => false);
    setSaving(false);
    // Closed while it was stored: that was a "no" for now.
    if (asked.current !== recording) return;
    if (!stored) return setFailed(true);
    close();
    now.current.retryVia(CLOUD, recording);
  };

  const sheet = (
    <Dialog title={t("once.title")} open={open} onOpenChange={(next) => !next && close()}>
      <form data-region="speech-once" className="flex flex-col gap-4" onSubmit={(e) => void write(e)}>
        <div className="-my-1.5 flex items-center gap-2">
          <p className="min-w-0 flex-1 text-sm text-ui-muted-foreground">{t("once.lead")}</p>
          <CloudInfo className="-mr-2.5" />
        </div>
        <label className="block text-sm font-medium">
          <span className="mb-1.5 block">{t("key")}</span>
          <Input type="password" autoComplete="off" value={value} onChange={(e) => setValue(e.target.value)} />
        </label>
        {failed ? (
          <p role="alert" className="flex items-start gap-2 text-sm text-ui-warn">
            <IconAlertCircle aria-hidden className="mt-0.5 size-4 shrink-0" stroke={STROKE} />
            <span className="min-w-0">{t("once.notSaved")}</span>
          </p>
        ) : null}
        <div className="flex items-center gap-2">
          <Button type="submit" variant="primary" className="min-w-0 flex-1" disabled={!value.trim() || saving}>{t("once.write")}</Button>
          <Button type="button" variant="ghost" onClick={close}>{t("once.back")}</Button>
        </div>
      </form>
    </Dialog>
  );

  return { ask: (recording: Recording) => void ask(recording), info: <CloudInfo />, sheet };
}
