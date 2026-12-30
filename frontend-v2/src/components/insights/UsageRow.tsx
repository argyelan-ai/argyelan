import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";

/** Two number columns on one right edge, the same in both lists. */
const COLS = "grid grid-cols-[minmax(0,1fr)_4rem_4.5rem] items-center gap-2";

/** The list's heading with the two column names. The tokens of both lists are the written ones, so the column says so. */
export function UsageHead({ id, title, columns = true }: { id: string; title: string; /** false: no line below fills them. */ columns?: boolean }) {
  const t = useTranslations("insights");
  return (
    <div className="grid grid-cols-[minmax(0,1fr)_auto_4.5rem] items-baseline gap-2 text-xs" style={{ color: C.textMuted }}>
      <h2 id={id} className="text-base font-semibold" style={{ color: C.textPrimary }}>{title}</h2>
      {columns && <span className="text-right">{t("split.answerTokens")}</span>}
      {columns && <span className="text-right first-letter:uppercase">{t("hero.list")}</span>}
    </div>
  );
}

/**
 * One line of the two lists on Insights: name, tokens, list price. What does
 * not fit the columns (paid money, "not measured") takes both of them.
 */
export function UsageRow({
  name,
  note,
  tokens,
  price,
  noPrice,
  wide,
  testId,
}: {
  name: ReactNode;
  /** A second line: a source that went quiet, or the price of one kind. */
  note?: ReactNode;
  tokens?: string;
  price?: string;
  /** `price` is the word for "none": it steps back. */
  noPrice?: boolean;
  wide?: string;
  testId?: string;
}) {
  return (
    <div className={`${COLS} min-h-11 text-sm tabular-nums`} data-testid={testId}>
      <div className="min-w-0 py-2" style={{ color: C.textPrimary }}>
        {name}
        {note}
      </div>
      {wide !== undefined ? (
        <span className="col-span-2 text-right" style={{ color: C.textSecondary }}>{wide}</span>
      ) : (
        <>
          <span className="text-right" style={{ color: C.textMuted }}>{tokens}</span>
          <span className="text-right" style={{ color: noPrice ? C.textMuted : C.textPrimary }}>{price}</span>
        </>
      )}
    </div>
  );
}

export const rowLine = { borderBottom: `1px solid ${C.borderSubtle}` } as const;
