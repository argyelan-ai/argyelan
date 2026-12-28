/**
 * The chat page's requests against the real routes. The requests and the
 * answers are recorded from the real FastAPI app
 * (backend/tests/test_chat_page_contract.py replays them there); all ids,
 * names and texts are invented.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as NextIntl from "next-intl";
import type { _Translator as Translator } from "next-intl";
import { api } from "../api";
import { Refused, httpTransport } from "../chatCore/transport";
import { draftTransport } from "../chatCore/draftTransport";
import { changeProject, chooseProject, fetchCopy, listProjects, projectChoice } from "../chatCore/project";
import { computerRefusal, setGithubAccess, turnOffComputer } from "../chatCore/computer";
import { reasonText } from "@/components/conversation/format";
import en from "../../../messages/en.json";
import recorded from "./recorded/chat.json";

const { createTranslator } = await vi.importActual<typeof NextIntl>("next-intl");
// The library's return type is keyed to the catalog; the test checks messages by code.
const t = createTranslator({ locale: "en", messages: en, namespace: "conversation" }) as unknown as Translator;

interface Entry {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
  status: number;
  answer: unknown;
}
const R: Record<string, Entry> = recorded;

let seen: { method: string; path: string; body: unknown }[];

function serve(name: string) {
  const e = R[name];
  const fetched = vi.fn(async (url: string, init?: RequestInit) => {
    seen.push({
      method: init?.method ?? "GET",
      path: String(url),
      body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
    });
    const body = e.answer === null ? null : JSON.stringify(e.answer);
    return new Response(body, { status: e.status, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetched);
}

function sent(name: string) {
  const e = R[name];
  expect(seen).toEqual([{ method: e.method, path: e.path, body: e.body }]);
}

function stringOf(value: unknown, what: string): string {
  if (typeof value !== "string") throw new Error(`no string for ${what}`);
  return value;
}

function projectOf(b: Record<string, unknown> | null): { id: string; branch: string } {
  const p = b?.project;
  if (!p || typeof p !== "object" || !("id" in p) || !("branch" in p)) throw new Error("no project in body");
  return { id: stringOf(p.id, "project id"), branch: stringOf(p.branch, "project branch") };
}

function idOf(name: string): string {
  const a = R[name].answer;
  if (!a || typeof a !== "object" || !("id" in a)) throw new Error(`no id in ${name}`);
  return stringOf(a.id, `${name} id`);
}

function messageIdOf(name: string): string {
  const a = R[name].answer;
  if (!a || typeof a !== "object" || !("messageId" in a)) throw new Error(`no messageId in ${name}`);
  return stringOf(a.messageId, `${name} messageId`);
}

function projectsOf(name: string): unknown {
  const a = R[name].answer;
  if (!a || typeof a !== "object" || !("projects" in a)) throw new Error(`no projects in ${name}`);
  return a.projects;
}

function reasonOf(name: string): string {
  const a = R[name].answer;
  if (!a || typeof a !== "object" || !("detail" in a)) throw new Error(`no detail in ${name}`);
  const detail = a.detail;
  if (!detail || typeof detail !== "object" || !("reason" in detail)) throw new Error(`no reason in ${name}`);
  return stringOf(detail.reason, `${name} reason`);
}

function stopResultOf(name: string): { withdrawn: unknown; kept: unknown } {
  const a = R[name].answer;
  if (!a || typeof a !== "object" || !("withdrawn" in a) || !("kept" in a)) throw new Error(`no stop answer in ${name}`);
  return { withdrawn: a.withdrawn, kept: a.kept };
}

/** The page's own code turns the server's refusal into the word it shows. */
function wordOfRefusal(error: unknown, serverReason: string) {
  const code = error instanceof Refused ? error.reason : computerRefusal(error);
  expect(code).toBe(serverReason);
  const shown = reasonText(t, code);
  expect(shown).toBe((en.conversation.reason as Record<string, string>)[serverReason]);
  expect(shown).not.toBe(t("reason.refused_code", { code: serverReason }));
}

beforeEach(() => {
  seen = [];
  window.localStorage.clear();
  window.localStorage.setItem("mc_auth_token", "tok");
  chooseProject(null);
});
afterEach(() => vi.unstubAllGlobals());

describe("the page's own functions send exactly what the routes were asked", () => {
  it("list of projects", async () => {
    serve("list_projects");
    await expect(listProjects()).resolves.toEqual(projectsOf("list_projects"));
    sent("list_projects");
  });

  it("list of chats", async () => {
    serve("list_chats");
    await expect(api.chatRecord.listChats()).resolves.toEqual(R.list_chats.answer);
    sent("list_chats");
  });

  it("a chat without a project", async () => {
    serve("create_chat_plain");
    const b = R.create_chat_plain.body;
    await expect(api.chatRecord.createChat(stringOf(b?.agentId, "agentId"), { core: true, id: stringOf(b?.id, "id") }))
      .resolves.toEqual(R.create_chat_plain.answer);
    sent("create_chat_plain");
  });

  it.each(["create_chat_project_main", "create_chat_project_branch", "create_chat_project_unreachable"])(
    "a chat on a project on its branch (%s)",
    async (name) => {
      serve(name);
      const b = R[name].body;
      const project = projectOf(b);
      chooseProject({ id: project.id, name: "website", branch: project.branch });
      await expect(api.chatRecord.createChat(stringOf(b?.agentId, "agentId"), { core: true, id: stringOf(b?.id, "id"), project: projectChoice() }))
        .resolves.toEqual(R[name].answer);
      sent(name);
    },
  );

  it("a chat that gets no computer of its own", async () => {
    serve("create_chat_no_computer");
    const b = R.create_chat_no_computer.body;
    await expect(api.chatRecord.createChat(stringOf(b?.agentId, "agentId"), { id: stringOf(b?.id, "id") }))
      .resolves.toEqual(R.create_chat_no_computer.answer);
    sent("create_chat_no_computer");
  });

  it("a message, one that queues and one that steers", async () => {
    const chat = idOf("create_chat_plain");
    for (const name of ["send_message", "send_queue", "send_steer"]) {
      serve(name);
      seen = [];
      const b = R[name].body;
      const deliver = b?.deliver === "steer" ? "steer" : b?.deliver === "queue" ? "queue" : undefined;
      await expect(httpTransport(chat).send({
        messageId: stringOf(b?.messageId, "messageId"),
        text: stringOf(b?.text, "text"),
        attachments: [],
        ...(deliver ? { deliver } : {}),
      })).resolves.toEqual(R[name].answer);
      sent(name);
    }
  });

  it("takes a message back", async () => {
    serve("take_back");
    await expect(httpTransport(idOf("create_chat_plain")).retract(messageIdOf("take_back"))).resolves.toEqual(R.take_back.answer);
    sent("take_back");
  });

  it("stops with and without a list to take back", async () => {
    const chat = idOf("create_chat_plain");
    const withList = R.stop_with_list.body;
    const own = withList?.takeBack;
    if (!Array.isArray(own) || !own.every((id) => typeof id === "string")) throw new Error("no takeBack list");
    serve("stop_with_list");
    await expect(httpTransport(chat).cancel({ stopId: stringOf(withList?.stopId, "stopId"), own }))
      .resolves.toEqual(stopResultOf("stop_with_list"));
    sent("stop_with_list");

    seen = [];
    const without = R.stop_without_list.body;
    serve("stop_without_list");
    await expect(httpTransport(chat).cancel({ stopId: stringOf(without?.stopId, "stopId") }))
      .resolves.toEqual(stopResultOf("stop_without_list"));
    sent("stop_without_list");
  });

  it("answers a request card", async () => {
    serve("answer_request");
    await expect(httpTransport(idOf("create_chat_plain")).answer("req:el-0123456789ab", "decline")).resolves.toEqual(R.answer_request.answer);
    sent("answer_request");
  });

  it("fetches a project's copy again", async () => {
    serve("fetch_project_copy");
    await expect(fetchCopy(idOf("create_chat_project_unreachable"))).resolves.toEqual(R.fetch_project_copy.answer);
    sent("fetch_project_copy");
  });

  it("switches GitHub access off and on, and turns the computer off", async () => {
    const chat = idOf("create_chat_plain");
    for (const [name, on] of [["computer_github_on", true], ["computer_github_off", false]] as const) {
      serve(name);
      seen = [];
      await expect(setGithubAccess(chat, on)).resolves.toEqual(R[name].answer);
      sent(name);
    }
    seen = [];
    serve("computer_off");
    await expect(turnOffComputer(chat)).resolves.toBeUndefined();
    sent("computer_off");
  });

  it("turns the computer back on with a message", async () => {
    serve("computer_on_by_send");
    const b = R.computer_on_by_send.body;
    await expect(httpTransport(idOf("create_chat_plain")).send({
      messageId: stringOf(b?.messageId, "messageId"),
      text: stringOf(b?.text, "text"),
      attachments: [],
    })).resolves.toEqual(R.computer_on_by_send.answer);
    sent("computer_on_by_send");
  });

  it("renames and archives a chat", async () => {
    const chat = idOf("create_chat_plain");
    for (const [name, payload] of [["rename", { title: "Renamed chat" }], ["archive", { archived: true }]] as const) {
      serve(name);
      seen = [];
      await expect(api.chatRecord.updateChat(chat, payload)).resolves.toEqual(R[name].answer);
      sent(name);
    }
  });
});

describe("refusals: the page shows the server's own word", () => {
  it.each(["refuse_project_unknown_create", "refuse_branch_unknown_create", "refuse_projects_off_create", "refuse_no_computer_create"])(
    "a new chat refused: %s",
    async (name) => {
      serve(name);
      const b = R[name].body;
      const agentId = stringOf(b?.agentId, "agentId");
      const project = projectOf(b);
      chooseProject({ id: project.id, name: name === "refuse_project_unknown_create" ? "ghost" : "website", branch: project.branch });
      const newChat = vi.spyOn(crypto, "randomUUID").mockReturnValue(stringOf(b?.id, "chat id"));
      try {
        const transport = draftTransport({
          agentId,
          create: (id) => api.chatRecord.createChat(agentId, { core: true, id, project: projectChoice() }),
        });
        let error: unknown;
        try {
          await transport.send({ messageId: "00000000-0000-4000-8000-000000000099", text: "hello", attachments: [] });
        } catch (e) {
          error = e;
        }
        expect(error).toBeInstanceOf(Refused);
        sent(name);
        wordOfRefusal(error, reasonOf(name));
      } finally {
        newChat.mockRestore();
      }
    },
  );

  it("projects switched off for the list", async () => {
    serve("refuse_projects_off_list");
    let error: unknown;
    try {
      await listProjects();
    } catch (e) {
      error = e;
    }
    expect(error).toBeInstanceOf(Refused);
    sent("refuse_projects_off_list");
    wordOfRefusal(error, reasonOf("refuse_projects_off_list"));
  });

  it("an unknown branch for another project", async () => {
    serve("change_project_branch_unknown");
    const project = projectOf(R.change_project_branch_unknown.body);
    let error: unknown;
    try {
      await changeProject(idOf("create_chat_project_unreachable"), { ...project, name: "website" });
    } catch (e) {
      error = e;
    }
    expect(error).toBeInstanceOf(Refused);
    sent("change_project_branch_unknown");
    wordOfRefusal(error, reasonOf("change_project_branch_unknown"));
  });

  it("no computer on a chat without one", async () => {
    serve("refuse_no_computer_computer_off");
    let error: unknown;
    try {
      await turnOffComputer(idOf("create_chat_no_computer"));
    } catch (e) {
      error = e;
    }
    expect(error).toBeInstanceOf(Refused);
    sent("refuse_no_computer_computer_off");
    wordOfRefusal(error, reasonOf("refuse_no_computer_computer_off"));
  });

  it("no GitHub access in a project chat", async () => {
    serve("refuse_project_no_github");
    let error: unknown;
    try {
      await setGithubAccess(idOf("create_chat_project_main"), true);
    } catch (e) {
      error = e;
    }
    expect(error).toBeInstanceOf(Refused);
    sent("refuse_project_no_github");
    wordOfRefusal(error, reasonOf("refuse_project_no_github"));
  });
});
