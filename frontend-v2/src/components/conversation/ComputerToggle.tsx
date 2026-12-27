"use client";

/**
 * The fixed button in an open chat's head that opens and closes the chat's
 * computer (side panel on a PC, sheet or picture on a phone). Only there when
 * the chat has a computer. It opens where this chat was left, else on the
 * newest result, else on Files — never the Screen tab by itself, and it never
 * starts the browser (`toggleComputer`).
 *
 * It is the panel's own sign, at the outer right edge of the head, on the
 * side where the panel opens.
 */
import { useTranslations } from "next-intl";
import { IconLayoutSidebarRight, IconLayoutSidebarRightFilled } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { shownAsOpen, toggleComputer, useComputerWindow } from "@/lib/chatCore/computerWindow";
import { usePhone } from "@/components/foundation/Overlay";

export function ComputerToggle({ chatId, newest }: { chatId: string; /** The newest result, below the files folder. */ newest: string | null }) {
  const t = useTranslations("conversation.computer");
  const phone = usePhone();
  // On a phone it stands for the sheet: the screen strip above the chat has its own ×.
  const open = shownAsOpen(useComputerWindow(chatId), phone);
  const Sign = open ? IconLayoutSidebarRightFilled : IconLayoutSidebarRight;
  return (
    <Button
      variant="ghost"
      size="icon"
      aria-expanded={open}
      aria-label={t("title")}
      title={t(open ? "hide" : "show")}
      data-testid="computer-toggle"
      onClick={() => toggleComputer(chatId, newest, { phone })}
      className="size-11 shrink-0 rounded-full aria-expanded:bg-transparent aria-expanded:hover:bg-ui-muted md:size-9 md:rounded-md"
    >
      <Sign aria-hidden className="size-5" stroke={1.75} />
    </Button>
  );
}
