"use client";

/**
 * Tabs of Style A: `segment` (a filled strip, e.g. the program choice in the
 * model window), `line` (underlined words) and `pill` (words, the chosen one
 * on a quiet surface: the head of the computer panel beside a chat).
 * Arrow keys move, Home/End jump. Adapted from CopilotKit/OpenBot @63472ce
 * (tabs.tsx), MIT License, Copyright (c) 2026 CopilotKit — see CREDITS.md.
 */

import type { ReactNode } from "react";
import { Tabs as TabsPrimitive } from "@base-ui/react/tabs";
import { cn } from "@/lib/utils";

export interface TabItem {
  value: string;
  label: ReactNode;
  icon?: ReactNode;
  disabled?: boolean;
}

export interface TabsProps {
  items: TabItem[];
  value: string;
  onValueChange: (value: string) => void;
  /** Accessible name of the strip. */
  label: string;
  variant?: "segment" | "line" | "pill";
  className?: string;
  /** Buttons at the end of the strip's row (the panel's full screen and close). */
  end?: ReactNode;
  /** The row of strip and `end`. */
  headClassName?: string;
  /** <TabPanel value=…> elements. */
  children?: ReactNode;
}

export function Tabs({ items, value, onValueChange, label, variant = "segment", className, end, headClassName, children }: TabsProps) {
  const line = variant === "line";
  const pill = variant === "pill";
  const list = (
      <TabsPrimitive.List
        aria-label={label}
        activateOnFocus
        className={pill ? "flex min-w-0 flex-1 gap-1 overflow-x-auto [scrollbar-width:none]" : line ? cn("flex gap-4", !end && "hairline-b") : "flex gap-1 rounded-lg bg-ui-muted p-1"}
      >
        {items.map((tab) => (
          <TabsPrimitive.Tab
            key={tab.value}
            value={tab.value}
            disabled={tab.disabled}
            className={cn(
              "flex min-w-0 items-center justify-center gap-1.5 text-sm whitespace-nowrap text-ui-muted-foreground transition-colors hover:text-ui-foreground data-active:text-ui-foreground data-disabled:pointer-events-none data-disabled:opacity-50 touch:min-h-11 [&>svg]:size-4 [&>svg]:shrink-0",
              pill
                ? "ui-ring-inset h-8 shrink-0 rounded-md px-2.5 data-active:bg-ui-muted"
                : line
                ? "relative h-9 rounded-sm px-1 after:absolute after:inset-x-0 after:bottom-0 after:h-px after:bg-ui-foreground after:opacity-0 data-active:after:opacity-100"
                : "h-8 flex-auto rounded-md px-2 data-active:bg-ui-card touch:flex-col touch:gap-0.5 touch:py-1 touch:text-xs",
            )}
          >
            {tab.icon}
            <span className="truncate">{tab.label}</span>
          </TabsPrimitive.Tab>
        ))}
      </TabsPrimitive.List>
  );
  return (
    <TabsPrimitive.Root value={value} onValueChange={(v) => onValueChange(String(v))} className={className}>
      {end ? (
        <div className={cn("flex min-w-0 items-center gap-2", line && "hairline-b", headClassName)}>
          {list}
          <div className="flex shrink-0 items-center">{end}</div>
        </div>
      ) : (
        list
      )}
      {children}
    </TabsPrimitive.Root>
  );
}

export function TabPanel({ value, className, children }: { value: string; className?: string; children: ReactNode }) {
  return (
    <TabsPrimitive.Panel value={value} className={cn("rounded-md", className)}>
      {children}
    </TabsPrimitive.Panel>
  );
}
