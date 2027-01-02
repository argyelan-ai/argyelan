"use client";

/**
 * One device, right now: what is true in one sentence, the one thing to do
 * about it, and below a few quiet lines. The same view in the settings and in
 * the window that opens from a chat.
 */
import { useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Switch } from "@/components/foundation/Choice";
import { Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import { refusalOf } from "@/lib/api";
import { ConnectionDialog } from "./ConnectionDialog";
import { Countdown, Explained, Row, Statement, useClock, useDeviceState, useLeft } from "./DeviceParts";
import { useDay } from "./DeviceHistory";
import { RemoveDialog } from "./RemoveDialog";
import { openGrants, openWindowGrants, useDevices, type Device } from "./devices";
import type { DevicePage } from "./useDeviceRoute";

/** `brief`: in the window of a chat, which leaves what is rare to the settings. */
export function DeviceNow({ device, onPage, brief }: { device: Device; onPage: (page: DevicePage) => void; brief?: boolean }) {
  const t = useTranslations("devices");
  const [open, setOpen] = useState<"connection" | "remove" | null>(null);
  const usable = device.setup === "ready" && device.reach !== "changed";
  const last = typeof device.visits === "string" ? undefined : device.visits[0];
  // One chat is in: its start stands below the bar already.
  const inside = openWindowGrants(device, useNow(10_000));
  const shown = usable && device.reach === "ok" && inside.length === 1 && !inside[0].ending;
  const day = useDay();
  const clock = useClock();
  return (
    <div className="flex flex-col gap-12">
      <Now device={device} onPage={onPage} onRemove={() => setOpen("remove")} />
      {device.setup === "ready" ? (
        <ul>
          {usable ? <MayAsk device={device} /> : null}
          <Row onClick={() => onPage("history")} value={last && !shown ? `${day(last.from)}, ${clock(last.from)}` : undefined}>{t("history.title")}</Row>
          {brief ? null : (
            <>
              <Row onClick={() => setOpen("connection")}>{t("connection.title")}</Row>
              <Row onClick={() => setOpen("remove")} chevron={false}>{t("remove.open")}</Row>
            </>
          )}
        </ul>
      ) : null}
      <ConnectionDialog device={device} open={open === "connection"} onOpenChange={(next) => setOpen(next ? "connection" : null)} />
      <RemoveDialog device={device} open={open === "remove"} onOpenChange={(next) => setOpen(next ? "remove" : null)} />
    </div>
  );
}

function MayAsk({ device }: { device: Device }) {
  const t = useTranslations("devices");
  const all = useDevices()!;
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<"failed" | "noAnswer" | null>(null);
  const change = async (on: boolean) => {
    if (busy) return;
    setProblem(null);
    setBusy(true);
    try {
      await all.setLocked(device.id, !on);
    } catch (e) {
      setProblem(refusalOf(e) ? "failed" : "noAnswer");
    } finally {
      setBusy(false);
    }
  };
  return (
    <li className="flex flex-col gap-1 text-base hairline-b">
      <div className="flex min-h-13 items-center gap-3">
        <span className="min-w-0 flex-1">{t("mayAsk")}</span>
        <span className="-mr-0.5 flex md:mr-0"><Switch checked={!device.locked} disabled={busy} onCheckedChange={(on) => void change(on)} label={t("mayAsk")} /></span>
      </div>
      {problem ? <p role="alert" className="pb-2 text-sm text-ui-warn">{t(problem === "noAnswer" ? "lockNoAnswer" : "ask.failed")}</p> : null}
    </li>
  );
}

function Now({ device, onPage, onRemove }: { device: Device; onPage: (page: DevicePage) => void; onRemove: () => void }) {
  const t = useTranslations("devices.now");
  const d = useTranslations("devices");
  const all = useDevices()!;
  const now = useNow(10_000);
  const grants = openGrants(device, now);
  const { words: title, warn } = useDeviceState(now)(device);
  const { reach } = device;
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<"action" | null>(null);
  const act = async (run: () => Promise<void>) => {
    if (busy) return;
    setProblem(null);
    setBusy(true);
    try {
      await run();
    } catch {
      setProblem("action");
    } finally {
      setBusy(false);
    }
  };
  const alert = problem ? <p role="alert" className="mt-3 text-sm text-ui-warn">{d("ask.failed")}</p> : null;
  if (reach === "changed" && device.locked)
    return <Statement title={title} action={<Button variant="secondary" onClick={() => onPage("setup")}>{t("changed.mine")}</Button>}>{t("changed.why")}</Statement>;
  if (reach === "changed")
    return (
      <Statement
        warn
        title={title}
        action={<><Button variant="primary" disabled={busy} onClick={() => void act(() => all.setLocked(device.id, true))}>{t("changed.stay")}</Button><Button variant="secondary" onClick={() => onPage("setup")}>{t("changed.mine")}</Button></>}
      >
        {t("changed.text")}
        {alert}
      </Statement>
    );
  // Access and its end come before reach; an unknown setup word hides none of it.
  if (grants.length) return <Inside device={device} now={now} title={title} warn={warn} />;
  if (device.setup === "none" || device.setup === "waiting")
    return <Statement warn={warn} title={title} action={<Button variant="primary" onClick={() => onPage("setup")}>{t(`${device.setup}.do`)}</Button>}>{t(`${device.setup}.text`)}</Statement>;
  if (device.setup === "removing")
    return <Statement live title={title} action={<Button variant="secondary" onClick={onRemove}>{t("removing.do")}</Button>}>{t("removing.text")}</Statement>;
  if (reach !== "ok")
    return (
      <Statement live title={title} action={<Button variant="primary" disabled={reach === "trying" || busy} onClick={() => void act(() => all.retry(device.id))}>{reach === "trying" ? <Spinner className="text-ui-primary-foreground" /> : null}{t("unreachable.do")}</Button>}>
        {t("unreachable.text")}
        {problem ? <p role="alert" className="mt-3 text-sm text-ui-warn">{d("ask.failed")}</p> : null}
      </Statement>
    );
  return device.locked ? <Statement title={title}>{t("locked.text")}</Statement> : (
    <Statement title={title}>
      <Explained of="access">{t("ready.text")}</Explained>
    </Statement>
  );
}

/** One chat: its time, large, and every minute of it. More: a line for each. */
function Inside({ device, now, title, warn }: { warn?: boolean; device: Device; now: number; title: string }) {
  const t = useTranslations("devices.now");
  const d = useTranslations("devices");
  const all = useDevices()!;
  const left = useLeft(now, all.listError?.kind === "stale");
  const grants = openGrants(device, now);
  const [grant] = grants;
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<"end" | "again" | "settle" | "lost" | "retry" | null>(null);
  const offline = device.reach === "unreachable" || device.reach === "trying";
  const note = device.reach === "unreachable" ? d("state.unreachableLine") : device.reach === "trying" ? d("state.trying") : null;
  const label = (g: { chatId: string | null; chat: string }) => (g.chatId === null ? d("deletedChat") : g.chat);
  const act = async (chatId: string | null, kind: "end" | "again" | "settle", run: () => Promise<void>) => {
    if (busy !== null) return;
    setProblem(null);
    setBusy(chatId ?? "settle");
    try {
      await run();
    } catch (e) {
      // "Stop it again": the access is shut already, only the stop did not work.
      if (kind === "end" && !refusalOf(e)) setProblem("lost");
      else setProblem(kind);
    } finally {
      setBusy(null);
    }
  };
  const retry = async () => {
    if (busy !== null) return;
    setProblem(null);
    setBusy("retry");
    try {
      await all.retry(device.id);
    } catch {
      setProblem("retry");
    } finally {
      setBusy(null);
    }
  };
  const text = problem === "end" ? d("endFailed") : problem === "lost" ? d("endNoAnswer") : d("ask.failed");
  const alert = problem ? <p role="alert" className="mt-3 text-sm text-ui-warn">{text}</p> : null;
  const quiet = note ? <span className="mt-1 block text-sm text-ui-muted-foreground">{note}</span> : null;
  if (grants.length > 1)
    return (
      <div>
        <Statement title={title}>{quiet}</Statement>
        <ul className="mt-3">
          {grants.map((g, i) => {
            const chatId = g.chatId;
            return (
              <li key={chatId ?? `deleted-${i}`} className="flex min-h-15 items-center gap-3 hairline-b">
                <span className="min-w-0 flex-1 truncate text-base">{label(g)}</span>
                <span className="text-sm text-ui-muted-foreground tabular-nums">{left(g)}</span>
                {g.ending === "unsure" && (g.again || chatId === null) ? (
                  <Button variant="secondary" size="sm" disabled={busy !== null} onClick={() => void act(chatId, "settle", () => all.settle(device.id, chatId))}>{t("unsure.settle")}</Button>
                ) : null}
                {chatId !== null ? (
                  <Button variant="secondary" size="sm" aria-label={t("endFor", { chat: g.chat })} disabled={g.ending === "running" || busy === chatId} onClick={() => void act(chatId, g.ending ? "again" : "end", () => all.end(device.id, chatId))}>{t("endShort")}</Button>
                ) : null}
              </li>
            );
          })}
        </ul>
        {offline ? <div className="mt-4"><Button variant="secondary" className="w-full md:w-auto" disabled={busy !== null || device.reach === "trying"} onClick={() => void retry()}>{t("unreachable.do")}</Button></div> : null}
        {alert}
      </div>
    );
  if (grant.ending) {
    const canStop = grant.chatId !== null;
    const showSettle = grant.again || !canStop;
    // A PC that does not answer cannot be stopped: first see whether it is back. The stop stays, it may be back already.
    const checkFirst = offline && canStop && !grant.again;
    const check = (variant: "primary" | "secondary") => <Button variant={variant} disabled={busy !== null || device.reach === "trying"} onClick={() => void retry()}>{t("unreachable.do")}</Button>;
    const actions = grant.ending === "unsure" ? (
      <>
        {showSettle ? <Button variant={showSettle && (!canStop || grant.again) ? "primary" : "secondary"} disabled={busy !== null} onClick={() => void act(grant.chatId, "settle", () => all.settle(device.id, grant.chatId))}>{t("unsure.settle")}</Button> : null}
        {checkFirst ? check("primary") : null}
        {canStop ? <Button variant={grant.again || checkFirst ? "secondary" : "primary"} disabled={busy !== null} onClick={() => void act(grant.chatId, "again", () => all.end(device.id, grant.chatId!))}>{t("unsure.do")}</Button> : null}
        {offline && !checkFirst && !(grant.again && canStop) ? check("secondary") : null}
      </>
    ) : offline ? (
      <Button variant="primary" disabled={busy !== null || device.reach === "trying"} onClick={() => void retry()}>{t("unreachable.do")}</Button>
    ) : null;
    return <Statement live warn={warn} title={title} action={actions}>{t(grant.ending === "unsure" && grant.again ? "unsure.again" : `${grant.ending}.text`, { chat: label(grant) })}{grant.chatId === null ? <span className="mt-1 block text-sm text-ui-muted-foreground">{d("deletedChat")}</span> : null}{quiet}{alert}</Statement>;
  }
  return (
    <div data-statement>
      <p className="text-xl font-medium tracking-tight tabular-nums">{left(grant)}</p>
      <p className="text-base">{title}</p>
      {quiet}
      {all.listError?.kind === "stale" ? null : <div className="mt-6"><Countdown label={t("open.meter")} from={grant.from} until={grant.until} now={now} /></div>}
      <div className="mt-6 flex flex-col gap-2 md:flex-row">
        {grant.chatId !== null ? <Button variant="primary" disabled={busy !== null} className="w-full md:w-auto" onClick={() => void act(grant.chatId, "end", () => all.end(device.id, grant.chatId!))}>{t("end")}</Button> : null}
        {offline ? <Button variant="secondary" disabled={busy !== null || device.reach === "trying"} onClick={() => void retry()}>{t("unreachable.do")}</Button> : null}
      </div>
      {alert}
    </div>
  );
}
