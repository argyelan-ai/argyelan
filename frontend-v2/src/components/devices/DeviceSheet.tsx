"use client";

/** The device from within a chat: what is true right now and its history. Setting up and everything rare is in the settings. */
import { useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { Spinner } from "@/components/foundation/Indicators";
import { Dialog } from "@/components/foundation/Overlay";
import type { ChatDevice } from "@/lib/chatCore/types";
import { DEVICES_HREF } from "./ChatDevices";
import { DeviceHistory } from "./DeviceHistory";
import { ListProblem } from "./DeviceParts";
import { DeviceNow } from "./DeviceNow";
import { parseTime } from "./map";
import { useDevices, useDevicesScreen, type Device, type Grant } from "./devices";

/** This chat's window comes from the chat's state, like the line; the list adds the device and the chat's title, and
 *  may be a moment behind: what it alone still says about this chat does not count. */
function withChatWindow(device: Device, chatId: string, item: ChatDevice, thisChat: string): Device {
  if (!item.visit) return device; // the line came from the list itself
  const listed = device.grants.find((g) => g.chatId === chatId);
  const others = device.grants.filter((g) => g.chatId !== chatId);
  if (item.ending === null && item.from === null && item.until === null) return { ...device, grants: others };
  const ending = item.ending ?? undefined;
  const mine: Grant = {
    chatId,
    chat: listed?.chat || thisChat,
    from: parseTime(item.from) ?? 0,
    until: parseTime(item.until) ?? 0,
    ...(ending ? { ending } : {}),
    ...(ending === "unsure" && listed?.again ? { again: true } : {}),
  };
  return { ...device, grants: [mine, ...others] };
}

export function DeviceSheet({ device, chatId, item, open, onOpenChange }: {
  device: Device | null;
  chatId?: string;
  item?: ChatDevice;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const router = useRouter();
  const t = useTranslations("devices");
  const all = useDevices();
  useDevicesScreen(open);
  const [history, setHistory] = useState(false);
  const change = (next: boolean) => {
    if (!next) setHistory(false);
    onOpenChange(next);
  };
  const shown = device && chatId && item ? withChatWindow(device, chatId, item, t("thisChat")) : device;
  const name = shown?.name ?? item?.name ?? "";
  return (
    <Dialog title={name} open={open} onOpenChange={change}>
      <div data-region="device" className="pt-2">
        {all?.listError ? <div className="mb-4"><ListProblem error={all.listError} onRetry={all.reloadList} /></div> : null}
        {shown ? (history ? <DeviceHistory device={shown} /> : <DeviceNow brief device={shown} onPage={(page) => (page === "history" ? setHistory(true) : router.push(`${DEVICES_HREF}&device=${shown.id}&page=${page}`))} />) : all ? null : <Spinner />}
      </div>
    </Dialog>
  );
}
