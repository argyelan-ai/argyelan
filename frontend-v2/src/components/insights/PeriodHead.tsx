"use client";

/**
 * Insights → the line that says which days the numbers belong to: "This week",
 * or the picked day or week with the way back beside it. While something is
 * picked the line stays at the top on scrolling, because on the phone the map
 * and the lists lie far below it; once the big number has left the screen, the
 * line carries it. The way back stands at the right end, so it never moves with
 * the length of the date. The height is the same in every state: nothing moves.
 */

import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { useTranslations } from "next-intl";
import { Undo2 } from "lucide-react";
import { C } from "@/lib/colors";

export function PeriodHead({
  name,
  value,
  number,
  info,
  onBack,
}: {
  /** The picked day or week; null: this week. */
  name: string | null;
  /** The number of the period, said to a screen reader and shown when the big one is out of sight. */
  value: string;
  /** Where the big number stands. */
  number: RefObject<HTMLElement | null>;
  info: ReactNode;
  onBack: () => void;
}) {
  const t = useTranslations("insights.hero");
  const heading = useRef<HTMLHeadingElement>(null);
  const said = useSaid(name ?? t("week"), value);
  const passed = usePassed(number, name !== null);

  return (
    <div
      className={`flex items-center ${name ? "sticky z-10 -mx-4 px-4 md:mx-0 md:px-0 -top-8 md:-top-6" : ""}`}
      style={name ? { background: C.bgDeep, borderBottom: `1px solid ${passed ? C.border : "transparent"}`, marginBottom: -1 } : undefined}
      data-testid="period-head"
    >
      <h2 ref={heading} tabIndex={-1} id="hero-heading" className="truncate text-sm" style={{ color: name ? C.textPrimary : C.textMuted }}>{name ?? t("week")}</h2>
      {info}
      {name && passed && <span className="text-sm tabular-nums whitespace-nowrap" style={{ color: C.textSecondary }} aria-hidden>{value}</span>}
      {name && (
        <button
          type="button"
          onClick={() => {
            // The button goes away with the pick: the focus stays on this line.
            heading.current?.focus({ preventScroll: true });
            onBack();
          }}
          className="ml-auto flex min-h-11 shrink-0 items-center gap-2 pl-2 text-sm cursor-pointer"
          style={{ color: C.textSecondary }}
        >
          <Undo2 size={16} aria-hidden />
          {t("week")}
        </button>
      )}
      <span className="sr-only" aria-live="polite">{said}</span>
    </div>
  );
}

/** The line for a screen reader: said when the period changes, also back to this week, not on arriving and not when a number grows. */
function useSaid(name: string, value: string): string {
  const [said, setSaid] = useState({ name, text: "" });
  if (said.name !== name) setSaid({ name, text: `${name}: ${value}` });
  return said.text;
}

/** Whether the element has left the screen at the top. */
function usePassed(ref: RefObject<HTMLElement | null>, active: boolean): boolean {
  const [passed, setPassed] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!active || !el || typeof IntersectionObserver === "undefined") return;
    // The bar of the phone and this line itself cover the top.
    const top = window.matchMedia("(min-width: 768px)").matches ? 48 : 112;
    const seen = new IntersectionObserver(([e]) => setPassed(!e.isIntersecting && e.boundingClientRect.top < window.innerHeight / 2), { rootMargin: `-${top}px 0px 0px` });
    seen.observe(el);
    return () => {
      seen.disconnect();
      setPassed(false);
    };
  }, [ref, active]);
  return passed;
}
