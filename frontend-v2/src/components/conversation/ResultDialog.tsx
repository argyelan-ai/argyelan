"use client";

import { Dialog } from "@/components/foundation/Overlay";
import { nameOf } from "@/lib/chatCore/result";
import { closeResult, useOpenResult } from "./openResult";
import { ResultView } from "./ResultView";

/**
 * Where `openResult` shows a result for now: the chat's dialog (a sheet on
 * the phone) with `ResultView` filling it. One per chat view.
 */
export function ResultDialog({ chatId }: { chatId: string }) {
  const open = useOpenResult(chatId);
  return (
    <Dialog title={open ? nameOf(open.path) : ""} open={open !== null} onOpenChange={(next) => (next ? undefined : closeResult())} className="md:w-[min(1120px,94vw)]">
      {open ? (
        <div className="h-[calc(100dvh-9rem)] md:h-[min(80dvh,820px)]">
          <ResultView chatId={open.chatId} path={open.path} />
        </div>
      ) : null}
    </Dialog>
  );
}
