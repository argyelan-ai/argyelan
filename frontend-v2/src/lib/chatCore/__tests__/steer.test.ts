import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { steersAsWords } from "../steers";
import { EMPTY, reduce } from "../store";
import { buildTimeline, type MessageItem, type TurnItem } from "../timeline";
import type { ChatStateDoc, EntryEvent } from "../types";
import { FakeServer, state, turn } from "./fakeServer";

const said = (id: string, text: string, more: object = {}): EntryEvent => ({ kind: "message", role: "user", origin: "operator", record: "mc", text, message: id, ...more }) as EntryEvent;
const wrote = (path: string): EntryEvent => ({ kind: "tool", name: "write", tool_kind: "edit", status: "done", title: `write: ${path}` }) as EntryEvent;

/** A turn that runs; the operator's second message went into it after the first file. */
function steered({ after = true, status = "running" as "running" | "ended", doc }: { after?: boolean; status?: "running" | "ended"; doc?: Partial<ChatStateDoc> } = {}) {
  const server = new FakeServer();
  server.write("turn:t", turn(status, { message: "m1" }), { turn: "t" });
  server.write("msg:m1", said("m1", "Five files, red."), { turn: "t" });
  server.write("f1", wrote("f1"), { turn: "t" });
  server.write("msg:m2", said("m2", "Blue instead.", { steered: true }), { turn: "t" });
  if (after) server.write("f2", wrote("f2"), { turn: "t" });
  server.say(state(server.nextRev, { working: status === "running" ? "yes" : "no", ...doc }));
  return buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() }));
}

describe("a message the agent took in while it worked", () => {
  it("stands between the work before it and the work after it", () => {
    const items = steered().items;
    expect(items.map((i) => i.type)).toEqual(["message", "turn", "message", "turn"]);
    const [, before, , rest] = items as [MessageItem, TurnItem, MessageItem, TurnItem];
    expect(before.steps.map((s) => s.key)).toEqual(["f1"]);
    expect(rest.steps.map((s) => s.key)).toEqual(["f2"]);
    // What is above it is done; what is below it runs, counted from the message.
    expect(before.turn?.status).toBe("ended");
    expect(rest.turn?.status).toBe("running");
    expect(rest.key).not.toBe(before.key);
  });

  it("says it arrived, and whether the agent worked on since", () => {
    expect((steered({ after: false }).items[2] as MessageItem).status).toEqual({ kind: "steered", read: false });
    expect((steered().items[2] as MessageItem).status).toEqual({ kind: "steered", read: true });
  });

  it("is an ordinary message once the turn is over", () => {
    expect((steered({ status: "ended" }).items[2] as MessageItem).status).toEqual({ kind: "sent" });
  });

  it("says that nothing came of it, once its turn is over", () => {
    const server = new FakeServer();
    server.write("turn:t", { ...turn("ended", { message: "m1" }), reason: "cancelled" } as EntryEvent, { turn: "t" });
    server.write("msg:m1", said("m1", "Five files, red."), { turn: "t" });
    server.write("f1", wrote("f1"), { turn: "t" });
    server.write("msg:m2", said("m2", "Blue instead.", { steered: true, unanswered: true }), { turn: "t" });
    const [, above, message] = buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items as [MessageItem, TurnItem, MessageItem];
    expect(message.status).toEqual({ kind: "unanswered" });
    // Nothing stands below it, so what is above says how the turn ended.
    expect(above.turn?.reason).toBe("cancelled");
  });

  it("goes to the turn it began when it was sent again, and waits below everything until then", () => {
    const server = new FakeServer();
    server.write("turn:t", turn("ended", { message: "m1" }), { turn: "t" });
    server.write("msg:m1", said("m1", "Five files, red."), { turn: "t" });
    server.write("f1", wrote("f1"), { turn: "t" });
    server.write("msg:m2", said("m2", "Blue instead.", { steered: true, unanswered: true }), { turn: "t" });
    server.write("turn:u", turn("running", { message: "m3" }), { turn: "u" });
    server.write("msg:m3", said("m3", "And a sixth."), { turn: "u" });
    server.write("f6", wrote("f6"), { turn: "u" });
    server.say(state(server.nextRev, { queue: [{ messageId: "m2", state: "queued", origin: "operator", text: "Blue instead." }] }));
    let items = buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items;
    expect(items.map((i) => (i.type === "message" ? i.messageId : i.type))).toEqual(["m1", "turn", "m3", "turn", "m2"]);
    expect((items.at(-1) as MessageItem).status.kind).toBe("queued");

    server.write("turn:v", turn("running", { message: "m2", attempt: 2 }), { turn: "v" });
    server.write("msg:m2", said("m2", "Blue instead."), { turn: "v" });
    server.write("a", { kind: "message", role: "assistant", text: "Blue it is." } as EntryEvent, { turn: "v" });
    server.say(state(server.nextRev, { queue: [] }));
    items = buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items;
    expect(items.map((i) => (i.type === "message" ? i.messageId : i.type))).toEqual(["m1", "turn", "m3", "turn", "m2", "turn"]);
  });

  it("shows a command it sent into the background as one that works on, also after its turn", () => {
    for (const status of ["running", "ended"] as const) {
      const server = new FakeServer();
      server.write("turn:t", turn(status, { message: "m1" }), { turn: "t" });
      server.write("msg:m1", said("m1", "Run the tests."), { turn: "t" });
      server.write("c", { kind: "tool", name: "bash", tool_kind: "execute", status: status === "running" ? "running" : "unfinished", background: true, title: "$ tests" } as EntryEvent, { turn: "t" });
      const step = (buildTimeline(reduce(EMPTY, { type: "newest", page: server.page() })).items[1] as TurnItem).steps[0];
      expect(step).toMatchObject({ background: true, status: status === "running" ? "running" : "unfinished" });
    }
  });

  it("is on its way while the program has not said that it has it", () => {
    const tl = steered({ after: false, doc: { queue: [{ messageId: "m3", state: "steering", origin: "operator", text: "And green." }] } });
    expect((tl.items.at(-1) as MessageItem).status).toEqual({ kind: "steering" });
  });

  it("is held for the work that runs until the agent's next step, and stays out of the turn", () => {
    const tl = steered({ after: false, doc: { queue: [{ messageId: "m3", state: "held", origin: "operator", text: "And green." }] } });
    expect((tl.items.at(-1) as MessageItem).status).toEqual({ kind: "held" });
  });

  it("waits, and says why, where the program cannot take it earlier", () => {
    const tl = steered({ after: false, doc: { queue: [{ messageId: "m3", state: "queued", origin: "operator", text: "Then sum up." }], capabilities: { cancel: "yes", queue: "adapter", steer: "no", messageIds: true } } });
    expect((tl.items.at(-1) as MessageItem).status).toEqual({ kind: "queued", down: false, late: true });
  });
});

describe("what a message says decides whether it can steer", () => {
  it("as the chat's daemon decides it", () => {
    // Read, not imported: the image is built without the bridge beside it.
    const WORDS = JSON.parse(readFileSync("../docker/omp-bridge/tests/fixtures/steering/words.json", "utf8")) as Record<"steers" | "waits", string[]>;
    expect(WORDS.steers.filter((text) => !steersAsWords(text))).toEqual([]);
    expect(WORDS.waits.filter((text) => steersAsWords(text))).toEqual([]);
  });
});
