// The note after a hand-back against a stand-in for omp and for the screen
// keeper's door: what the model reads, how often, and that no failure ever
// reaches omp. Run by test_hand_note.py.
import extension, { WORDS, ANEW } from "../mc-hand-note.mjs";

let failed = 0;
const check = (what, ok) => { console.log(`${ok ? "ok  " : "FAIL"} ${what}`); if (!ok) failed += 1; };

// The door: `untold` is what the keeper holds; `down` = no screen, or a person has control.
let untold = null, kind, down = false;
const asked = [];
globalThis.fetch = async (url) => {
  asked.push(url);
  if (down === "refused") throw new TypeError("fetch failed");
  if (down) return { ok: false, json: async () => ({ error: "person_has_control" }) };
  const told = new URL(url).searchParams.get("told");
  if (told && told === untold) untold = null;
  return { ok: true, json: async () => ({ id: untold, ...(untold && kind && { kind }) }) };
};

// omp: a session is its stored entries; a restart is a new extension over the same ones.
function session(file = "/s/main.jsonl", parentSession) {
  const branch = [];
  return { branch, manager: { getBranch: () => branch, getSessionFile: () => file,
    getHeader: () => ({ ...(parentSession && { parentSession }) }) } };
}
function omp(of, { stores = true } = {}) {
  const handlers = {};
  extension({ on: (name, fn) => { handlers[name] = fn; },
    appendEntry: (customType, data) => { if (stores) of.branch.push({ type: "custom", customType, data: structuredClone(data) }); } });
  return async (messages) => (await handlers.context({ messages }, { sessionManager: of.manager }))?.messages ?? messages;
}

const user = (at, text, more = {}) => ({ role: "user", timestamp: at, content: [{ type: "text", text }], ...more });
const reply = (at, text) => ({ role: "assistant", timestamp: at, model: "m", usage: { input: 1 }, errorMessage: "x",
  providerPayload: { p: 1 }, stopReason: "toolUse", content: [{ type: "text", text }] });
const result = (at, call) => ({ role: "toolResult", timestamp: at, toolCallId: call, content: [{ type: "text", text: "done" }] });
const words = (m) => (Array.isArray(m.content) ? m.content : []).map((b) => b.text || "").join("");
const notes = (messages) => messages.filter((m) => words(m) === WORDS).length;
const shape = (messages) => messages.map((m) => (words(m) === WORDS ? "NOTE" : words(m) === ANEW ? "ANEW" : `${m.role}:${words(m)}`)).join(" | ");
const HEARD = "assistant:Understood. I will attach to the page as it is, look first and not reload it.";

let s = session(), run = omp(s);
const first = [user(1, "fill it in"), reply(2, "ok"), user(3, "go on")];
check("no hand-back: the request is as it was", (await run(first)) === first && s.branch.length === 0);

untold = "h1";
let out = await run(first);
check("before the person's new message, closed by an answer",
  shape(out) === `user:fill it in | assistant:ok | NOTE | ${HEARD} | user:go on`);
check("the answer has no leftovers of the one it was formed from",
  out[3].stopReason === "stop" && !("errorMessage" in out[3]) && !("providerPayload" in out[3]));
check("the keeper is told, after the note is stored", untold === null && s.branch.length === 1);
check("the conversation itself is not changed", first.length === 3 && !JSON.stringify(s.branch).includes("Browser handed"));

const later = [...first, reply(4, "sent"), user(5, "thanks")];
out = await run(later);
check("every later request: the same place, once", shape(out) === `user:fill it in | assistant:ok | NOTE | ${HEARD} | user:go on | assistant:sent | user:thanks`);
check("after a restart of omp too", shape(await omp(s)(later)) === shape(out));

// In a running turn: behind the step's result, no call parted from its result.
s = session(); run = omp(s); untold = "h2";
const step = [user(1, "work"), reply(2, "calls"), result(3, "a"), result(3, "b")];
out = await run(step);
check("in a running turn: after the last result, only the note", shape(out) === "user:work | assistant:calls | toolResult:done | toolResult:done | NOTE");
check("two results of one millisecond: still once, behind the one it stood behind",
  shape(await run([...step, reply(4, "ok"), user(5, "next")])) === "user:work | assistant:calls | toolResult:done | toolResult:done | NOTE | assistant:ok | user:next");

// A message that steers is the next thing the model reads.
s = session(); run = omp(s); untold = "h3";
out = await run([user(1, "work"), reply(2, "calls"), result(3, "a"), user(4, "I'm done", { steering: true })]);
check("with a steering message: in front of it", shape(out) === `user:work | assistant:calls | toolResult:done | NOTE | ${HEARD} | user:I'm done` && out.at(-1).steering === true);

// Twice.
untold = "h4";
const twice = [user(1, "work"), reply(2, "calls"), result(3, "a"), user(4, "I'm done", { steering: true }), reply(5, "sent"), user(6, "again")];
out = await run(twice);
check("a second hand-back is a second note, at its own place", notes(out) === 2 && words(out.at(-3)) === WORDS);

// Summarised away with what was around it: never said again.
out = await run([{ role: "compactionSummary", timestamp: 9 }, user(10, "after")]);
check("after a compaction that took its place: not repeated", notes(out) === 0 && s.branch.length === 2);

// A new conversation after the note was told.
check("another conversation hears nothing of a told one", notes(await omp(session("/s/other.jsonl"))([user(1, "hi")])) === 0);

// The keeper did not hear that it was told: the same id comes again.
s = session(); run = omp(s); untold = "h8";
await run([user(1, "hi")]);
untold = "h8";
check("an id that comes again is no second note", notes(await run([user(1, "hi"), reply(2, "ok"), user(3, "more")])) === 1
  && s.branch.length === 1 && untold === null);

// Not stored: the keeper keeps it, the next request brings it.
s = session(); untold = "h5";
await omp(s, { stores: false })([user(1, "hi")]);
check("not stored, not told", untold === "h5");
check("... and it comes with the next request", notes(await omp(s)([user(1, "hi")])) === 1 && untold === null);

// A sub-agent does not take it away.
untold = "h6";
const sub = session("/s/main/helper.jsonl", "/s/main.jsonl");
check("a sub-agent is not told", notes(await omp(sub)([user(1, "sub job")])) === 0 && untold === "h6" && sub.branch.length === 0);
const fork = session("/s/fork.jsonl", "/s/main.jsonl");
check("a forked conversation is no sub-agent", notes(await omp(fork)([user(1, "hi")])) === 1);

// A file named with `@`: omp stands it behind the person's message.
s = session(); run = omp(s); untold = "h9";
const file = { role: "fileMention", timestamp: 4, files: [{ path: "x.txt" }] };
out = await run([user(1, "work"), reply(2, "ok"), user(3, "read @x.txt"), file]);
check("with a file named: still in front of the person's message", shape(out) === `user:work | assistant:ok | NOTE | ${HEARD} | user:read @x.txt | fileMention:`);

// The browser ended and started anew: the page is gone, said in words of its own.
s = session(); run = omp(s); untold = "a1"; kind = "started_anew";
out = await run([user(1, "work"), reply(2, "ok"), user(3, "go on")]);
check("a browser that started anew: its own words, in front of the message",
  shape(out).startsWith("user:work | assistant:ok | ANEW | assistant:Understood. I will open") && untold === null);
// After a hand-back that was told, the browser ends before the model has read.
s = session(); run = omp(s); untold = "a2"; kind = "handed_back";
const same = [user(1, "work"), reply(2, "ok"), user(3, "go on")];
await run(same);
untold = "a3"; kind = "started_anew";
out = await run(same);
check("two at one place: only the latest is said", shape(out).includes("ANEW") && notes(out) === 0 && s.branch.length === 2);
// A note stored before there were kinds is a hand-back.
s = session(); s.branch.push({ type: "custom", customType: "mc-hand-note", data: { id: "old", role: "user", at: 3 } });
check("an entry without a kind is a hand-back", notes(await omp(s)(same)) === 1);
kind = undefined; untold = null;

// How long the door is waited for. The times asked for are recorded and cut
// short, so nothing here depends on how fast this machine is.
const answering = globalThis.fetch, timeout = AbortSignal.timeout, waits = [];
AbortSignal.timeout = (ms) => { waits.push(ms); return timeout.call(AbortSignal, 5); };
const hanging = (_url, { signal }) => new Promise((_done, fail) => signal.addEventListener("abort", () => fail(signal.reason)));
const refusing = async () => { throw new TypeError("fetch failed"); };
const alive = setTimeout(() => {}, 5000);
const patient = omp(session());
for (const door of [refusing, hanging, hanging, refusing, hanging, answering, hanging]) {
  globalThis.fetch = door;
  await patient([user(1, "hi")]);
}
check("a second at first, short after a hang until it answers again", waits.join() === "1000,1000,300,300,300,300,1000");
clearTimeout(alive);
AbortSignal.timeout = timeout;
globalThis.fetch = answering;

// No screen, or a person has control: nothing, and no error.
for (const how of [true, "refused"]) {
  down = how; untold = "h7"; s = session();
  const plain = [user(1, "hi")];
  check(`door ${how === true ? "answers 503" : "refuses"}: the request goes out as it is`, (await omp(s)(plain)) === plain && s.branch.length === 0);
}
down = false;
const broken = { branch: [], manager: { getBranch: () => { throw new Error("x"); }, getHeader: () => null, getSessionFile: () => "" } };
const plain = [user(1, "hi")];
check("a failure of its own never reaches omp", (await omp(broken)(plain)) === plain);
check("asked at the agent's door of the browser", asked[0] === "http://127.0.0.1:9222/mc/hand-back");

console.log(failed ? `${failed} FAILED` : "ALL PASS");
process.exit(failed ? 1 : 0);
