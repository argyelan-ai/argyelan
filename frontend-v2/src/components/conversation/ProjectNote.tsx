"use client";

/**
 * A chat that works on a GitHub project, in its thread: where its copy comes
 * from, and what it says while there is none. All of it is read from the state
 * document; a button only asks, and what became of it comes back with the state.
 */
import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconCopy } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { Spinner } from "@/components/foundation/Indicators";
import { changeProject, fetchCopy, type ProjectChoice } from "@/lib/chatCore/project";
import type { ChatProject } from "@/lib/chatCore/types";
import { cn } from "@/lib/utils";
import { OtherProject } from "./ProjectPicker";
import { useDay } from "./projectWords";

const STROKE = 1.75;

const LIMITS = ["size", "file", "files", "depth", "path"];

/** Bytes the way a person reads them. */
const bytes = (n: number) => (n >= 1048576 ? `${Math.round(n / 1048576)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

const Name = (words: ReactNode) => <span className="font-medium text-ui-foreground">{words}</span>;

/** Asks the server once; `failed` until the next try. */
function useAsk(): { asking: boolean; failed: boolean; ask: (what: () => Promise<unknown>) => void } {
  const [state, setState] = useState<"idle" | "asking" | "failed">("idle");
  return {
    asking: state === "asking",
    failed: state === "failed",
    ask: (what) => {
      setState("asking");
      what().then(() => setState("idle"), () => setState("failed"));
    },
  };
}

export function ProjectNote({ chatId, project, waiting, mayWrite }: { chatId: string; project: ChatProject; /** Something was sent and waits for the copy. */ waiting: boolean; mayWrite: boolean }) {
  const t = useTranslations("conversation.project");
  const day = useDay();
  const { asking, failed, ask } = useAsk();
  // Another project, or none, once there was a copy: the computer is made anew, so it is asked first.
  const [sure, setSure] = useState<{ to: ProjectChoice | null } | null>(null);
  const { name, branch, copy } = project;
  // The main branch is what one expects: only another one is named.
  const named = branch !== project.main;
  const at = day(project.at);
  const values = { name, branch, day: at ?? "", b: Name };
  if (copy === "unreachable") {
    const why = project.why;
    const tooBig = why === "project_too_big";
    const gone = why === "project_disconnected";
    // A copy was made once: what is installed there goes with a new computer.
    const worked = project.at !== null;
    const what = project.tooBig?.what ?? "";
    const most = project.tooBig ? (what === "size" || what === "file" ? bytes(project.tooBig.most) : String(project.tooBig.most)) : "";
    const title = tooBig ? t("tooBig", { name }) : gone ? t("disconnected", { name }) : why === "copy_failed" ? t("copyFailed", { name }) : t("unreachable", { name });
    return (
      <section data-region="project-unreachable" className="flex flex-col gap-3 rounded-lg hairline bg-ui-card p-4">
        <div role="status" className="flex flex-col gap-1 text-sm">
          <h3 className="font-medium wrap-anywhere">{title}</h3>
          {tooBig ? <p className="text-ui-muted-foreground">{t(LIMITS.includes(what) ? `tooBig_${what}` : "tooBig_other", { most })}</p> : null}
          {/* What was sent says on its own line that it waits. */}
          {waiting || tooBig ? null : <p className="text-ui-muted-foreground">{t("unreachableHint")}</p>}
          {failed ? <p className="text-ui-warn">{t("stillNot")}</p> : null}
        </div>
        {mayWrite ? (
          <div className="flex flex-wrap gap-2">
            {/* Trying again cannot make a project smaller. */}
            {tooBig ? null : <Button variant="primary" disabled={asking} onClick={() => ask(() => fetchCopy(chatId))}>{asking ? <Spinner className="text-ui-primary-foreground" /> : null}{t("again")}</Button>}
            <OtherProject current={name} onPick={(to: ProjectChoice | null) => (worked ? setSure({ to }) : ask(() => changeProject(chatId, to)))} trigger={<Button variant={tooBig ? "primary" : "ghost"} disabled={asking}>{t("other")}</Button>} />
            {tooBig ? <Button variant="ghost" disabled={asking} onClick={() => (worked ? setSure({ to: null }) : ask(() => changeProject(chatId, null)))}>{t("without")}</Button> : null}
          </div>
        ) : null}
        <ConfirmDialog open={!!sure} danger={false} title={t("freshTitle")} body={t("fresh")} confirmLabel={t("freshYes")} onCancel={() => setSure(null)} onConfirm={() => { const to = sure?.to ?? null; setSure(null); ask(() => changeProject(chatId, to)); }} />
      </section>
    );
  }
  return (
    <div role="status" data-region="project-note" data-copy={copy} className={cn("flex items-start gap-2 text-sm text-ui-muted-foreground", !waiting && "justify-center")}>
      <span className="flex h-5 shrink-0 items-center">{copy === "fetching" ? <Spinner /> : <IconCopy aria-hidden className="size-4" stroke={STROKE} />}</span>
      <p className="min-w-0 wrap-anywhere">{copy === "fetching" ? t.rich("fetching", values) : t.rich(`own${named ? "Branch" : ""}${at ? "" : "NoDay"}`, values)}</p>
    </div>
  );
}
