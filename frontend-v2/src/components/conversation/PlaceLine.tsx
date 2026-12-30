"use client";

/** One quiet line above the message field: what the chat's own computer is doing. */
import { useTranslations } from "next-intl";
import type { ChatPlace, ChatProject } from "@/lib/chatCore/types";
import { cn } from "@/lib/utils";
import { placeLine } from "./placeState";

export function PlaceLine({ place, projectWaits }: { place?: ChatPlace | null; projectWaits?: ChatProject["waits"] }) {
  const t = useTranslations("conversation.place");
  const line = placeLine(place);
  const sameDisk = (line?.key === "disk" && projectWaits === "disk") || (line?.key === "diskUnknown" && projectWaits === "disk_unknown");
  if (!line || sameDisk) return null;
  return (
    <div role="status" data-region="place" className={cn("mx-auto w-full max-w-[728px] shrink-0 px-4 text-sm md:px-6", line.tone === "warn" ? "text-ui-warn" : "text-ui-muted-foreground")}>
      <p className="py-1.5">{t(line.key, line.values)}</p>
    </div>
  );
}
