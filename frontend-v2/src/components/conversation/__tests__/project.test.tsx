/**
 * A chat on a GitHub project, part one: what a new chat begins with, where the
 * copy comes from, and what the chat says while there is none. The view shows
 * only what the state document says; the buttons ask the server.
 */
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json"; // lang-de-ok: the catalog
import en from "../../../../messages/en.json";
import { FakeServer, answer, said, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import { cleanState } from "@/lib/chatCore/clean";
import { chooseProject, projectChoice, type Project } from "@/lib/chatCore/project";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace, ChatProject } from "@/lib/chatCore/types";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");
const { ComputerPage, InProject } = await import("../ComputerPage");

const w = en.conversation.project;
const PROJECTS: Project[] = [
  { id: "p1", name: "website", public: false, main: "main", branches: [{ name: "redesign", at: "2026-12-12T09:00:00Z" }, { name: "main", at: "2026-07-03T09:00:00Z" }] },
  { id: "p2", name: "newsletter", public: false, main: "main", branches: [{ name: "main", at: "2026-12-20T09:00:00Z" }] },
];
const own = (more: Partial<ChatProject> = {}): ChatProject => ({ name: "website", public: false, branch: "main", main: "main", at: "2026-07-03T09:00:00Z", copy: "ready", waits: null, why: null, tooBig: null, ...more });
const placeOf = (more: Partial<ChatPlace> = {}): ChatPlace => ({ state: "on", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null, ...more });

let seen: { path: string; method: string; body: string | null }[];
let list: () => { status: number; body: unknown };
let action: () => { status: number; body: unknown };
beforeEach(() => {
  // Days read "3 July" only within their year: the clock stands still at the end of it.
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-27T12:00:00Z") });
  window.localStorage.clear();
  chooseProject(null);
  server = new FakeServer();
  transport = server.transport();
  seen = [];
  list = () => ({ status: 200, body: { projects: PROJECTS } });
  action = () => ({ status: 202, body: {} });
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = new URL(url, "http://local").pathname;
    seen.push({ path, method: init.method ?? "GET", body: (init.body as string) ?? null });
    const { status, body } = path === "/api/v1/chat-projects" ? list() : action();
    return new Response(JSON.stringify(body), { status });
  }));
});
afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.unstubAllGlobals();
});

const settle = () => act(() => new Promise<void>((r) => setTimeout(r, 30)));
const show = async (props: object = {}, onOpenChat = vi.fn()) => {
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ConversationView chatId="c" onOpenChat={onOpenChat} {...props} />
    </NextIntlClientProvider>,
  );
  await settle();
  return onOpenChat;
};
const draft = () => show({ draft: { transport: () => transport } });
const done = (project: ChatProject | null) => {
  server.write("m", said("Make it faster", "m"), { turn: "t" });
  server.write("turn", turn("ended"), { turn: "t" });
  server.write("a", answer("Done."), { turn: "t" });
  server.state = state(1, project ? { project } : {});
};
const region = (name: string) => document.querySelector<HTMLElement>(`[data-region="${name}"]`);
const press = async (name: string) => {
  await userEvent.click(screen.getByRole("button", { name }));
  await settle();
};
const ID = "11111111-1111-4111-8111-111111111111";
const waiting = { messageId: ID, state: "starting" as const, origin: "operator" as const, record: "mc" as const, text: "Check it" };

describe("new chat", () => {
  it("begins without a project and offers the connected ones; the main branch is proposed, a newer one only named", async () => {
    await draft();
    await press(w.choose);
    const rows = within(region("project-list")!);
    expect(region("project-list")).not.toHaveTextContent("main");
    expect(rows.getByRole("button", { name: /^No project/ })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(rows.getByRole("button", { name: /^website/ }));
    await settle();
    expect(projectChoice()).toEqual({ id: "p1", name: "website", branch: "main" });
    expect(region("project-choice")).toHaveTextContent("Newer: redesign, 12 December.");
    // The main branch is never named, only its day.
    expect(region("project-choice")).not.toHaveTextContent("main");
    expect(screen.getByRole("button", { name: "3 July, change" })).toBeInTheDocument();
    await press(w.takeNewer);
    expect(projectChoice()?.branch).toBe("redesign");
    expect(screen.getByRole("button", { name: "redesign, change" })).toBeInTheDocument();
    expect(screen.queryByText(w.takeNewer)).toBeNull();
  });

  it("the chips say little: the state's name, on the main branch only the day; the day otherwise only in the list", async () => {
    await draft();
    await press(w.choose);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^website/ }));
    await settle();
    const chip = screen.getByTestId("branch-choice");
    expect(chip).toHaveTextContent(/^3 July$/);
    expect(chip.className).not.toMatch(/font-mono/);
    await press("3 July, change");
    await userEvent.click(within(region("branch-list")!).getAllByRole("button")[1]);
    await settle();
    expect(screen.getByTestId("branch-choice")).toHaveTextContent(/^redesign$/);
    await press("redesign, change");
    expect(region("branch-list")).toHaveTextContent("As of 12 December");
    expect(within(region("branch-list")!).getAllByRole("button")[1].querySelector(".font-mono")).toBeNull();
  });

  it("a branch can be chosen from the list of states, the main one first", async () => {
    await draft();
    await press(w.choose);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^website/ }));
    await settle();
    await press("3 July, change");
    const rows = within(region("branch-list")!).getAllByRole("button");
    expect(rows[0]).toHaveTextContent(w.mainBranch);
    expect(rows[1]).toHaveTextContent("redesign");
    await userEvent.click(rows[1]);
    await settle();
    expect(projectChoice()?.branch).toBe("redesign");
  });

  it("what is chosen stays for the next new chat on this device, and 'no project' takes it back", async () => {
    await draft();
    await press(w.choose);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^newsletter/ }));
    await settle();
    cleanup();
    await draft();
    expect(screen.getByRole("button", { name: "Project newsletter, change" })).toBeInTheDocument();
    await press("Project newsletter, change");
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^No project/ }));
    await settle();
    expect(projectChoice()).toBeNull();
  });

  it("the search narrows the list", async () => {
    await draft();
    await press(w.choose);
    await userEvent.type(screen.getByRole("textbox", { name: w.search }), "NEWS");
    const rows = within(region("project-list")!);
    expect(rows.queryByRole("button", { name: /^website/ })).toBeNull();
    expect(rows.getByRole("button", { name: /^newsletter/ })).toBeInTheDocument();
  });

  it("says nothing where projects are switched off (the list answers 404), and lets go of a choice made earlier", async () => {
    list = () => ({ status: 404, body: {} });
    chooseProject({ id: "p1", name: "website", branch: "main" });
    await draft();
    expect(region("project-choice")).toBeNull();
    // Else every new chat would ask for a project the server does not know about.
    expect(projectChoice()).toBeNull();
  });

  it("drops a project that is not connected any more, or whose branch is gone", async () => {
    chooseProject({ id: "gone", name: "old", branch: "main" });
    await draft();
    expect(projectChoice()).toBeNull();
    cleanup();
    chooseProject({ id: "p1", name: "website", branch: "deleted" });
    await draft();
    expect(projectChoice()).toBeNull();
  });

  it("a list that cannot be read says so and can be asked for again; a chat without a project stays possible", async () => {
    list = () => ({ status: 503, body: {} });
    await draft();
    await press(w.choose);
    expect(region("project-list")).toHaveTextContent(w.listFailed);
    expect(within(region("project-list")!).getByRole("button", { name: w.without })).toBeInTheDocument();
    list = () => ({ status: 200, body: { projects: PROJECTS } });
    await press(w.again);
    expect(within(region("project-list")!).getByRole("button", { name: /^website/ })).toBeInTheDocument();
  });

  it("is not offered in a chat that exists, nor once something was said", async () => {
    done(null);
    await show();
    expect(region("project-choice")).toBeNull();
    cleanup();
    server = new FakeServer();
    transport = server.transport();
    await draft();
    expect(region("project-choice")).not.toBeNull();
  });
});

describe("the copy", () => {
  it("a chat without a project has no line, no name in its head and nothing else", async () => {
    done(null);
    await show();
    expect(region("project-name")).toBeNull();
    expect(region("project-note")).toBeNull();
    expect(region("project-unreachable")).toBeNull();
  });

  it("names the project in the head and the copy's day under the first message", async () => {
    done(own());
    await show();
    expect(region("project-name")).toHaveTextContent("website");
    const note = region("project-note")!;
    expect(note).toHaveTextContent(/^Own copy of website, as of 3 July( 2026)?\.$/);
    expect(document.querySelector('[data-message="m"]')!.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(note.compareDocumentPosition(screen.getByText("Done.")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("names the branch only when it is not the main one", async () => {
    done(own({ branch: "redesign" }));
    await show();
    expect(region("project-note")).toHaveTextContent(/^Own copy of website, branch redesign, as of 3 July/);
  });

  it("without a day, or with the main branch not known, it is still said", async () => {
    done(own({ at: null, main: null }));
    await show();
    expect(region("project-note")).toHaveTextContent(/^Own copy of website, branch main\.$/);
  });

  it("while it is fetched: says so, and what was sent waits and can be taken back", async () => {
    const retract = vi.fn(async () => undefined);
    transport = server.transport({ retract });
    server.state = state(1, { project: own({ copy: "fetching", at: null }), queue: [waiting] });
    await show();
    expect(region("project-note")).toHaveAttribute("data-copy", "fetching");
    expect(region("project-note")).toHaveTextContent("Getting a copy of website …");
    expect(screen.getByText("Check it")).toBeInTheDocument();
    expect(screen.getByText(en.conversation.message.forProject)).toBeInTheDocument();
    await press(en.conversation.message.takeBack);
    expect(retract).toHaveBeenCalledWith(ID);
  });

  it("an empty chat that is fetching its copy says it, alone", async () => {
    server.state = state(1, { project: own({ copy: "fetching", at: null }) });
    await show();
    expect(region("project-note")).toHaveTextContent("Getting a copy of website …");
  });

  it.each([
    ["disk", "Not enough disk space on the computer Argyelan runs on. The copy comes as soon as there is room."],
    ["disk_unknown", "The free disk space cannot be read, so the copy waits."],
  ] as const)("while the copy waits for disk (%s): says why, no fetching text, no spinner, warn colour", async (waits, text) => {
    server.state = state(1, { project: own({ copy: "fetching", at: null, waits }) });
    await show();
    const note = region("project-note")!;
    expect(note).toHaveTextContent(text);
    expect(note).not.toHaveTextContent("Getting a copy");
    expect(note.querySelector(".ui-spin")).toBeNull();
    expect(note.className).toContain("text-ui-warn");
  });

  it("does not say the place disk line again while the project waits for the same reason", async () => {
    server.state = state(1, { place: placeOf({ state: "off", waiting: 1, full: false, working: 1, disk: "low" }), project: own({ copy: "fetching", at: null, waits: "disk" }) });
    await show();
    expect(region("project-note")).toHaveTextContent("Not enough disk space on the computer Argyelan runs on. The copy comes as soon as there is room.");
    expect(region("place")).toBeNull();
    act(() => server.say(state(2, { place: placeOf({ state: "off", waiting: 1, full: false, working: 1, disk: "unknown" }), project: own({ copy: "fetching", at: null, waits: "disk_unknown" }) })));
    await settle();
    expect(region("project-note")).toHaveTextContent("The free disk space cannot be read, so the copy waits.");
    expect(region("place")).toBeNull();
    act(() => server.say(state(3, { place: placeOf({ state: "off", waiting: 1, full: false, working: 1, disk: "low" }), project: own({ copy: "fetching", at: null, waits: "disk_unknown" }) })));
    await settle();
    expect(region("place")).toHaveTextContent(en.conversation.place.disk);
    expect(region("project-note")).toHaveTextContent("The free disk space cannot be read, so the copy waits.");
  });

  it.each([6, 1000])("further into a chat the reason stands by the message field, where it is read (page of %i)", async (pageSize) => {
    server.pageSize = pageSize;
    for (let i = 0; i < 20; i++) {
      server.write(`m${i}`, said(`Question ${i}`, `m${i}`), { turn: `t${i}` });
      server.write(`turn${i}`, turn("ended"), { turn: `t${i}` });
      server.write(`a${i}`, answer(`Answer ${i}`), { turn: `t${i}` });
    }
    server.state = state(1, { place: placeOf({ state: "off", waiting: 1, disk: "low" }), project: own({ copy: "fetching", at: null, waits: "disk" }), queue: [waiting] });
    await show();
    expect(region("place")).toHaveTextContent(en.conversation.place.disk);
  });

  it("the reason goes when there is room again: fetching, then ready", async () => {
    server.state = state(1, { project: own({ copy: "fetching", at: null, waits: "disk" }), queue: [waiting] });
    await show();
    expect(region("project-note")).toHaveTextContent(w.waitsDisk);
    act(() => server.say(state(2, { project: own({ copy: "fetching", at: null }), queue: [waiting] })));
    await settle();
    expect(region("project-note")).toHaveTextContent("Getting a copy of website …");
    expect(region("project-note")).not.toHaveTextContent(w.waitsDisk);
    act(() => server.say(state(3, { project: own(), queue: [waiting] })));
    await settle();
    expect(region("project-note")).toHaveAttribute("data-copy", "ready");
    expect(region("project-note")).not.toHaveTextContent(w.waitsDisk);
  });

  it("what else the computer has to say is said, also while the project waits", async () => {
    server.state = state(1, { place: placeOf({ state: "failed", waiting: 1 }), project: own({ copy: "fetching", at: null, waits: "disk" }) });
    await show();
    expect(region("place")).toHaveTextContent(en.conversation.place.failedKept);
  });

  it("one message lost and another still waiting: it can still be stopped", async () => {
    server.state = state(1, {
      working: "unknown", canStop: "unknown", turn: { status: "unknown" },
      project: own({ copy: "fetching", at: null, waits: "disk" }),
      queue: [{ ...waiting, state: "lost", reason: "cancelled" }, { ...waiting, messageId: "22222222-2222-4222-8222-222222222222", text: "And this" }],
    });
    await show();
    expect(screen.getByRole("button", { name: en.conversation.composer.stop })).toBeInTheDocument();
  });

  it("after stopping the only waiting message, nothing claims it was heard and nothing keeps stopping", async () => {
    const cancel = vi.fn(async () => ({ withdrawn: [], kept: [] }));
    transport = server.transport({ cancel });
    server.state = state(1, {
      working: "unknown", canStop: "unknown", turn: { status: "unknown" },
      project: own({ copy: "fetching", at: null, waits: "disk" }), queue: [waiting],
    });
    await show();
    await press(en.conversation.composer.stop);
    expect(cancel).toHaveBeenCalled();
    act(() => server.say(state(2, {
      working: "unknown", canStop: "unknown", turn: { status: "unknown" },
      project: own({ copy: "fetching", at: null, waits: "disk" }),
      queue: [{ ...waiting, state: "lost", reason: "cancelled" }],
    })));
    await settle();
    expect(document.body).not.toHaveTextContent(en.conversation.composer.unheard);
    expect(document.querySelector("[data-composer] .ui-spin")).toBeNull();
    expect(screen.getByRole("button", { name: en.conversation.composer.send })).toBeInTheDocument();
  });

  it("once the copy is there the line says so and what waited is no longer 'waiting'", async () => {
    server.state = state(1, { project: own({ copy: "fetching" }), queue: [waiting] });
    await show();
    expect(screen.getByText(en.conversation.message.forProject)).toBeInTheDocument();
    act(() => server.say(state(2, { project: own(), queue: [waiting] })));
    await settle();
    expect(screen.queryByText(en.conversation.message.forProject)).toBeNull();
    expect(region("project-note")).toHaveAttribute("data-copy", "ready");
  });

  it("out of reach: it is said plainly, the message stays, and one can try again or take another project", async () => {
    server.state = state(1, { project: own({ copy: "unreachable" }), queue: [waiting] });
    await show();
    expect(screen.getByText("Check it")).toBeInTheDocument();
    expect(screen.getByText(en.conversation.message.forProject)).toBeInTheDocument();
    expect(region("project-unreachable")).toHaveTextContent("website can't be reached");
    // The message's own line says that it waits: the card does not say it again.
    expect(region("project-unreachable")).not.toHaveTextContent(w.unreachableHint);
    await press(w.again);
    expect(seen.at(-1)).toMatchObject({ path: "/api/v1/chat-record/chats/c/project/fetch", method: "POST" });
    await press(w.other);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^newsletter/ }));
    await settle();
    expect(seen.at(-1)).toMatchObject({ path: "/api/v1/chat-record/chats/c/project", method: "PUT", body: JSON.stringify({ project: { id: "p2", branch: "main" } }) });
  });

  it("out of reach, and no message yet: the chat does not begin without it, and says so", async () => {
    server.state = state(1, { project: own({ copy: "unreachable" }) });
    await show();
    expect(region("project-unreachable")).toHaveTextContent(w.unreachableHint);
  });

  it("each reason has its own line", async () => {
    for (const [why, line] of [["github_unreachable", "website can't be reached"], ["project_disconnected", "website is no longer connected"], ["copy_failed", "The copy of website didn't work"], ["something_new", "website can't be reached"]] as const) {
      server.state = state(1, { project: own({ copy: "unreachable", why, at: null }) });
      await show();
      expect(region("project-unreachable")).toHaveTextContent(line);
      cleanup();
    }
  });

  it("too big: says which limit, offers no 'try again', and 'no project' acts at once", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", why: "project_too_big", tooBig: { what: "size", most: 524288000 }, at: null }) });
    await show();
    expect(region("project-unreachable")).toHaveTextContent("website is too bigOver 500 MB in total.");
    expect(screen.queryByRole("button", { name: w.again })).toBeNull();
    await press(w.without);
    expect(seen.at(-1)).toMatchObject({ method: "PUT", body: JSON.stringify({ project: null }) });
  });

  it("'no project' acts at once, whenever the copy was made, and nothing is asked first", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", why: "project_too_big", tooBig: { what: "files", most: 100000 } }) });
    await show();
    expect(region("project-unreachable")).toHaveTextContent("More than 100000 files and folders.");
    await press(w.without);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(seen.at(-1)).toMatchObject({ method: "PUT", body: JSON.stringify({ project: null }) });
  });

  it("another project acts at once too: the computer is not made anew", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", why: "project_too_big", tooBig: { what: "size", most: 524288000 } }) });
    await show();
    await press(w.other);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^newsletter/ }));
    await settle();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(seen.at(-1)).toMatchObject({ method: "PUT", body: JSON.stringify({ project: { id: "p2", branch: "main" } }) });
  });

  it("after 'no project': the waiting message goes on, the card, the name in the head and the copy line are gone", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", why: "project_too_big", tooBig: { what: "size", most: 524288000 } }), queue: [waiting] });
    await show();
    expect(region("project-name")).toHaveTextContent("website");
    expect(screen.getByText(en.conversation.message.forProject)).toBeInTheDocument();
    await press(w.without);
    // The server takes the project away and hands the message on; the state says so.
    act(() => server.say(state(2, { project: undefined, queue: [] })));
    await settle();
    expect(region("project-unreachable")).toBeNull();
    expect(region("project-name")).toBeNull();
    expect(region("project-note")).toBeNull();
    expect(screen.queryByText(en.conversation.message.forProject)).toBeNull();
  });

  it("disconnected: only 'try again' and 'another project'", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", why: "project_disconnected" }) });
    await show();
    for (const name of [w.again, w.other]) expect(screen.getByRole("button", { name })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: w.without })).toBeNull();
  });

  it("another project can also be none after all", async () => {
    server.state = state(1, { project: own({ copy: "unreachable", at: null }) });
    await show();
    await press(w.other);
    await userEvent.click(within(region("project-list")!).getByRole("button", { name: /^No project/ }));
    await settle();
    expect(seen.at(-1)).toMatchObject({ method: "PUT", body: JSON.stringify({ project: null }) });
  });

  it("a try that fails says so, and the buttons stay", async () => {
    action = () => ({ status: 409, body: { detail: { reason: "agent_busy" } } });
    server.state = state(1, { project: own({ copy: "unreachable" }) });
    await show();
    await press(w.again);
    expect(region("project-unreachable")).toHaveTextContent(w.stillNot);
    expect(screen.getByRole("button", { name: w.again })).toBeEnabled();
  });

  it("is only looked at by somebody who may not write: no buttons", async () => {
    server.state = state(1, { project: own({ copy: "unreachable" }), canSend: false });
    await show();
    expect(region("project-unreachable")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: w.again })).toBeNull();
    expect(screen.queryByRole("button", { name: w.other })).toBeNull();
  });

  it("the GitHub switch is not offered in a chat with a project, and stays in one without", async () => {
    const place = { state: "new", github: false, installing: null } as never;
    const page = (inProject: boolean) => (
      <NextIntlClientProvider locale="en" messages={en}>
        <InProject.Provider value={inProject}><ComputerPage chatId="c" place={place} isAdmin /></InProject.Provider>
      </NextIntlClientProvider>
    );
    const view = render(page(true));
    expect(screen.queryByRole("switch", { name: en.conversation.computer.github })).toBeNull();
    view.rerender(page(false));
    expect(screen.getByRole("switch", { name: en.conversation.computer.github })).toBeInTheDocument();
  });
});

describe("words", () => {
  // The test setup answers every language from the English catalog: the German
  // one is held to the same keys and the same blanks, and the pictures show it.
  const holes = (text: string) => [...text.matchAll(/\{(\w+)[,}]|<(\w+)>/g)].map((m) => m[1] ?? m[2]).sort();
  const flat = (o: Record<string, unknown>, at = ""): [string, string][] => Object.entries(o).flatMap(([k, v]) => (typeof v === "string" ? [[`${at}${k}`, v] as [string, string]] : flat(v as Record<string, unknown>, `${at}${k}.`)));

  it("German has every word English has, with the same blanks", () => {
    const german = new Map(flat(de.conversation.project as never));
    for (const [key, text] of flat(w as never)) {
      expect(german.has(key), key).toBe(true);
      expect(holes(german.get(key)!), key).toEqual(holes(text));
    }
    expect(de.conversation.message.forProject).toBeTruthy();
    expect(de.conversation.project.waitsDisk).toBe("Zu wenig Platz auf dem Rechner, auf dem Argyelan läuft. Die Kopie kommt, sobald wieder Platz ist."); // lang-de-ok: exact German wording
    expect(de.conversation.project.waitsDiskUnknown).toBe("Der freie Platz lässt sich nicht lesen, darum wartet die Kopie."); // lang-de-ok: exact German wording
  });
});

describe("what the state document says", () => {
  const doc = (project: unknown) => cleanState({ rev: 1, working: "no", project });

  it("is nothing when there is no project, or a word it does not know", () => {
    expect(doc(undefined)?.project).toBeNull();
    expect(doc(null)?.project).toBeNull();
    expect(doc({ name: "w", branch: "main", copy: "somehow" })?.project).toBeNull();
    expect(doc({ name: "", branch: "main", copy: "ready" })?.project).toBeNull();
    expect(doc({ name: "w", copy: "ready" })?.project).toBeNull();
  });

  it("reads the disk wait while fetching, and an older server without it says nothing", () => {
    const fetching = (more: object = {}) => doc({ name: "w", branch: "main", copy: "fetching", ...more })?.project;
    expect(fetching()?.waits).toBeNull();
    expect(fetching({ waits: "disk" })?.waits).toBe("disk");
    expect(fetching({ waits: "disk_unknown" })?.waits).toBe("disk_unknown");
    expect(fetching({ waits: "elsewhere" })?.waits).toBeNull();
    expect(doc({ name: "w", branch: "main", copy: "ready", waits: "disk" })?.project?.waits).toBeNull();
  });

  it("reads why there is no copy, and the limit it went over; only without a copy", () => {
    const d = (more: object) => doc({ name: "w", branch: "main", copy: "unreachable", ...more })?.project;
    expect(d({ why: "project_too_big", tooBig: { what: "depth", most: 40 } })).toMatchObject({ why: "project_too_big", tooBig: { what: "depth", most: 40 } });
    expect(d({})).toMatchObject({ why: null, tooBig: null });
    expect(doc({ name: "w", branch: "main", copy: "ready", why: "copy_failed" })?.project).toMatchObject({ why: null, tooBig: null });
  });

  it("reads the three copies, and takes an unsaid 'public' as public", () => {
    for (const copy of ["fetching", "ready", "unreachable"]) expect(doc({ name: "w", branch: "main", copy })?.project).toMatchObject({ name: "w", branch: "main", copy, public: true, main: null, at: null });
    expect(doc({ name: "w", branch: "main", copy: "ready", public: false })?.project?.public).toBe(false);
  });
});
