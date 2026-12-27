import { describe, expect, it } from "vitest";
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

  it("is on its way while the program has not said that it has it", () => {
    const tl = steered({ after: false, doc: { queue: [{ messageId: "m3", state: "steering", origin: "operator", text: "And green." }] } });
    expect((tl.items.at(-1) as MessageItem).status).toEqual({ kind: "steering" });
  });

  it("waits, and says why, where the program cannot take it earlier", () => {
    const tl = steered({ after: false, doc: { queue: [{ messageId: "m3", state: "queued", origin: "operator", text: "Then sum up." }], capabilities: { cancel: "yes", queue: "adapter", steer: "no", messageIds: true } } });
    expect((tl.items.at(-1) as MessageItem).status).toEqual({ kind: "queued", down: false, late: true });
  });
});
