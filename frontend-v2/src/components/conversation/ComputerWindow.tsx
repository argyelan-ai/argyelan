"use client";

import { useEffect } from "react";
import { useTranslations } from "next-intl";
import { Dialog, usePhone } from "@/components/foundation/Overlay";
import { TabPanel, Tabs } from "@/components/foundation/Tabs";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import type { ChatPlace } from "@/lib/chatCore/types";
import { closeComputer, openComputer, useComputerWindow } from "@/lib/chatCore/computerWindow";
import { ChatFilesPage } from "./ChatFilesPage";
import { ComputerPage } from "./ComputerPage";
import { ConsoleView } from "./ConsoleView";
import { ScreenView } from "./ScreenView";
import { usePlaceFiles } from "./usePlaceFiles";

export function ComputerWindow({
  chatId,
  place,
  turnEnd,
  running,
  isAdmin,
  items = [],
  more = false,
}: {
  chatId: string;
  place: ChatPlace | null;
  turnEnd: number;
  running: boolean;
  isAdmin: boolean;
  items?: TimelineItem[];
  /** Older entries of the conversation are not loaded. */
  more?: boolean;
}) {
  const t = useTranslations("conversation");
  const ts = useTranslations("conversation.screen");
  const tf = useTranslations("conversation.computerFiles");
  const phone = usePhone();
  const win = useComputerWindow(chatId);
  const filesActive = !!place && win?.tab === "files";
  const files = usePlaceFiles(chatId, filesActive, turnEnd);

  useEffect(() => () => closeComputer(), [chatId]);
  // Without a computer there is no window, and none may come back by itself.
  const gone = !place && !!win;
  useEffect(() => {
    if (gone) closeComputer();
  }, [gone]);

  if (!place || !win) return null;

  const tabs = [
    { value: "screen", label: ts("tab") },
    { value: "files", label: tf("title") },
    { value: "console", label: ts("console") },
  ];

  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) closeComputer();
      }}
      title={t("computer.title")}
      className={phone ? undefined : "w-[960px]"}
    >
      <Tabs
        items={tabs}
        value={win.tab}
        onValueChange={(value) => openComputer(chatId, value === "files" ? "files" : value === "console" ? "console" : "screen")}
        label={t("computer.title")}
        variant="segment"
        className="flex flex-col gap-4"
      >
        <TabPanel value="screen" className="flex flex-col gap-4">
          <div className={phone ? "-mx-5" : undefined}>
            <ScreenView chatId={chatId} active={win.tab === "screen"} running={running} edge={phone} mayRestart={isAdmin} />
          </div>
          <ComputerPage chatId={chatId} place={place} isAdmin={isAdmin} />
        </TabPanel>
        <TabPanel value="files" className="flex flex-col gap-4">
          <ChatFilesPage chatId={chatId} files={files} reload={files.reload} />
        </TabPanel>
        <TabPanel value="console" className="flex flex-col gap-4">
          <ConsoleView items={items} active={win.tab === "console"} more={more} />
        </TabPanel>
      </Tabs>
    </Dialog>
  );
}
