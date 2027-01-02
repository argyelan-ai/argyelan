"use client";

/**
 * Settings › Devices: the PCs chats may work on. A list, one page per device,
 * and from there its history or the one step at the PC. Each page says one
 * thing and has at most one main button.
 */
import { useEffect } from "react";
import { useTranslations } from "next-intl";
import { IconChevronLeft } from "@tabler/icons-react";
import { PhoneHead } from "@/components/layout/PhoneHead";
import { Button } from "@/components/foundation/Button";
import { DeviceHistory } from "./DeviceHistory";
import { DeviceList } from "./DeviceList";
import { DeviceNow } from "./DeviceNow";
import { DeviceSetup } from "./DeviceSetup";
import { ListProblem, STROKE } from "./DeviceParts";
import { useDeviceRoute } from "./useDeviceRoute";
import { useDevices, useDevicesScreen } from "./devices";

export function DevicesSection({ onLeave }: { onLeave?: () => void }) {
  const t = useTranslations("devices");
  const all = useDevices();
  useDevicesScreen();
  const { device: id, page, go } = useDeviceRoute();
  const device = all?.devices.find((d) => d.id === id);
  const gone = !!all && !all.listError && !!id && !device;
  useEffect(() => {
    if (gone) go(null, null, true);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once, when the device went
  }, [gone]);
  if (!all) return null;
  // The name is the largest word of a device's pages; the history says whose it is.
  const title = !device ? t("title") : page === "history" ? <>{t("history.title")}<span className="ml-2 text-base font-normal tracking-normal text-ui-muted-foreground">{device.name}</span></> : device.name;
  // From a page of the device to the device, from there to the list.
  const back = !device ? null : page && device.setup !== "none" && device.setup !== "waiting" ? () => go(device.id) : () => go(null);
  return (
    <div className="ui-scope md:max-w-xl" data-region="settings-devices">
      <div className="-mx-4 md:hidden">
        <PhoneHead testId="devices-head" title={title} onBack={back ?? onLeave} />
      </div>
      <div className="hidden md:block">
        {device ? <Button variant="ghost" size="sm" className="-ml-2.5" onClick={back!}><IconChevronLeft aria-hidden stroke={STROKE} />{page === "history" ? device.name : t("title")}</Button> : null}
        <h2 className={device ? "mt-3 truncate text-2xl font-semibold tracking-tight" : "text-2xl font-semibold tracking-tight"}>{device && page === "history" ? t("history.title") : title}</h2>
      </div>
      <div className={device || !all.devices.length ? "pt-6" : "pt-5 md:pt-2"}>
        {all.listError ? <div className="mb-4"><ListProblem error={all.listError} onRetry={all.reloadList} /></div> : null}
        {!device ? (
          all.listError?.kind === "failed" && !all.devices.length ? null : <DeviceList onOpen={(d) => go(d.id)} />
        ) : page === "history" ? (
          <DeviceHistory device={device} />
        ) : page === "setup" ? (
          <DeviceSetup device={device} onDone={() => go(device.id, null, true)} />
        ) : (
          <DeviceNow device={device} onPage={(next) => go(device.id, next)} />
        )}
      </div>
    </div>
  );
}
