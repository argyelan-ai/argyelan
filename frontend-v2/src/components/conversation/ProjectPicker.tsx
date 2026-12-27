"use client";

/**
 * What a chat works on: the connected GitHub projects, and the branch the copy
 * begins with. "New chat" shows it as two quiet buttons above the field
 * (`ProjectChoice`); the same list opens where a project could not be reached.
 * Where projects are switched off (the list answers 404) nothing of it is there.
 */
import { useCallback, useEffect, useState, type ReactElement, type ReactNode } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { IconCheck, IconChevronDown, IconFolder, IconGitBranch, IconMessage, IconPlus, IconSearch } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Skeleton } from "@/components/foundation/Indicators";
import { Input } from "@/components/foundation/Input";
import { Popover } from "@/components/foundation/Overlay";
import { branchFor, chooseProject, listProjects, newerBranch, rememberBranch, useProjectChoice, type Project, type ProjectChoice as Choice } from "@/lib/chatCore/project";
import { Refused } from "@/lib/chatCore/transport";
import { cn } from "@/lib/utils";
import { LineButton } from "./LineButton";
import { useDay } from "./projectWords";

const STROKE = 1.75;
/** From this many branches on they can be searched. */
const MANY = 7;

type List = { kind: "loading"; /** Asked for once more, by a tap. */ again?: boolean } | { kind: "ready"; projects: Project[] } | { kind: "failed" } | { kind: "none" };

function useProjects(): { list: List; again: () => void } {
  const [list, setList] = useState<List>({ kind: "loading" });
  const [tries, setTries] = useState(0);
  useEffect(() => {
    const stop = new AbortController();
    listProjects(stop.signal).then(
      (projects) => setList({ kind: "ready", projects }),
      (e) => !stop.signal.aborted && setList({ kind: e instanceof Refused && e.status === 404 ? "none" : "failed" }),
    );
    return () => stop.abort();
  }, [tries]);
  const again = useCallback(() => {
    setList({ kind: "loading", again: true });
    setTries((n) => n + 1);
  }, []);
  return { list, again };
}

function Row({ icon, title, sub, chosen, mono, onClick }: { icon: ReactNode; title: string; sub?: ReactNode; chosen: boolean; mono?: boolean; onClick: () => void }) {
  return (
    <button type="button" aria-pressed={chosen} onClick={onClick} className="flex min-h-12 w-full items-center gap-3 rounded-lg px-2 py-1.5 text-left hover:bg-ui-muted [&>svg]:size-5 [&>svg]:shrink-0 [&>svg]:text-ui-muted-foreground">
      {icon}
      <span className="min-w-0 flex-1">
        <span className={cn("block truncate text-sm", mono && "font-mono")} title={title}>{title}</span>
        {sub ? <span className="block truncate text-xs text-ui-muted-foreground">{sub}</span> : null}
      </span>
      {chosen ? <IconCheck aria-hidden stroke={STROKE} className="text-ui-foreground!" /> : null}
    </button>
  );
}

const Rows = ({ children }: { children: ReactNode }) => <div className="-mx-2 flex flex-col">{children}</div>;
const fits = (name: string, search: string) => name.toLowerCase().includes(search.trim().toLowerCase());

/** Which state of the project: its day alone on the main branch, another branch by its name. */
const standOf = (t: ReturnType<typeof useTranslations>, project: Project, branch: string, day: string | null): string =>
  branch !== project.main ? (day ? t("branchAt", { branch, day }) : branch) : day ? t("asOf", { day }) : t("mainBranch");

/** What the chip says: the branch's name; on the main branch only the day. */
const chipOf = (t: ReturnType<typeof useTranslations>, project: Project, branch: string, day: string | null): string =>
  branch !== project.main ? branch : (day ?? t("mainBranch"));

/** The list of projects, opened by `trigger`. */
export function ProjectPicker({ list, again, chosen, onPick, trigger }: { list: List; again: () => void; /** The id; `null` = without a project. */ chosen: string | null; onPick: (project: Project | null) => void; trigger: ReactElement }) {
  const t = useTranslations("conversation.project");
  const day = useDay();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const pick = (project: Project | null) => {
    setOpen(false);
    onPick(project);
  };
  const projects = list.kind === "ready" ? list.projects : [];
  const shown = projects.filter((p) => fits(p.name, search));
  const sub = (p: Project) => {
    const branch = branchFor(p);
    const at = day(p.branches.find((b) => b.name === branch)?.at ?? null);
    return [standOf(t, p, branch, at), p.public ? t("public") : null].filter(Boolean).join(" · ");
  };
  return (
    <Popover title={t("title")} open={open} onOpenChange={(next) => { setOpen(next); setSearch(""); }} trigger={trigger}>
      <div data-region="project-list" className="flex flex-col gap-2">
        {projects.length ? <Input icon={<IconSearch aria-hidden stroke={STROKE} />} aria-label={t("search")} placeholder={t("search")} value={search} onChange={(e) => setSearch(e.target.value)} /> : null}
        {list.kind === "loading" ? <div role="status" aria-label={t("loading")} className="flex flex-col gap-3 py-2"><Skeleton className="h-5 w-2/3" /><Skeleton className="h-5 w-1/2" /></div> : null}
        {list.kind === "failed" || list.kind === "none" ? (
          <p role="status" className="flex flex-col items-start text-sm text-ui-muted-foreground">{t("listFailed")}<LineButton className="-ml-2.5 touch:-ml-3" onClick={again}>{t("again")}</LineButton></p>
        ) : null}
        {list.kind === "ready" && !shown.length ? <p role="status" className="py-1 text-sm text-ui-muted-foreground">{t(projects.length ? "noneFits" : "noneYet")}</p> : null}
        {shown.length ? <Rows>{shown.map((p) => <Row key={p.id} icon={<IconFolder aria-hidden stroke={STROKE} />} title={p.name} sub={sub(p)} chosen={p.id === chosen} onClick={() => pick(p)} />)}</Rows> : null}
        <div aria-hidden className="hairline-t" />
        <Rows>
          <Row icon={<IconMessage aria-hidden stroke={STROKE} />} title={t("without")} chosen={chosen === null} onClick={() => pick(null)} />
          <Link href="/repos" className="flex min-h-12 items-center gap-3 rounded-lg px-2 py-1.5 text-sm hover:bg-ui-muted"><IconPlus aria-hidden className="size-5 text-ui-muted-foreground" stroke={STROKE} />{t("connect")}</Link>
        </Rows>
      </div>
    </Popover>
  );
}

function BranchPicker({ project, branch, onPick }: { project: Project; branch: string; onPick: (branch: string) => void }) {
  const t = useTranslations("conversation.project");
  const day = useDay();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const main = project.branches.filter((b) => b.name === project.main);
  const all = [...main, ...project.branches.filter((b) => b.name !== project.main)];
  const words = chipOf(t, project, branch, day(project.branches.find((b) => b.name === branch)?.at ?? null));
  const titleOf = (name: string) => (name === project.main ? t("mainBranch") : name);
  return (
    <Popover
      title={t("branchTitle")}
      open={open}
      onOpenChange={(next) => { setOpen(next); setSearch(""); }}
      trigger={
        <Button variant="outline" data-testid="branch-choice" aria-label={t("branchChange", { branch: words })} className="max-w-full min-w-0 shrink rounded-full">
          <IconGitBranch aria-hidden stroke={STROKE} />
          <span className="truncate">{words}</span>
          <IconChevronDown aria-hidden className="size-3.5" stroke={STROKE} />
        </Button>
      }
    >
      <div data-region="branch-list" className="flex flex-col gap-2">
        {all.length >= MANY ? <Input icon={<IconSearch aria-hidden stroke={STROKE} />} aria-label={t("branchSearch")} placeholder={t("branchSearch")} value={search} onChange={(e) => setSearch(e.target.value)} /> : null}
        <Rows>
          {all.filter((b) => fits(b.name, search) || fits(titleOf(b.name), search)).map((b) => {
            const when = day(b.at);
            return <Row key={b.name} icon={<IconGitBranch aria-hidden stroke={STROKE} />} title={titleOf(b.name)} sub={when ? t("asOf", { day: when }) : null} chosen={b.name === branch} onClick={() => { setOpen(false); onPick(b.name); }} />;
          })}
        </Rows>
      </div>
    </Popover>
  );
}

/** Above the field of a chat that is not made yet. */
export function ProjectChoice() {
  const t = useTranslations("conversation.project");
  const day = useDay();
  const { list, again } = useProjects();
  const choice = useProjectChoice();
  const project = list.kind === "ready" ? list.projects.find((p) => p.id === choice?.id) : undefined;
  const lost = list.kind === "ready" && !!choice && (!project || !project.branches.some((b) => b.name === choice.branch));
  // Projects off, or the project gone: nothing is begun with it unseen, or the server would refuse every new chat.
  const off = list.kind === "none" && !!choice;
  useEffect(() => {
    if (lost || off) chooseProject(null);
  }, [lost, off]);
  if (list.kind === "none" || (list.kind === "loading" && !list.again && !choice)) return null;
  const take = (p: Project, branch: string) => {
    rememberBranch(p, branch);
    chooseProject({ id: p.id, name: p.name, branch });
  };
  const newer = project && choice?.branch === project.main ? newerBranch(project) : null;
  const when = newer && day(newer.at);
  return (
    <div data-region="project-choice" className="mx-auto flex w-full max-w-[680px] flex-col gap-1 pb-1.5">
      {newer ? (
        <p className="flex flex-col items-start text-sm text-ui-muted-foreground md:flex-row md:items-center md:gap-1">
          <span className="min-w-0 wrap-anywhere">{t.rich("newer", { branch: newer.name, day: when ?? "", b: (words) => <span className="font-medium text-ui-foreground">{words}</span> })}</span>
          <LineButton className="max-md:-ml-2.5 max-md:touch:-ml-3" onClick={() => take(project!, newer.name)}>{t("takeNewer")}</LineButton>
        </p>
      ) : null}
      <div className="flex min-w-0 items-center gap-2">
        <ProjectPicker
          list={list}
          again={again}
          chosen={choice?.id ?? null}
          onPick={(p) => (p ? take(p, branchFor(p)) : chooseProject(null))}
          trigger={
            <Button variant="outline" data-testid="project-choice" aria-label={choice ? t("change", { name: choice.name }) : t("choose")} className={cn("max-w-full min-w-0 shrink rounded-full", !choice && "text-ui-muted-foreground")}>
              <IconFolder aria-hidden className="text-ui-muted-foreground" stroke={STROKE} />
              <span className="truncate">{choice?.name ?? t("without")}</span>
              <IconChevronDown aria-hidden className="size-3.5 text-ui-muted-foreground" stroke={STROKE} />
            </Button>
          }
        />
        {project && choice ? <BranchPicker project={project} branch={choice.branch} onPick={(b) => take(project, b)} /> : null}
      </div>
    </div>
  );
}

/** The same list where a project could not be reached; asked for only when it stands there. */
export function OtherProject({ current, onPick, trigger }: { current: string; onPick: (to: Choice | null) => void; trigger: ReactElement }) {
  const { list, again } = useProjects();
  const chosen = list.kind === "ready" ? (list.projects.find((p) => p.name === current)?.id ?? "") : "";
  return <ProjectPicker list={list} again={again} chosen={chosen} onPick={(p) => onPick(p && { id: p.id, name: p.name, branch: branchFor(p) })} trigger={trigger} />;
}
