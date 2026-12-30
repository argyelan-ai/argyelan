/**
 * GitHub projects in the chat (ADR-124): the connected ones to choose from, what
 * "New chat" will begin with, and what can be done with a chat's own copy before
 * it is there. What a chat has stands in its state document (`ChatProject`).
 */
import { useSyncExternalStore } from "react";
import { call } from "./transport";

export interface ProjectBranch {
  name: string;
  /** The day of its newest change. */
  at: string | null;
}

export interface Project {
  id: string;
  name: string;
  public: boolean;
  /** The main branch: what is begun with. */
  main: string;
  /** Newest first; the main branch is always among them. */
  branches: ProjectBranch[];
}

export interface ProjectChoice {
  id: string;
  name: string;
  branch: string;
}

const text = (v: unknown): v is string => typeof v === "string" && v !== "";

function cleanProject(raw: unknown): Project[] {
  const p = (raw ?? {}) as Record<string, unknown>;
  if (!text(p.id) || !text(p.name) || !text(p.main)) return [];
  const branches = (Array.isArray(p.branches) ? p.branches : []).flatMap((b: { name?: unknown; at?: unknown } | null) => (text(b?.name) ? [{ name: b.name, at: text(b.at) ? b.at : null }] : []));
  const main = p.main;
  if (!branches.some((b) => b.name === main)) branches.push({ name: main, at: null });
  return [{ id: p.id, name: p.name, public: p.public !== false, main, branches }];
}

/** The connected GitHub projects. `Refused` 404: projects are switched off here; 503: GitHub never answered. */
export const listProjects = (signal?: AbortSignal): Promise<Project[]> =>
  call<{ projects?: unknown } | undefined>("/api/v1/chat-projects", { signal }).then((body) => (Array.isArray(body?.projects) ? body.projects : []).flatMap(cleanProject));

/** The newest branch, when it is newer than the main one. */
export function newerBranch(project: Project): ProjectBranch | null {
  const main = project.branches.find((b) => b.name === project.main);
  const newest = project.branches.reduce<ProjectBranch | null>((best, b) => (b.at && (!best?.at || Date.parse(b.at) > Date.parse(best.at)) ? b : best), null);
  return main?.at && newest?.at && newest.name !== main.name && Date.parse(newest.at) > Date.parse(main.at) ? newest : null;
}

// ── what "New chat" begins with ───────────────────────────────────────────

import { isLeaving } from "../leaveAccount";

const CHOICE = "mc.newChat.project";
const branchKey = (id: string) => `mc.projectBranch.${id}`;
const stored = (key: string): string | null => {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
};
const store = (key: string, value: string | null) => {
  if (isLeaving()) return;
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    /* memory only */
  }
};

let choice: ProjectChoice | null | undefined;
const listeners = new Set<() => void>();

export function projectChoice(): ProjectChoice | null {
  if (choice === undefined) {
    try {
      const v = JSON.parse(stored(CHOICE) ?? "null") as Partial<ProjectChoice> | null;
      choice = v && text(v.id) && text(v.name) && text(v.branch) ? { id: v.id, name: v.name, branch: v.branch } : null;
    } catch {
      choice = null;
    }
  }
  return choice;
}

/** `null`: without a project. */
export function chooseProject(next: ProjectChoice | null): void {
  choice = next;
  store(CHOICE, next && JSON.stringify(next));
  listeners.forEach((l) => l());
}

export const useProjectChoice = (): ProjectChoice | null =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    projectChoice,
    () => null,
  );

/** A project begins with the branch chosen for it last on this device, else its main one. */
export function branchFor(project: Project): string {
  const last = stored(branchKey(project.id));
  return project.branches.find((b) => b.name === last)?.name ?? project.main;
}
/** The main branch is what is begun with anyway: only another one is remembered. */
export const rememberBranch = (project: Project, branch: string): void => store(branchKey(project.id), branch === project.main ? null : branch);

// ── the chat's own copy ───────────────────────────────────────────────────

const base = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/project`;
/** Fetching talks to GitHub: longer than an ordinary call. */
const GITHUB_MS = 60_000;

/** Tries once more to fetch a project that could not be reached. */
export const fetchCopy = (chatId: string): Promise<unknown> => call(`${base(chatId)}/fetch`, { method: "POST" }, GITHUB_MS);

/** Another project, or none, while the chat has no copy yet. */
export const changeProject = (chatId: string, to: ProjectChoice | null): Promise<unknown> =>
  call(base(chatId), { method: "PUT", body: JSON.stringify({ project: to && { id: to.id, branch: to.branch } }) }, GITHUB_MS);
