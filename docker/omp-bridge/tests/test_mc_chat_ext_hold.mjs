// The chat extension holds a message that steers while the model thinks or
// writes (ADR-117 §9, `hold`), against a stand-in for omp. Its orders come on
// MC_CHAT_CONTROL_FD, a pipe whose other end is MC_TEST_ORDERS_FD; its answers
// go on MC_CHAT_REPORT_FD. Run by test_acp_chat_hold.py, which makes the pipe.
import { spawnSync } from "node:child_process";
import { closeSync, mkdtempSync, openSync, readFileSync, readlinkSync, writeFileSync, writeSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const dir = mkdtempSync(join(tmpdir(), "mc-hold-"));
const file = join(dir, "reports.jsonl");
writeFileSync(file, "");
process.env.MC_CHAT_REPORT_FD = String(openSync(file, "a"));
const orders = Number.parseInt(process.env.MC_TEST_ORDERS_FD, 10);
const control = Number.parseInt(process.env.MC_CHAT_CONTROL_FD, 10);
const pipe = (() => { try { return readlinkSync(`/proc/self/fd/${control}`); } catch (_e) { return ""; } })();
const { default: extension } = await import("../mc-chat-ext.mjs");

const reports = () => readFileSync(file, "utf-8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
const holds = () => reports().filter((r) => r.type === "hold").map((r) => `${r.id} ${r.state}`);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const order = async (o) => { writeSync(orders, JSON.stringify(o) + "\n"); await sleep(30); };
let failed = 0;
const check = (what, ok, more = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${what}${ok ? "" : ` ${more}`}`); if (!ok) failed += 1; };

// One instance for the session the daemon talks to, one for a sub-agent's.
const sent = [];
const make = (session) => {
  const on = {};
  extension({ on: (name, fn) => { on[name] = fn; }, registerCommand: () => {},
    sendUserMessage: (text, how) => sent.push({ session, text, how }) });
  const ctx = { sessionManager: { getSessionId: () => session, getEntries: () => [], getBranch: () => [] } };
  return { fire: (name, event = {}) => on[name] && on[name](event, ctx) };
};
const main = make("s1"), helper = make("s9");
await sleep(30);
check("it says that it can hold, once", reports().filter((r) => r.type === "holds").length === 1);

// What the agent's own commands start never has the orders' pipe: not under
// its number, and (where /proc tells) not under another one.
const child = spawnSync("/bin/sh", ["-c",
  "for fd in $(seq 3 63); do (: <&$fd) 2>/dev/null && echo \"$fd $(readlink /proc/self/fd/$fd 2>/dev/null)\"; done; true"],
  { encoding: "utf-8", stdio: ["ignore", "pipe", "inherit"], timeout: 5000 });
const open = child.stdout.split("\n").filter(Boolean).map((l) => l.split(" "));
const reach = open.filter(([fd, to]) => Number(fd) === control || (pipe && to === pipe));
check("a command it starts cannot read or write the orders' pipe", child.status === 0 && reach.length === 0, JSON.stringify(reach));

await order({ op: "hold", session: "s1", id: "m1", text: "blue" });
check("no run: it does not hold, the daemon steers as before", holds().join() === "m1 refused", holds());

main.fire("agent_start");
helper.fire("agent_start");
await order({ op: "hold", session: "s1", id: "m0", text: "late", by: Date.now() - 1 });
check("an order read after its time: not held, the daemon has stopped waiting", holds().at(-1) === "m0 refused", holds());
await order({ op: "hold", session: "s1", id: "m2", text: "blue" });
await order({ op: "hold", session: "s1", id: "m3", text: "green" });
check("while the model thinks: held, in order, nothing given to omp", holds().slice(2).join() === "m2 held,m3 held" && sent.length === 0, holds());
check("each answer names its session", reports().filter((r) => r.type === "hold").every((r) => r.session === "s1"));
helper.fire("tool_execution_start", { toolName: "bash" });
helper.fire("turn_end", { message: { stopReason: "toolUse" } });
check("a sub-agent's steps give nothing away", sent.length === 0);

await order({ op: "withdraw", session: "s1", id: "m2" });
check("taken back while held", holds().at(-1) === "m2 withdrawn" && sent.length === 0, holds());
main.fire("tool_execution_start", { toolName: "bash" });
check("a command begins: the rest goes to omp at once, as steering, in order",
  sent.map((s) => `${s.text} ${s.how && s.how.deliverAs}`).join() === "green steer" && holds().at(-1) === "m3 released", JSON.stringify(sent));
await order({ op: "withdraw", session: "s1", id: "m3" });
check("too late: it says it has it no more", holds().at(-1) === "m3 unheld", holds());

await order({ op: "hold", session: "s1", id: "m4", text: "red" });
check("while a command runs it holds nothing: that goes at once, as before", holds().at(-1) === "m4 refused", holds());
main.fire("tool_execution_end", { toolName: "bash" });
await order({ op: "hold", session: "s1", id: "m5", text: "pink" });
check("the command is over: held again", holds().at(-1) === "m5 held", holds());
main.fire("turn_end", { message: { stopReason: "toolUse" } });
check("the step that called a command ends: it goes in", sent.at(-1)?.text === "pink" && holds().at(-1) === "m5 released", holds());

await order({ op: "hold", session: "s1", id: "m6", text: "grey" });
main.fire("turn_end", { message: { stopReason: "stop" } });
check("a step without a command gives it back, it never sends it itself", holds().at(-1) === "m6 back" && sent.at(-1)?.text === "pink", holds());

await order({ op: "hold", session: "s1", id: "m7", text: "black" });
await order({ op: "hold", session: "s1", id: "m8", text: "white" });
await order({ op: "stop", session: "s1" });
check("a Stop gives back what is held, in order, and says it is done", holds().slice(-3).join() === "m7 back,m8 back,null stopped", holds());
await order({ op: "hold", session: "s1", id: "m9", text: "late" });
main.fire("tool_execution_start", { toolName: "bash" });
main.fire("turn_end", { message: { stopReason: "toolUse" } });
check("after a Stop it holds and gives nothing", holds().at(-1) === "m9 refused" && sent.at(-1)?.text === "pink", holds());

main.fire("agent_start");
await order({ op: "hold", session: "s1", id: "m10", text: "next" });
main.fire("agent_end");
check("the next run holds again, and its end gives back what is left", holds().slice(-2).join() === "m10 held,m10 back", holds());

await order({ op: "hold", session: "s7", id: "m11", text: "nobody" });
check("for a session nobody has: refused, never silent", holds().at(-1) === "m11 refused", holds());
writeSync(orders, "not json\n");
await order({ op: "withdraw", session: "s1", id: "m12" });
check("a broken line costs nothing", holds().at(-1) === "m12 unheld", holds());

const explodes = make("s2");
explodes.fire("agent_start");
process.env.MC_CHAT_REPORT_FD = "";
check("no failure of its own reaches omp", (() => { try { explodes.fire("turn_end", { message: { stopReason: "toolUse" } }); return true; } catch (_e) { return false; } })());

closeSync(orders); // the pipe ends, and so does the reading
await sleep(30);
process.exit(failed ? 1 : 0);
