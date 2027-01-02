"use client";

/** What stays on the PC after it was removed, and how to take that away too: behind the "i" of the sentence that says what goes. */
import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { copyText } from "@/lib/clipboard";
import { Explained, onWindows } from "./DeviceParts";
import { useDevices } from "./devices";

export function Leftover({ children }: { children: ReactNode }) {
  const t = useTranslations("devices.leftover");
  const { cleanup } = useDevices()!;
  const [copied, setCopied] = useState<boolean | null>(null);
  if (!cleanup) return <>{children}</>;
  return (
    <Explained
      of="leftover"
      wide
      more={
        onWindows() ? (
          <div className="mt-3">
            <p className="text-sm leading-relaxed text-pretty text-ui-muted-foreground">{t("here")}</p>
            <Button variant="secondary" size="sm" className="mt-3" onClick={() => void copyText(cleanup).then(setCopied)}>{t(copied ? "copied" : "copy")}</Button>
            <span role="status" className="sr-only">{copied ? t("copied") : null}</span>
            {copied === false ? <pre tabIndex={0} aria-label={t("copy")} className="mt-3 max-h-64 overflow-y-auto rounded-lg bg-ui-card p-4 font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">{cleanup}</pre> : null}
          </div>
        ) : <p className="mt-3 text-sm leading-relaxed text-pretty text-ui-muted-foreground">{t("elsewhere")}</p>
      }
    >
      {children}
    </Explained>
  );
}
