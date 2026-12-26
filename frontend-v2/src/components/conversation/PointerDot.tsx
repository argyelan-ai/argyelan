"use client";

import { cn } from "@/lib/utils";
import type { ScreenPointer } from "@/lib/chatCore/screen";

export function PointerDot({ pointer, testId, className }: { pointer: ScreenPointer; testId?: string; className?: string }) {
  return (
    <span
      data-testid={testId}
      aria-hidden
      className={cn("pointer-events-none absolute size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border border-ui-background bg-ui-primary", className)}
      style={{ left: `${pointer.x * 100}%`, top: `${pointer.y * 100}%` }}
    />
  );
}
