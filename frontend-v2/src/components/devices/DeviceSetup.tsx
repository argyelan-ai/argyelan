"use client";

/**
 * The one step that has to be done at the PC. The command is given out only
 * there: copied anywhere else it would sit in the wrong clipboard. Every other
 * screen says where to go on, and notices when it is done. The command tells
 * Argyelan which PC it ran on, so a first setup and a PC that changed are the
 * same few steps, and nobody compares anything. Only a PC that cannot reach
 * Argyelan needs one line pasted by hand.
 */
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconCheck } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { Input } from "@/components/foundation/Input";
import { Unfold } from "@/components/ui/Unfold";
import { cn } from "@/lib/utils";
import { copyText } from "@/lib/clipboard";
import { ConnectionDialog } from "./ConnectionDialog";
import { AddressField, Explained, onWindows, Statement, STROKE } from "./DeviceParts";
import { useDevices, type Device, type LinkProblem } from "./devices";

/** These are mended by running the command once more; the others are not. */
const RUN_AGAIN: readonly LinkProblem[] = ["closed", "refused", "expired"];

/** How an installation gets an address over HTTPS. */
const GUIDE = "https://github.com/argyelan-ai/argyelan/blob/main/docs/handbook/operations/reverse-proxy.md#recommended-remote-path-tailscale";

export function DeviceSetup({ device, onDone }: { device: Device; onDone: () => void }) {
  const t = useTranslations("devices.setup");
  const root = useTranslations("devices");
  const { begin, command, connect, leaveSetup, link, openSetup, renew, secureSite } = useDevices()!;
  const [copied, setCopied] = useState<boolean | null>(null);
  const [explained, setExplained] = useState(false);
  const [shown, setShown] = useState(false);
  const [line, setLine] = useState("");
  // Once asked for, the field stays: another try must not take the line away.
  const [byHand, setByHand] = useState(false);
  const [address, setAddress] = useState(false);
  const [addr, setAddr] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [making, setMaking] = useState(false);
  const [before] = useState(() => device.checkedAt ?? null);
  const commandAt = useRef(Date.now());
  const id = useId();
  const addressId = useId();
  const busy = link.kind === "running";
  const why = link.kind === "failed" ? link.why : null;
  useEffect(() => {
    if (typeof command === "string" && command !== "insecure" && command !== "failed") commandAt.current = Date.now();
  }, [command]);
  useEffect(() => {
    // Every opening asks for the command once: each call voids the word before.
    if (device.setup === "none") {
      if (device.address) void Promise.resolve(begin(device.id, device.address)).catch(() => {});
    } else if (onWindows()) {
      // Opening only watches for done; the command is asked for by Copy or Show, so opening voids none.
      openSetup?.(device.id);
    }
    return () => leaveSetup?.(device.id);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per opening
  }, [device.id]);
  useEffect(() => {
    if (why === "silent") setByHand(true);
    if (!why || !RUN_AGAIN.includes(why)) return;
    setCopied(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per answer
  }, [link]);
  const settled = device.setup === "ready" && device.reach === "ok" && !!device.checkedAt && device.checkedAt !== before;
  // Done here, or meanwhile at the PC while this screen waited.
  if (link.kind === "ok" || settled)
    return <Statement live title={t("done.title")} action={<Button variant="primary" onClick={onDone}>{t("done.do")}</Button>}>{t("done.text")}</Statement>;
  const retrySetup = () => {
    const useAddress = device.address || addr.trim();
    const run = device.setup === "none" ? (useAddress ? begin(device.id, useAddress) : Promise.resolve()) : renew(device.id);
    void Promise.resolve(run).catch(() => {});
  };
  if (command === "failed")
    return (
      <div>
        <p role="alert" className="text-sm text-ui-warn">{t("commandFailed")}</p>
        <Button variant="primary" className="mt-4" onClick={retrySetup}>{root("retry")}</Button>
      </div>
    );
  if (device.setup === "none" && !device.address && !submitted) {
    const submitAddress = () => {
      if (!addr.trim()) return;
      setSubmitted(true);
      void Promise.resolve(begin(device.id, addr.trim())).catch(() => {});
    };
    return (
      <form onSubmit={(e) => (e.preventDefault(), submitAddress())}>
        <AddressField id={addressId} value={addr} onChange={setAddr} />
        <Button type="submit" variant="primary" className="mt-8 w-full md:w-auto" disabled={!addr.trim()}>{root("add.next")}</Button>
      </form>
    );
  }
  if (!secureSite) return <Statement title={t("insecure.none")} action={<Button variant="primary" nativeButton={false} render={<a href={GUIDE} target="_blank" rel="noreferrer" />}>{t("insecure.guide")}</Button>}>{t("insecure.why")}</Statement>;
  const secure = `${secureSite}/settings?section=devices&device=${device.id}&page=setup`;
  if (!onWindows())
    return (
      <div>
        <Statement title={t("elsewhere.title")} />
        <Steps className="mt-4" steps={[<>{t("elsewhere.open")}<span className="block font-mono text-sm wrap-anywhere text-ui-muted-foreground">{secureSite}</span></>, t("elsewhere.go"), t("elsewhere.pick", { name: device.name })]} />
        <Button variant="primary" className="mt-8 w-full md:w-auto" onClick={onDone}>{t("elsewhere.do")}</Button>
      </div>
    );
  if (command === "insecure")
    return (
      <Statement title={t("insecure.title")} action={<Button variant="primary" nativeButton={false} render={<a href={secure} />}>{t("insecure.do")}</Button>}>
        {t("insecure.why")}
        <span className="mt-2 block font-mono wrap-anywhere">{secureSite}</span>
      </Statement>
    );
  const ready = !byHand || !!line.trim();
  const go = () => connect(device.id, byHand ? line.trim() : undefined);
  const ensureCommand = async (): Promise<string | null> => {
    const rerun = why !== null && RUN_AGAIN.includes(why);
    if (typeof command === "string" && command !== "insecure" && command !== "failed" && !rerun && Date.now() - commandAt.current < 14 * 60_000) return command;
    if (making) return null;
    setMaking(true);
    try {
      const made = await Promise.resolve(renew(device.id));
      if (typeof made === "string" && made) commandAt.current = Date.now();
      return typeof made === "string" && made ? made : null;
    } catch {
      return null;
    } finally {
      setMaking(false);
    }
  };
  const copy = async () => {
    if (making) return;
    const text = await ensureCommand();
    if (text === null) return;
    const ok = await copyText(text);
    setCopied(ok);
    if (!ok) {
      setExplained(true);
      setShown(true);
    }
  };
  const toggleShow = async () => {
    if (shown) {
      setShown(false);
      return;
    }
    const text = await ensureCommand();
    if (text === null) return;
    setShown(true);
  };
  const runAgain = !!why && RUN_AGAIN.includes(why);
  // One thing at a time: what went wrong is over once the next step is done.
  const problem = why && why !== "silent" && !(runAgain && copied) ? why : null;
  const restart = () => {
    setByHand(false);
    setLine("");
    setCopied(null);
    void Promise.resolve(renew(device.id)).catch(() => {});
  };
  // The steps are done; only the PC's answer did not arrive. Nothing else is on the page.
  if (byHand)
    return (
      <form onSubmit={(e) => (e.preventDefault(), ready && !busy && go())}>
        <Statement live title={t("answer.title")}>{t("answer.text")}</Statement>
        <div className="mt-6"><Input id={id} value={line} aria-label={t("answer.title")} autoComplete="off" autoCapitalize="off" autoCorrect="off" spellCheck={false} onChange={(e) => setLine(e.target.value)} className="font-mono" /></div>
        {problem ? <p role="alert" className="mt-4 text-sm text-ui-warn">{t("answer.failed")}</p> : null}
        <div className="mt-6 flex flex-col gap-2 md:flex-row">
          <Button type="submit" variant="primary" disabled={!ready || busy}>{busy ? <Spinner className="text-ui-primary-foreground" /> : null}{t(busy ? "connecting" : "connect")}</Button>
          <Button type="button" variant="secondary" onClick={restart}>{t("answer.restart")}</Button>
        </div>
      </form>
    );
  const connectable = copied !== null;
  const steps = ["copy", "start", "terminal", "paste", ...(connectable ? ["connect"] : [])];
  const toAddress = problem === "changed" || problem === "off";
  return (
    <form onSubmit={(e) => (e.preventDefault(), connectable && ready && !busy && go())}>
      <div className="-mt-2">
        <Explained
          of="command"
          open={explained}
          onOpenChange={setExplained}
          more={
            <div className="mt-3">
              {copied === false ? <p role="alert" className="mb-3 text-sm text-ui-warn">{t("copyFailed")}</p> : null}
              <Button type="button" variant="secondary" size="sm" disabled={making} aria-expanded={shown} onClick={() => void toggleShow()}>{t(shown ? "hide" : "show")}</Button>
              <Unfold open={shown}>
                {/* The whole command is some 50 lines: it scrolls in itself, the steps stay in reach. */}
                <pre data-testid="device-command" tabIndex={0} aria-label={t("show")} className="mt-3 max-h-64 overflow-y-auto rounded-lg bg-ui-card p-4 font-mono text-xs leading-relaxed whitespace-pre-wrap text-ui-muted-foreground wrap-anywhere">{command}</pre>
              </Unfold>
            </div>
          }
        >
          <Statement title={t("title")} />
        </Explained>
      </div>
      <Steps className="mt-3" done={copied ? 1 : 0} steps={steps.map((step, i) => t(i === 0 && copied ? "copied" : `steps.${step}`))} />
      {problem ? <p role="alert" className="mt-6 text-sm text-ui-warn">{t(`failed.${problem}`)}</p> : null}
      <span role="status" className="sr-only">{copied ? t("copied") : null}</span>
      <div className="mt-8 flex flex-col gap-2 md:flex-row">
        {connectable ? (
          <>
            {problem === "changed" ? (
              <Button type="button" variant="primary" onClick={() => setAddress(true)}>{t("checkAddress")}</Button>
            ) : (
              <Button type="submit" variant="primary" disabled={!ready || busy}>{busy ? <Spinner className="text-ui-primary-foreground" /> : null}{t(busy ? "connecting" : toAddress ? "connectAgain" : "connect")}</Button>
            )}
            {problem === "changed" ? (
              <Button type="submit" variant="secondary">{t("connectAgain")}</Button>
            ) : toAddress ? (
              <Button type="button" variant="secondary" onClick={() => setAddress(true)}>{t("checkAddress")}</Button>
            ) : (
              <Button type="button" variant="secondary" disabled={making} onClick={() => void copy()}>{t(copied ? "copyAgain" : "copy")}</Button>
            )}
          </>
        ) : <Button type="button" variant="primary" disabled={making} onClick={() => void copy()}>{t(runAgain ? "copyAgain" : "copy")}</Button>}
      </div>
      <ConnectionDialog device={device} open={address} onOpenChange={setAddress} />
    </form>
  );
}

/** What to do, one after the other, on the text edge of the list of devices. */
function Steps({ steps, done = 0, className }: { steps: ReactNode[]; done?: number; className?: string }) {
  return (
    <ol className={cn("flex flex-col gap-3 text-base", className)}>
      {steps.map((step, i) => (
        <li key={i} className={i < done ? "flex gap-4 text-ui-muted-foreground" : "flex gap-4"}>
          <span aria-hidden className="flex h-6 w-5 shrink-0 items-center text-ui-dim tabular-nums">{i < done ? <IconCheck className="size-4" stroke={STROKE} /> : i + 1}</span>
          <span className="min-w-0">{step}</span>
        </li>
      ))}
    </ol>
  );
}
