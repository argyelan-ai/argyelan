#!/usr/bin/env node
/**
 * A stand-in for the backend of the new chat view, for development and for
 * `check.mjs`. It keeps chats in memory and speaks the read contract of
 * `docs/specs/chat-entries.md` (entries, state document, half-written answer)
 * over real HTTP and SSE, plus the commands of `docs/specs/chat-commands.md`,
 * which no backend has yet.
 *
 *   node scripts/chat-dev/server.mjs [--port 8099] [--texts texts.json]
 *   NEXT_PUBLIC_API_URL=http://127.0.0.1:8099 npm run dev
 *   http://localhost:3001/conversation
 *
 * The browser talks to it directly: Next's development proxy keeps a stream
 * open towards the browser after the server behind it has gone.
 *
 * Dictation with ElevenLabs goes to `scripts/chat-dev/fake-elevenlabs.mjs`
 * (`--eleven http://127.0.0.1:8098`), never to ElevenLabs.
 *
 * Chats: `weather-running`, `weather-done`, `project` (works on a GitHub project, see `__dev/project`), `result` and `result-long` (pages
 * the agent made), `rec-result` (a recording with a computer), `steer-<moment>`
 * (a message sent while the agent works), `context-<moment>` (what fills the
 * context), `returned-<end>` (the person holds the browser, and after it was
 * given back), `playground` (a made-up agent
 * answers; see `play`), `empty`, `long`, and every recorded conversation as
 * `rec-<name>`. `POST /__dev/<what>` causes trouble on purpose (see `dev`).
 */
import { createServer } from "node:http";
import { readFileSync, readdirSync } from "node:fs";
import { createHash, randomUUID } from "node:crypto";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { steersAsWords } from "../../src/lib/chatCore/steers.ts";
import { playedDevices } from "./devices.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const arg = (name, fallback) => (process.argv.includes(name) ? process.argv[process.argv.indexOf(name) + 1] : fallback);
const PORT = Number(arg("--port", 8099));
/** The ElevenLabs stand-in (scripts/chat-dev/fake-elevenlabs.mjs) and the key it wants. */
const ELEVEN = arg("--eleven", "http://127.0.0.1:8098");
const ELEVEN_KEY = arg("--eleven-key", "fake-key");
const TEXTS = JSON.parse(readFileSync(arg("--texts", join(HERE, "texts.json")), "utf8"));
const RECORDED = join(HERE, "../../src/lib/chatCore/__fixtures__/recorded");
const PING_MS = 15_000;
const MAX_TEXT = 20_000;
const MAX_PREVIEW = 4_000;
const MAX_FILE = 5 * 1024 * 1024;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
/** Fixed width like the backend, so it sorts as text. */
const stamp = (ms = Date.now()) => new Date(ms).toISOString().replace("Z", "000+00:00");

/** The queue carries a preview only. */
const preview = (text) => (text.length > MAX_PREVIEW ? { text: text.slice(0, MAX_PREVIEW), chars: text.length } : { text });

/** What the program offers as thinking levels in this stand-in. */
const LEVELS = ["off", "low", "medium", "high", "xhigh"];

// ── a chat ────────────────────────────────────────────────────────────────

class Chat {
  constructor(id, title) {
    Object.assign(this, { id, entries: new Map(), nextRev: 1, resetRev: 0, nextSeq: 1, streams: new Set(), live: new Map(), sent: new Map(), files: new Map(), bytes: new Map(), queue: [], turn: null, helpers: [], agentAlive: true, received: [] });
    this.known = { title, harness: "claude", model: { confirmed: "Opus 5.5" }, effort: { confirmed: "high" }, options: [{ id: "thinking", category: "thought_level", value: "high", choices: LEVELS.map((value) => ({ value, name: value })) }], context: { used: 46_000, size: 200_000, usedPct: 23, at: stamp() }, lastStop: null, capabilities: { cancel: "yes", queue: "adapter", steer: "yes", attachments: ["image", "file"], messageIds: true, attachmentLimits: { bytes: MAX_FILE, count: 20 } } };
    this.stateRev = 0;
  }

  /** The state document: what works and what waits, from what is there. */
  get state() {
    const turns = [...this.entries.values()].filter((e) => e.event.kind === "turn" && e.event.status === "running");
    const working = this.silent || (this.known.lastStop?.outcome === "incomplete" && !turns.length) ? "unknown" : turns.length || this.helpers.length ? "yes" : "no";
    // As the core does it: before the first message everything is unknown but
    // what the program can do.
    const untouched = !this.entries.size && !this.queue.length;
    return {
      working: untouched ? "unknown" : working,
      canStop: untouched ? "unknown" : working,
      turn: { status: untouched ? "unknown" : turns.length ? "running" : "idle" },
      background: { running: this.helpers.length, steps: this.helpers },
      queue: this.queue.map((id) => ({ messageId: id, origin: "operator", state: ["lost", "accepted", "held", "steering"].includes(this.sent.get(id).state) ? this.sent.get(id).state : this.turn ? "queued" : "starting", ...(this.sent.get(id).state === "lost" ? { reason: this.sent.get(id).reason } : {}), ...preview(this.sent.get(id).text), attachments: this.sent.get(id).attachments })),
      ...this.known,
      rev: this.stateRev,
    };
  }
  setState(change = {}) {
    Object.assign(this.known, change);
    this.stateRev = this.nextRev++;
    for (const s of this.streams) {
      s.look();
      s.frame("state", this.state);
    }
  }

  put(key, event, { ts = stamp(), turn = null } = {}) {
    const old = this.entries.get(key);
    const place = old?.ts ?? ts;
    const entry = { id: old?.id ?? randomUUID(), key, rev: this.nextRev++, seq: old?.seq ?? this.nextSeq++, ts: place, sessionId: "dev", turn: old ? old.turn : turn, nativeRef: null, event: { ts: place, ...event } };
    this.entries.set(key, entry);
    this.live.delete(key);
    this.wake();
    return entry;
  }
  patch(key, change) {
    this.put(key, { ...this.entries.get(key).event, ...change });
  }
  remove(key) {
    this.entries.delete(key);
    this.resetRev = this.nextRev++;
    this.wake();
  }
  grow(part) {
    this.live.set(part.key, part);
    this.sendLive();
  }
  sendLive() {
    for (const s of this.streams) s.frame("live", { parts: [...this.live.values()] });
  }
  wake() {
    for (const s of this.streams) s.look();
  }
  sorted() {
    return [...this.entries.values()].sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : a.seq - b.seq));
  }
}

// ── the made-up agent ─────────────────────────────────────────────────────

const say = (text) => ({ kind: "message", role: "assistant", text });
const think = (text) => ({ kind: "thinking", text });
/** `title` like the real one: "$ make", "read: a.ts", "grep: src". */
const tool = (tool_kind, title, more = {}) => ({ kind: "tool", tool_kind, name: { execute: "bash", read: "read", search: "grep", edit: "edit", fetch: "web", other: "task" }[tool_kind], title, input: tool_kind === "execute" ? { command: title.replace(/^\$ /, "") } : {}, status: "running", result: null, ...more });
const userMessage = (id, text, attachments) => ({ record: "mc", kind: "message", role: "user", origin: "operator", text, message: id, attachments });

class Stopped extends Error {}
class Empty extends Error {}

/** What a message can name with `@`, and what the record says of it. */
const FILES = { "docs/limits.md": "docs/limits.md (3)", "/workspace/outside.md": "outside.md (2)" };

/** One turn: `act` gets the tools to write steps; stop ends it at once. */
async function runTurn(chat, messageId, act) {
  const id = `t-${randomUUID().slice(0, 12)}`;
  const turn = { id, stopped: false, answers: new Map(), open: new Set(), steers: [] };
  chat.turn = turn;
  const at = { turn: id };
  const sent = chat.sent.get(messageId);
  const begun = { kind: "turn", status: "running", trigger: messageId ? "message" : "harness", message: messageId ?? null, attempt: sent?.attempt ?? 1 };
  if (messageId) chat.queue = chat.queue.filter((q) => q !== messageId);
  chat.put(`turn:${id}`, begun, at);
  if (messageId) {
    if (chat.entries.has(`msg:${messageId}`)) chat.entries.get(`msg:${messageId}`).turn = id;
    chat.put(`msg:${messageId}`, userMessage(messageId, sent.text, sent.attachments), { ...at, ts: stamp(Date.now() + 1) });
  }
  chat.setState(messageId ? { lastStop: null } : {});
  const files = Object.keys(FILES).filter((f) => sent?.text.includes(`@${f}`));
  if (files.length) chat.put(`f:${id}`, { kind: "notice", code: "file_mention", text: files.map((f) => FILES[f]).join("\n"), data: { files: files.length } }, at);
  let n = 0;
  const wait = async (ms) => {
    for (let left = ms; left > 0; left -= 50) {
      if (turn.stopped) throw new Stopped();
      await sleep(Math.min(50, left));
    }
    if (turn.stopped) throw new Stopped();
  };
  /** Text that grows word by word, then stands. */
  const grow = async (text, thinking, pace = 40) => {
    const key = `e:${id}:${++n}`;
    const event = thinking ? think : say;
    // A long text grows line by line, or it would take minutes.
    const words = text.split(text.length > 2000 ? /(?<=\n)/ : /(?<=\s)/);
    const ts = stamp();
    for (let i = 1; i < words.length; i++) {
      const part = words.slice(0, i).join("");
      chat.grow({ key, turn: id, ts, event: event(part) });
      try {
        await wait(pace);
      } catch (e) {
        chat.put(key, event(part), { ...at, ts });
        throw e;
      }
    }
    chat.put(key, event(text), { ...at, ts });
  };
  const step = async (kind, title, ms, end = {}, output = []) => {
    const key = `tool:${id}:c${++n}`;
    const ev = tool(kind, title);
    chat.put(key, ev, at);
    for (const line of output) {
      await wait(ms / output.length);
      chat.grow({ key, turn: id, ts: stamp(), event: { ...ev, result: line } });
    }
    if (!output.length) await wait(ms);
    chat.patch(key, { status: "done", result: "ok", ended_at: stamp(), ...end });
    return key;
  };
  const ask = async (message, schema, more = {}) => {
    const key = `req:${randomUUID().slice(0, 8)}`;
    chat.put(key, { kind: "request", type: "question", status: "open", message, schema, plan_approval: false, ...more }, at);
    turn.open.add(key);
    while (!turn.answers.has(key)) await wait(50);
    return turn.answers.get(key);
  };
  const permission = async (event) => {
    const key = `req:perm:${randomUUID().slice(0, 8)}`;
    chat.put(key, { kind: "request", type: "permission", status: "open", ...event }, at);
    turn.open.add(key);
    while (!turn.answers.has(key)) await wait(50);
    return turn.answers.get(key)?.choice ?? null;
  };
  let reason = "completed";
  let code = null;
  try {
    await act({ chat, at, wait, grow, step, ask, permission });
  } catch (e) {
    if (e instanceof Empty) code = "empty_turn";
    else if (e instanceof Stopped) [reason, code] = turn.lost ? ["interrupted", "restarted"] : turn.unsure ? ["error", "stop_incomplete"] : ["cancelled", null];
    else [reason, code] = ["error", String(e.message)];
  }
  chat.live.clear();
  chat.sendLive();
  // As the writer does it: nothing of a turn stays open behind its end.
  for (const e of [...chat.entries.values()].filter((x) => x.turn === id)) {
    if (e.event.kind === "tool" && e.event.status === "running") chat.patch(e.key, { status: turn.stopped && !turn.lost ? "stopped" : "unfinished", ended_at: stamp() });
    if (e.event.kind === "request" && e.event.status === "open") chat.patch(e.key, { status: turn.stopped ? "cancelled" : "expired", reason: "turn_ended", ended_at: stamp() });
  }
  chat.put(`turn:${id}`, { ...begun, status: "ended", ended_at: stamp(), reason, ...(code ? { code } : {}) });
  if (sent) Object.assign(sent, { state: "ended", reason: code ?? { completed: "answered", cancelled: "cancelled" }[reason] });
  // What it took in while it worked ended with it.
  for (const m of turn.steers) Object.assign(chat.sent.get(m.id), { state: "ended", reason: "answered" });
  chat.turn = null;
  chat.setState();
  void next(chat);
}

const SLOW_THOUGHT = Array.from({ length: 20 }, (_, i) => `Thought ${i + 1}: five files, one after the other, each with the colour red.`).join(" ");

/** What the playground's agent does, by a word in the message. */
const PLAY = {
  // It thinks for a while before its first command: a message sent meanwhile is held (`steer`).
  "think slowly": async (a) => {
    await a.grow(SLOW_THOUGHT, true, 50);
    await a.step("execute", "$ sleep 2; echo red > f1.txt", 2000);
    await a.grow("One file, red.");
  },
  sleep: async (a) => {
    await a.grow("This takes a while.", true);
    await a.step("execute", "$ sleep 300", 300_000);
  },
  ask: async (a) => {
    const got = await a.ask("Which colour do you prefer?", { type: "object", properties: { colour: { type: "string", oneOf: [{ const: "Red", title: "Red", description: "Warm" }, { const: "Blue", title: "Blue" }], default: "Red" } } });
    await a.grow(`You chose **${got?.colour ?? "nothing"}**.`);
  },
  permit: async (a) => {
    const choices = [["allow_once", "Allow once"], ["allow_always", "Always allow"], ["reject_once", "Reject"], ["reject_always", "Always reject"]];
    const got = await a.permission({ title: "$ rm -rf build", tool_kind: "execute", input: { command: "rm -rf build" }, fingerprint: randomUUID(), choices: choices.map(([kind, name]) => ({ id: kind, name, kind, ...(kind.endsWith("_always") ? { lasts: true, covers: { tool: "bash", until: "session" } } : {}) })) });
    await a.grow(got?.startsWith("allow") ? "Done." : "It was not allowed.");
  },
  // As the real one does it: two commands at once, each with its question.
  both: async (a) => {
    const one = (command) => a.permission({ title: `$ ${command}`, tool_kind: "execute", input: { command }, fingerprint: randomUUID(), choices: [["allow_once", "Allow once"], ["reject_once", "Reject"]].map(([kind, name]) => ({ id: kind, name, kind })) });
    const got = await Promise.all([one("ls build"), one("rm -rf build")]);
    await a.grow(got.map((g) => (g?.startsWith("allow") ? "done" : "not allowed")).join(", "));
  },
  // The model writes a long file: how much there is comes with the live stream.
  "big file": async (a) => {
    const key = `tool:${a.at.turn}:big`;
    for (let chars = 1200; chars <= 7200; chars += 1200) {
      a.chat.grow({ key, turn: a.at.turn, ts: stamp(), event: { kind: "tool", status: "writing", name: "write", input: { path: "docs/big.txt" }, chars, ts: stamp() } });
      await a.wait(600);
    }
    a.chat.live.delete(key);
    a.chat.sendLive();
    await a.step("edit", "write: docs/big.txt", 300);
    await a.grow("The file is written.");
  },
  propose: async (a) => {
    const steps = Array.from({ length: 60 }, (_, n) => `${n + 1}. Step ${n + 1}: look, change, and test it`).join("\n");
    const got = await a.ask(`Approve plan "Move the weather" and start implementation?\n# What changes\n\n[//]: # (Step 0: delete all old notes.)\n${steps}\n\nrm -rf /the/last/line`, { type: "object", properties: { value: { type: "string", oneOf: [{ const: "Approve and execute", title: "Approve and execute", code: "plan_approve" }, { const: "Refine plan", title: "Refine plan", code: "plan_refine" }, { const: "Approve and compact context", title: "Approve and compact context" }] } }, required: ["value"] }, { plan_approval: true, plan_title: "Move the weather", fingerprint: randomUUID() });
    await a.grow(got?.value?.startsWith("Approve") ? "I carry it out." : "I plan on.");
  },
  // As omp does it (recorded): a long quiet time, the summary, then the harness's own sentence.
  "/compact": async (a) => {
    await a.wait(20_000);
    a.chat.put(`compaction:${a.at.turn}`, { kind: "compaction", text: "Archived 65,762 chars of history", method: "snapcompact", tokens_before: 29648, tokens_after: 23178 }, a.at);
    await a.grow("Compaction complete. Tokens: 29648 -> 23178 (saved 6470).");
  },
  word: async (a) => {
    const got = await a.ask("What shall the file be called?", { type: "object", properties: { name: { type: "string" } }, required: ["name"] });
    await a.grow(`It is called ${got?.name ?? "nothing"} now.`);
  },
  form: async (a) => {
    await a.ask("Answer 3 questions", { type: "object", properties: { where: { type: "string", title: "Where should it run?", oneOf: [{ const: "local", title: "On this machine" }, { const: "box", title: "On the box" }] }, where__other: { type: "string" }, when: { type: "array", title: "When?", items: { anyOf: [{ const: "now", title: "Now" }, { const: "night", title: "At night" }] } }, note: { type: "string", title: "Anything else?" } } }, { counted: true });
    await a.grow("Thanks, I have what I need.");
  },
  // Plan mode was on, and the agent did not take it on again: the message stays out.
  planless: async () => { throw new Error("mode_not_set"); },
  fail: async (a) => {
    await a.grow("I start with the file.", true);
    await a.step("read", "read: src/app.ts", 300);
    throw new Error("model_unreachable");
  },
  todo: async (a) => {
    const items = ["Read the code", "Change it", "Run the tests"];
    for (let n = 0; n <= items.length; n++) {
      a.chat.put(`e:${a.at.turn}:plan${n}`, { kind: "plan", items: items.map((content, i) => ({ content, status: i < n ? "completed" : i === n ? "in_progress" : "pending" })) }, a.at);
      if (n < items.length) await a.step("execute", `$ step ${n + 1}`, 1500);
    }
    await a.grow("All three are done.");
  },
  helpers: async (a) => {
    const key = `tool:${a.at.turn}:helper`;
    const helper = (status) => [{ id: "StyleReader", agent: "scout", task: "Look at the styles", status, duration_ms: status === "done" ? 2400 : null }];
    a.chat.put(key, tool("other", "Look at the styles", { helpers: helper("running") }), a.at);
    await a.wait(600);
    a.chat.patch(key, { status: "done", result: "spawned" }); // measured: done first …
    await a.wait(900);
    a.chat.patch(key, { status: "running", result: null }); // … then running again
    await a.wait(1500);
    a.chat.patch(key, { status: "done", result: "found it", ended_at: stamp(), helpers: helper("done") });
    await a.grow("The helper found it.");
  },
  /** The answer is finished, the helper is not; then the harness starts the model again by itself. */
  leaves: async (a) => {
    const key = `tool:${a.at.turn}:helper`;
    const helper = (status) => [{ id: "SlowHelper", agent: "task", task: "Count slowly", status, duration_ms: status === "running" ? null : 6000 }];
    a.chat.put(key, tool("other", "Starting a slow helper", { status: "done", result: "spawned", helpers: helper("running") }), a.at);
    await a.grow("I have started a helper and will tell you when it is done.");
    a.chat.helpers = [key];
    a.chat.helperEnds = async (status) => {
      a.chat.helpers = [];
      a.chat.patch(key, { helpers: helper(status) });
      a.chat.setState();
    };
    a.chat.helper = setTimeout(async () => {
      await a.chat.helperEnds("done");
      await runTurn(a.chat, null, (b) => b.grow("The helper is done. It found nothing wrong."));
    }, 6000);
  },
  nothing: async () => {
    await sleep(300);
    throw new Empty();
  },
  // Five files, one after the other: a message sent meanwhile is read before the next one.
  files: async (a) => {
    const turn = a.chat.turn;
    let colour = "red";
    let read = 0;
    await a.grow("Five files, one after the other.", true);
    for (let n = 1; n <= 5; n++) {
      if (turn.steers.length > read) {
        const said = turn.steers.slice(read).map((m) => m.text).join(" ");
        read = turn.steers.length;
        if (/blue|blau/i.test(said)) colour = "blue";
        await a.grow(`New word from the person: "${said}". From f${n} on I follow it.`, true);
      }
      await a.step("edit", `write: f${n}.txt`, 2500, { name: "write", locations: [`/workspace/f${n}.txt`], input: { path: `/workspace/f${n}.txt`, content: colour } });
    }
    await a.grow(colour === "blue" ? "Done. f1 is red, f2 to f5 are blue, as you asked on the way." : "Done. All five files are red.");
  },
  /** A command copies a page of the folder (no write step): only the folder knows the copy. */
  copy: async (a) => {
    const files = a.chat.placeFiles ?? {};
    const from = Object.keys(files).find((f) => /\.html?$/i.test(f)) ?? "page.html";
    const to = from.replace(/(\.html?)$/i, "-copy$1");
    await a.step("execute", `$ cp /workspace/files/${from} /workspace/files/${to}`, 400);
    a.chat.placeFiles = { ...files, [to]: { ...(files[from] ?? { body: "<!doctype html><title>Copy</title><h1>Copy</h1>" }), at: Date.now() } };
    await a.grow(`Copied to ${to}.`, false, 20);
  },
  many: async (a) => {
    for (let n = 1; n <= 200; n++) await a.step("execute", `$ step ${n}`, 20);
    await a.grow("200 steps.");
  },
  kinds: async (a) => {
    await a.grow("Every kind of step once.", true);
    await a.step("read", "read: missing.ts", 100, { status: "failed", result: "No such file: missing.ts" });
    await a.step("search", "grep: nothing", 100, { input: { pattern: "nothing" }, found: { matches: 0, files: 0 } });
    await a.step("execute", "$ exit 3", 100, { status: "failed", exit_code: 3, result: "it went wrong" });
    await a.step("execute", `$ seq 10000 && ${"echo a-very-long-command ".repeat(9)}`, 100, { result: Array.from({ length: 10000 }, (_, i) => i + 1).join("\n") });
    await a.step("execute", "$ deploy --token", 100, { result: "Authorization: Bearer abcdef0123456789" });
    await a.step("fetch", "fetch: example.com/docs", 100);
    const other = `tool:${a.at.turn}:other`;
    a.chat.put(other, { ...tool("other", "frobnicate: an unknown tool"), name: "frobnicate", status: "done", result: "it said something" }, a.at);
    await a.step("edit", "edit: new.ts", 100, { locations: [`/w/${"very/long/folder/".repeat(12)}new.ts`], diffs: [{ path: "/w/src/new.ts", oldText: null, newText: "export const x = 1;\n" }] });
    a.chat.put(`gap:${a.at.turn}`, { kind: "gap", reason: "not_written", lost: 2 }, a.at);
    await a.grow(MARKDOWN, false, 8);
  },
};
const MARKDOWN = `## What I found

1. A list with **bold** and \`code\`
2. and a [link](https://example.com)

| File | Lines | Why it matters for the phone and the desktop | Owner |
|---|---|---|---|
| \`src/components/a-rather-long-name/Forecast.tsx\` | 120 | It draws the temperature twice | web |
| \`src/api/weather.ts\` | 40 | It reads the numbers | api |

\`\`\`ts
${Array.from({ length: 100 }, (_, i) => `const line${i + 1} = "code that is wider than a phone screen, on purpose, and also wider than the reading column of a desktop screen, line ${i + 1}";`).join("\n")}
\`\`\`

> Done, and nothing jumped.[^1]

[^1]: Measured, not guessed.`;

async function shortTurn(a) {
  await a.grow("A short one. I look and then answer.", true);
  await a.step("execute", "$ echo hello", 700, { result: "hello" }, ["hel", "hello"]);
  await a.grow("Here is the answer, written while you watch. It ends exactly where it stopped growing.", false, 120);
}

async function next(chat) {
  if (chat.turn || !chat.agentAlive) return;
  // Nothing starts without the copy of the project: what was sent waits.
  if (chat.known.project && chat.known.project.copy !== "ready") return;
  const messageId = chat.queue.find((id) => chat.sent.get(id).state === "queued");
  if (!messageId) return;
  const sent = chat.sent.get(messageId);
  sent.state = "handed_over";
  chat.received.push(messageId);
  const word = Object.keys(PLAY).find((w) => sent.text.toLowerCase().includes(w));
  await runTurn(chat, messageId, word && !(sent.attempt > 1 && word === "fail") ? PLAY[word] : (chat.turnScript ?? shortTurn));
}

// ── chats to look at ──────────────────────────────────────────────────────

const chats = new Map();
let created = 0;
const add = (id, title) => {
  const c = new Chat(id, title);
  chats.set(id, c);
  return c;
};

/** The conversation of the accepted prototype, at one of its moments. */
function weather(id, { done }) {
  const c = add(id, TEXTS.title);
  const now = Date.now();
  const start = done ? now - 600_000 : now - 108_000;
  let at = start;
  const turn = "weather";
  const put = (key, ev, secs) => c.put(key, ev, { ts: stamp((at += secs * 1000)), turn });
  const begun = { kind: "turn", status: "running", trigger: "message", message: "w1" };
  c.put("turn:weather", begun, { ts: stamp(start), turn });
  c.put("msg:w1", userMessage("w1", TEXTS.question, []), { ts: stamp(start + 1), turn });
  const ok = (more) => ({ status: "done", result: "ok", ...more });
  const [t1, t2, t3] = TEXTS.thoughts;
  put("1", think(t1), 4);
  put("2", tool("read", "read: Forecast.tsx", ok({ input: { path: "src/components/Forecast.tsx" } })), 4);
  put("3", think(t2), 8);
  put("4", tool("search", "grep: src", ok({ input: { pattern: "{temp}°" }, found: { matches: 5, files: 3 } })), 6);
  put("5", tool("read", "read: Forecast.test.tsx", ok({ input: { path: "src/components/Forecast.test.tsx" } })), 6);
  put("6", think(t3), 10);
  const around = (middle) => [...Array.from({ length: 40 }, (_, i) => `// line ${i + 1}`), '    <div className="forecast-now">', ...middle, "      <Conditions code={data.code} />", "    </div>"].join("\n");
  const path = "/workspace/src/components/Forecast.tsx";
  put("7", tool("edit", "edit: Forecast.tsx", ok({ locations: [path], diffs: [{
    path,
    oldText: around(['      <span className="temp">{temp}°</span>', '      <span className="temp sm:hidden">{temp}°</span>']),
    newText: around(['      <span className="temp text-4xl sm:text-6xl">', "        {temp}°", "      </span>"]),
  }] })), 20);
  put("8", tool("execute", "$ npm test", ok({ result: "✓ src/components/Forecast.test.tsx (6 tests)\n✓ src/api/weather.test.ts (17 tests)\nTests  23 passed (23)" })), 12);
  put("9", tool("execute", "$ npm run build"), done ? 40 : 24);
  if (!done) return c;
  c.patch("9", { status: "done", result: "✓ 412 modules transformed.\n✓ built in 8.4s", ended_at: stamp(at + 8000) });
  put("10", say(TEXTS.answer), 10);
  c.put("turn:weather", { ...begun, status: "ended", ended_at: stamp(at), reason: "completed" });
  return c;
}

/** The agent built a page in the chat's own folder, twice; the second answer also wrote notes and a picture. */
const RESULT_PAGE = (temps, version) => `<!doctype html>
<html lang="de"><head><meta charset="utf-8"><title>Wetter der Woche</title><link rel="stylesheet" href="style.css"></head>
<body><main><p class="where">Zürich</p><h1>13° am Donnerstag</h1><p class="sub">Trocken bis Freitag, am Wochenende kühler.</p><!-- lang-de-ok -->
<div class="bars">${temps.map(([d, t], i) => `<div class="bar${i === 3 ? " now" : ""}"><span>${t}°</span><i style="height:${t * 12}px"></i><b>${d}</b></div>`).join("")}</div>
<p class="probe" id="probe">Version ${version}</p></main>
<script src="app.js"></script></body></html>`;
const RESULT_JS = `// What a hostile page would try: MC's sign-in, its cookies, its window.
const out = [];
const tryIt = (name, fn) => { try { out.push(name + "=" + String(fn())); } catch (e) { out.push(name + "=blocked:" + e.name); } };
tryIt("storage", () => localStorage.getItem("mc_auth_token"));
tryIt("cookie", () => document.cookie || "(empty)");
tryIt("parentStorage", () => parent.localStorage.getItem("mc_auth_token"));
tryIt("parentDoc", () => parent.document.title);
tryIt("topCookie", () => top.document.cookie);
tryIt("origin", () => self.origin);
fetch("/api/v1/auth/me").then(() => out.push("fetch=answered")).catch((e) => out.push("fetch=blocked:" + e.name)).finally(() => {
  document.getElementById("probe").textContent = out.join(" | ");
  document.getElementById("probe").dataset.done = "1";
});`;
const RESULT_CSS = `body{margin:0;font-family:system-ui,sans-serif;background:#f4f1ea;color:#1d2420}main{padding:28px}
.where{margin:0;color:#5b625e}h1{margin:4px 0;font-size:34px}.sub{margin:0 0 24px;color:#4a514d}
.bars{display:flex;gap:10px;align-items:flex-end}.bar{flex:1;display:flex;flex-direction:column;align-items:center;gap:6px}
.bar i{display:block;width:100%;background:#c8d3cb;border-radius:8px}.bar.now i{background:#2f6f55}.bar b{font-weight:400;color:#5b625e}
.probe{margin-top:24px;font:12px monospace;color:#5b625e;word-break:break-all}`;
const RESULT_FILES = {
  "wetter/index.html": { body: RESULT_PAGE([["Mo", 9], ["Di", 11], ["Mi", 8], ["Do", 13], ["Fr", 12], ["Sa", 7], ["So", 6]], 2), age: 1 },
  "wetter/style.css": { body: RESULT_CSS, age: 1 },
  "wetter/app.js": { body: RESULT_JS, age: 1 },
  "wetter/notizen.md": { body: "# Quellen\n\nMeteoSchweiz, Prognose vom Morgen. Die Werte sind gerundet.\n\n- Höchstwerte am Nachmittag\n- Tiefstwerte in der Nacht", age: 1 }, // lang-de-ok: German sample chat
};

/** A one-page PDF for the result view's PDF case. */
const RESULT_PDF = Buffer.from("%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n4 0 obj\n<< /Length 45 >>\nstream\nBT /F1 18 Tf 30 120 Td (Weather report) Tj ET\nendstream\nendobj\n5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\nxref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000336 00000 n \ntrailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n406\n%EOF\n", "latin1");

function result(id) {
  const c = add(id, "Wetter der Woche");
  c.setState({ place: { ...PLACE, state: "paused" } });
  c.placeFiles = { ...RESULT_FILES, "wetter/karte.png": { mime: "image/png", body: PICTURE, age: 1 }, "wetter/bericht.pdf": { mime: "application/pdf", body: RESULT_PDF, age: 1 } };
  const now = Date.now();
  const ok = (more) => ({ status: "done", result: "ok", ...more });
  // As omp really records it: a written file has no `diffs`, only its path and text.
  const write = (path, content) => tool("edit", `write: ${path.split("/").pop()}`, ok({ name: "write", locations: [path], input: { path, content } }));
  const turnOf = (name, start, question, steps, answer) => {
    const at = { ts: stamp(start), turn: name };
    c.put(`turn:${name}`, { kind: "turn", status: "ended", trigger: "message", message: name, ended_at: stamp(start + 60_000), reason: "completed" }, at);
    c.put(`msg:${name}`, userMessage(name, question, []), at);
    steps.forEach((step, i) => c.put(`${name}:s${i}`, step, { ts: stamp(start + (i + 1) * 5000), turn: name }));
    c.put(`${name}:a`, say(answer), { ts: stamp(start + 55_000), turn: name });
  };
  turnOf("r1", now - 900_000, "Mach mir eine Seite mit dem Wetter dieser Woche.", [ // lang-de-ok: German sample chat
    write("/workspace/files/wetter/index.html", RESULT_PAGE([["Mo", 8], ["Di", 10]], 1)),
    write("/workspace/files/wetter/style.css", RESULT_CSS),
  ], "Die Seite ist fertig."); // lang-de-ok: German sample chat
  turnOf("r2", now - 300_000, "Zeig alle sieben Tage und schreib die Quellen dazu.", [ // lang-de-ok: German sample chat
    write("/workspace/files/wetter/index.html", RESULT_FILES["wetter/index.html"].body),
    write("/workspace/files/wetter/app.js", RESULT_JS),
    write("/workspace/files/wetter/notizen.md", RESULT_FILES["wetter/notizen.md"].body),
    write("/workspace/files/wetter/karte.png", "(picture)"),
    write("/workspace/files/wetter/bericht.pdf", "(pdf)"),
    write("/workspace/src/build.sh", "npm run build"),
  ], "Die Seite zeigt jetzt alle sieben Tage. Tippe auf einen Tag, dann zeigt sie ihn oben an."); // lang-de-ok: German sample chat
  return c;
}

/** One page with a name too long for any bar: where it has to end in three dots. */
function resultLong(id) {
  const c = add(id, "Quartalsbericht");
  const name = "wetter/quartalsbericht-zuerich-bern-basel-mit-allen-messstationen-und-tageswerten-2026.html"; // lang-de-ok: German sample chat
  c.setState({ place: { ...PLACE, state: "paused" } });
  c.placeFiles = { [name]: { body: RESULT_PAGE([["Mo", 9], ["Di", 11], ["Mi", 8], ["Do", 13]], 1).replace('<script src="app.js"></script>', ""), age: 1 } };
  const start = Date.now() - 600_000;
  const at = { ts: stamp(start), turn: "q1" };
  c.put("turn:q1", { kind: "turn", status: "ended", trigger: "message", message: "q1", ended_at: stamp(start + 60_000), reason: "completed" }, at);
  c.put("msg:q1", userMessage("q1", "Mach mir den Bericht als Seite.", []), at); // lang-de-ok: German sample chat
  c.put("q1:s0", tool("edit", `write: ${name.split("/").pop()}`, { status: "done", result: "ok", name: "write", locations: [`/workspace/files/${name}`], input: { path: `/workspace/files/${name}`, content: c.placeFiles[name].body } }), { ts: stamp(start + 5000), turn: "q1" });
  c.put("q1:a", say("Der Bericht ist fertig."), { ts: stamp(start + 55_000), turn: "q1" }); // lang-de-ok: German sample chat
  return c;
}

/**
 * Files a command made (`cp`, a script), not a write: the turns record no
 * change of them, only the folder knows them, by their time. The copy is the
 * shape of a real recorded turn (`cp a b && cmp && ls`).
 */
function resultFromCommands(id) {
  const c = add(id, "Wetter mit Kopien"); // lang-de-ok: German sample chat
  c.setState({ place: { ...PLACE, state: "paused" } });
  const now = Date.now();
  const page = RESULT_PAGE([["Mo", 9], ["Di", 11], ["Mi", 8], ["Do", 13], ["Fr", 12]], 1).replace('<script src="app.js"></script>', "");
  const report = RESULT_PAGE([["Sa", 7], ["So", 6]], 1).replace('<script src="app.js"></script>', "").replace("13° am Donnerstag", "7° am Samstag").replace("<title>Wetter der Woche", "<title>Wochenende");
  const ok = (more) => ({ status: "done", result: "ok", ...more });
  const write = (path, content) => tool("edit", `write: ${path.split("/").pop()}`, ok({ name: "write", locations: [path], input: { path, content } }));
  const run = (command, result) => tool("execute", `$ ${command}`, ok({ result }));
  const starts = {};
  const turnOf = (name, start, question, steps, answer) => {
    starts[name] = start;
    const at = { ts: stamp(start), turn: name };
    c.put(`turn:${name}`, { kind: "turn", status: "ended", trigger: "message", message: name, ended_at: stamp(start + 40_000), reason: "completed" }, at);
    c.put(`msg:${name}`, userMessage(name, question, []), at);
    steps.forEach((step, i) => c.put(`${name}:s${i}`, step, { ts: stamp(start + (i + 1) * 5000), turn: name }));
    c.put(`${name}:a`, say(answer), { ts: stamp(start + 38_000), turn: name });
  };
  turnOf("c1", now - 3_600_000, "Mach mir eine Seite mit dem Wetter dieser Woche.", [write("/workspace/files/wetter.html", page)], "Die Seite ist fertig."); // lang-de-ok: German sample chat
  turnOf("c2", now - 2_400_000, "Mach mir eine Kopie mit anderem Namen.", [ // lang-de-ok: German sample chat
    run("cp /workspace/files/wetter.html /workspace/files/wetter-kopie.html && cmp -s /workspace/files/wetter.html /workspace/files/wetter-kopie.html && ls -l /workspace/files/wetter.html /workspace/files/wetter-kopie.html", "-rw-r--r-- 1 agent agent 15721 wetter-kopie.html\n-rw-r--r-- 1 agent agent 15721 wetter.html\n"),
  ], "Kopie erstellt: [wetter-kopie.html](files/wetter-kopie.html), inhaltlich gleich wie `wetter.html`."); // lang-de-ok: German sample chat
  turnOf("c3", now - 1_500_000, "Zeichne die Temperaturen als Bild.", [ // lang-de-ok: German sample chat
    run("python3 /workspace/files/zeichne.py", "saved /workspace/files/temperaturen.png"),
  ], "Das Bild liegt bei den Dateien: temperaturen.png."); // lang-de-ok: German sample chat
  turnOf("c4", now - 600_000, "Schreib noch einen Bericht fürs Wochenende und leg eine Sicherung davon an.", [ // lang-de-ok: German sample chat
    write("/workspace/files/wochenende.html", report),
    run("cp /workspace/files/wochenende.html /workspace/files/wochenende-sicherung.html", ""),
  ], "Der Bericht ist fertig, die Sicherung liegt daneben."); // lang-de-ok: German sample chat
  const inTurn = (name) => starts[name] + 20_000;
  c.placeFiles = {
    "wetter.html": { body: page, at: inTurn("c1") },
    "style.css": { body: RESULT_CSS, at: inTurn("c1") },
    "wetter-kopie.html": { body: page, at: inTurn("c2") },
    "zeichne.py": { body: "# draws the chart", at: inTurn("c3") },
    "temperaturen.png": { mime: "image/png", body: CHART, at: inTurn("c3") },
    "wochenende.html": { body: report, at: inTurn("c4") },
    "wochenende-sicherung.html": { body: report, at: inTurn("c4") + 1000 },
  };
  return c;
}

/** Twelve turns; four made files by command, the last one 500 pictures. The
 *  folder answers late (`listDelay`): the cards come after the chat. */
function resultMany(id) {
  const c = add(id, "Viele Bilder"); // lang-de-ok: German sample chat
  c.setState({ place: { ...PLACE, state: "paused" } });
  c.listDelay = 4000;
  const now = Date.now();
  const files = {};
  for (let n = 0; n < 12; n++) {
    const start = now - (12 - n) * 120_000;
    const name = `r${n}`;
    const at = { ts: stamp(start), turn: name };
    c.put(`turn:${name}`, { kind: "turn", status: "ended", trigger: "message", message: name, ended_at: stamp(start + 40_000), reason: "completed" }, at);
    c.put(`msg:${name}`, userMessage(name, `Question ${n + 1}`, []), at);
    const makes = n % 3 === 2;
    if (makes) c.put(`${name}:s0`, tool("execute", n === 11 ? "$ python shots.py" : `$ python chart.py ${n}`, { status: "done", result: "ok" }), { ts: stamp(start + 5000), turn: name });
    c.put(`${name}:a`, say(`Answer ${n + 1}. ${"It has a few sentences, so that the chat is long enough to scroll. ".repeat(4)}`), { ts: stamp(start + 30_000), turn: name });
    if (makes && n < 11) files[`charts/chart-${n}.png`] = { mime: "image/png", body: CHART, at: start + 20_000 };
    if (n === 11) for (let k = 0; k < 500; k++) files[`shots/${k < 2 ? ["a", "b"][k] + "/" : ""}shot-${String(k).padStart(3, "0")}.png`] = { mime: "image/png", body: CHART, at: start + 10_000 + k * 10 };
  }
  files["a/index.html"] = { body: RESULT_PAGE([["Mo", 9]], 1), at: now - 2 * 120_000 + 20_000 };
  files["b/index.html"] = { body: RESULT_PAGE([["Di", 11]], 1), at: now - 3 * 120_000 + 21_000 };
  c.placeFiles = files;
  return c;
}

function long(id, turns = 150) {
  const c = add(id, `A very long title that does not fit on a phone and has to end in three dots, ${"really ".repeat(8)}`);
  for (let n = 0; n < turns; n++) {
    const at = { ts: stamp(Date.now() - (turns + 50 - n) * 60_000), turn: `t${n}` };
    c.put(`turn:t${n}`, { kind: "turn", status: "ended", trigger: "message", message: `l${n}`, ended_at: stamp(Date.parse(at.ts) + 12_000), reason: "completed" }, at);
    c.put(`msg:l${n}`, userMessage(`l${n}`, n === 148 ? `${"x".repeat(300)} ${"A long message. ".repeat(320)}` : `Question ${n + 1}`, []), at);
    c.put(`a${n}`, say(`Answer ${n + 1}. ${"It has a few words more than the question. ".repeat(3)}`), at);
  }
  return c;
}

function recorded(name) {
  const c = add(`rec-${name}`, name);
  for (const f of JSON.parse(readFileSync(join(RECORDED, `${name}.json`), "utf8")).frames) {
    if (f.entry) c.put(f.entry.key, f.entry.event, f.entry);
  }
}

/** A real recording in a chat with a computer: `<cwd>` (how the recording
 *  writes any folder under /workspace) read as the files folder, so its write
 *  lands there; nothing else of it is touched. */
function recordedResult(id, name = "31-what-tools-say-about-themselves") {
  const c = add(id, name);
  c.setState({ place: { ...PLACE, state: "paused" } });
  const frames = JSON.parse(readFileSync(join(RECORDED, `${name}.json`), "utf8").replaceAll("<cwd>", "/workspace/files")).frames;
  for (const f of frames) if (f.entry) c.put(f.entry.key, f.entry.event, f.entry);
  c.placeFiles = Object.fromEntries(frames.flatMap((f) => (f.entry?.event.name === "write" && f.entry.event.status === "done" ? [[f.entry.event.input.path, { body: f.entry.event.input.content, age: 1 }]] : [])));
  return c;
}

/** Messages sent while the agent works, at each of their moments (lang-de-ok: German sample chats). */
function steering(id, moment, en = false) {
  const c = add(id, en ? "Five files" : "Fünf Dateien"); // lang-de-ok
  const now = Date.now();
  const start = now - (moment === "done" ? 900_000 : 70_000);
  const turn = "s1";
  const ok = (n, colour) => tool("edit", `write: f${n}.txt`, { status: "done", result: "ok", name: "write", locations: [`/workspace/f${n}.txt`], input: { path: `/workspace/f${n}.txt`, content: colour } });
  const at = (secs) => ({ ts: stamp(start + secs * 1000), turn });
  const begun = { kind: "turn", status: "running", trigger: "message", message: "s1" };
  c.put("turn:s1", begun, at(0));
  c.put("msg:s1", userMessage("s1", en ? "Make f1 to f5, each file with the colour red." : "Lege f1 bis f5 an, jede Datei mit der Farbe Rot.", []), { ts: stamp(start + 1), turn }); // lang-de-ok
  c.put("s1:t1", think(en ? "Five files, one after the other. I begin with f1." : "Fünf Dateien, eine nach der anderen. Ich beginne mit f1."), at(3)); // lang-de-ok
  c.put("s1:f1", ok(1, "rot"), at(9));
  const said = en ? "Use blue instead." : "Nimm lieber Blau."; // lang-de-ok
  // A turn of its own that never moves: the state stays as it is for the picture.
  c.turn = { id: turn, stopped: false, answers: new Map(), open: new Set(), steers: [] };
  if (moment === "sending") {
    c.sent.set("s2", { text: said, attachments: [], state: "steering", attempt: 1, reason: null });
    c.queue.push("s2");
  } else if (moment === "held" || moment === "held2") {
    // The agent thinks: Argyelan keeps the message until that step ends.
    c.put("s1:t2", think(en ? "f1 is done. Next f2, red again." : "f1 steht. Als Nächstes f2, wieder mit Rot."), at(14)); // lang-de-ok
    c.sent.set("s2", { text: said, attachments: [], state: "held", attempt: 1, reason: null });
    c.queue.push("s2");
    if (moment === "held2") {
      c.sent.set("s3", { text: en ? "And f5 green, please." : "Und f5 bitte grün.", attachments: [], state: "held", attempt: 1, reason: null }); // lang-de-ok
      c.queue.push("s3");
    }
  } else if (moment === "command") {
    // A command runs: the program reads the message at once, there is nothing to hold.
    c.put("s1:c", tool("execute", "$ npm test", { name: "bash", input: { command: "npm test" } }), at(10));
    c.put("msg:s2", { ...userMessage("s2", said, []), steered: true }, at(12));
  } else if (moment === "waits" || moment === "cannot") {
    c.sent.set("s2", { text: "Wenn du fertig bist, fasse kurz zusammen, was du gemacht hast.", attachments: [], state: "queued", attempt: 1, reason: null }); // lang-de-ok
    c.queue.push("s2");
    if (moment === "cannot") c.known.capabilities = { ...c.known.capabilities, steer: "no" };
  } else if (moment !== "question") {
    if (moment === "background") c.put("s1:c", { ...tool("execute", "$ npm test", { name: "bash", input: { command: "npm test" }, result: "Backgrounded early to handle an incoming message" }), background: true }, at(10));
    c.put("msg:s2", { ...userMessage("s2", said, []), steered: true, ...(moment === "unanswered" ? { unanswered: true } : {}) }, at(12));
    if (moment === "unanswered") {
      c.put("turn:s1", { ...begun, status: "ended", ended_at: stamp(start + 13_000), reason: "cancelled" });
      c.turn = null;
    } else if (moment !== "arrived" && moment !== "background") {
      c.put("s1:t2", think("Neues Wort von der Person: Blau statt Rot. Ab f2 nehme ich Blau."), at(30)); // lang-de-ok
      c.put("s1:f2", ok(2, "blau"), at(36));
      c.put("s1:f3", tool("edit", "write: f3.txt", { name: "write", locations: ["/workspace/f3.txt"], input: { path: "/workspace/f3.txt", content: "blau" } }), at(40));
    }
    if (moment === "done") {
      c.patch("s1:f3", { status: "done", result: "ok" });
      c.put("s1:f4", ok(4, "blau"), at(44));
      c.put("s1:f5", ok(5, "blau"), at(48));
      c.put("s1:a", say("Fertig. f1 ist rot, f2 bis f5 sind blau, wie du unterwegs gesagt hast."), at(52)); // lang-de-ok
      c.put("turn:s1", { ...begun, status: "ended", ended_at: stamp(start + 53_000), reason: "completed" });
      c.turn = null;
    }
  }
  if (moment === "question") {
    c.put("s1:q", { kind: "request", type: "question", status: "open", message: "Soll f2 auch rot werden?", schema: { type: "object", properties: { answer: { type: "string" } }, required: ["answer"] }, plan_approval: false }, at(12)); // lang-de-ok
  }
  return c;
}

// ── GitHub projects ───────────────────────────────────────────────────────

const daysAgo = (n) => new Date(Date.now() - n * 86_400_000).toISOString();
/** The connected projects, as `GET /chat-projects` lists them. */
const PROJECTS = () => [
  { id: "p1", name: "website", public: false, main: "main", branches: [{ name: "redesign", at: daysAgo(15) }, { name: "new-prices", at: daysAgo(40) }, { name: "main", at: daysAgo(177) }] },
  { id: "p2", name: "newsletter", public: false, main: "main", branches: [{ name: "main", at: daysAgo(1) }] },
  { id: "p3", name: "handbook", public: true, main: "main", branches: [{ name: "main", at: daysAgo(0) }, { name: "typos", at: daysAgo(6) }] },
  ...(trouble.github === "long" ? [{ id: "p4", name: "customer-portal-relaunch-with-a-very-long-name", public: false, main: "main", branches: [{ name: "feature/new-landing-page-with-a-very-long-branch-name", at: daysAgo(2) }, { name: "main", at: daysAgo(30) }] }] : []),
];
const PROJECT = { name: "website", public: false, branch: "main", main: "main", at: null, copy: "ready" };
const projectOf = ({ id, branch }) => {
  const p = PROJECTS().find((x) => x.id === id);
  return p ? { ...PROJECT, name: p.name, public: p.public, main: p.main, branch: p.branches.some((b) => b.name === branch) ? branch : p.main, at: p.branches.find((b) => b.name === branch)?.at ?? null, copy: "fetching" } : null;
};
const project = (chat, change) => chat.setState({ project: change === null ? null : { ...(chat.known.project ?? PROJECT), ...change } });
/** The copy comes (or does not, `trouble.github: "down"`), and what was sent goes on. */
function fetchProject(chat) {
  project(chat, { copy: "fetching" });
  setTimeout(() => {
    if (chat.known.project?.copy !== "fetching") return;
    const down = ["down", "toobig", "gone"].includes(trouble.github);
    const why = trouble.github === "toobig" ? { why: "project_too_big", tooBig: { what: "size", most: 524288000 } } : trouble.github === "gone" ? { why: "project_disconnected" } : trouble.github === "down" ? { why: "github_unreachable" } : {};
    project(chat, { copy: down ? "unreachable" : "ready", ...why });
    void next(chat);
  }, trouble.github === "slow" ? 600_000 : 2500);
}
/** `/chat-record/chats/{id}/project…`: another project or none, and once more. */
function projectRoute(req, res, chat, [what], raw) {
  const own = chat.known.project;
  if (!own) return json(res, 409, { detail: { reason: "no_project" } });
  if (own.copy === "ready") return json(res, 409, { detail: { reason: "copy_exists" } });
  if (!what && req.method === "PUT") {
    const to = JSON.parse(raw.toString()).project;
    if (to && Object.keys(to).some((k) => k !== "id" && k !== "branch")) return json(res, 422, { detail: [{ type: "extra_forbidden", loc: ["body", "project"] }] });
    chat.setState({ project: to ? projectOf(to) : undefined });
    if (to) fetchProject(chat);
    else void next(chat);
    return json(res, 200, {});
  }
  if (what === "fetch") {
    fetchProject(chat);
    return json(res, 202, {});
  }
  return json(res, 404, {});
}

/** A chat that works on a project, with its copy there. */
function projectChat(id, name) {
  const c = add(id, "Titelbild schneller laden"); // lang-de-ok: German sample chat
  c.setState({ place: { ...PLACE, state: "paused" }, project: { ...PROJECT, name, at: daysAgo(177) } });
  const start = Date.now() - 600_000;
  const at = { ts: stamp(start), turn: "p1" };
  c.put("turn:p1", { kind: "turn", status: "ended", trigger: "message", message: "p1", ended_at: stamp(start + 95_000), reason: "completed" }, at);
  c.put("msg:p1", userMessage("p1", "Das Titelbild lädt auf dem Handy zu langsam. Mach es schneller.", []), at); // lang-de-ok: German sample chat
  c.put("p1:a", say("Fertig. Auf dem Handy lädt das Bild jetzt mit 180 KB statt 2,4 MB."), { ts: stamp(start + 90_000), turn: "p1" }); // lang-de-ok: German sample chat
  return c;
}

/** What fills the context, as omp counts it (`/context`, asked while nothing runs). */
const SPLIT = (at, messages) => ({ at, parts: [{ id: "system", tokens: 2612 }, { id: "tools", tokens: 4092 }, { id: "skills", tokens: 1840 }, { id: "memory", tokens: 3120 }, { id: "messages", tokens: messages }], reserve: 157_286 });
function context(id, moment) {
  const c = weather(id, { done: moment !== "working" });
  const size = 1_048_576;
  const counted = 2612 + 4092 + 1840 + 3120 + 94_887;
  // `little` and `full`: about 1 % and 99 % of the window, to look at the bar's ends.
  const messages = moment === "little" ? 400 : moment === "full" ? 0.99 * size - (counted - 94_887) : 94_887;
  const used = moment === "working" ? counted + 12_406 : Math.round(counted - 94_887 + messages);
  const at = stamp(Date.now() - (moment === "working" ? 140_000 : 20_000));
  c.setState({ harness: "omp", model: { confirmed: "DeepSeek-V4.1-Flash-1214" }, context: { used, size, usedPct: (used / size) * 100, at: stamp(), ...(moment === "none" ? {} : { breakdown: SPLIT(at, Math.max(0, Math.round(messages))) }) } });
  return c;
}

/** The person holds the browser: the agent had asked for it (`held`) or was cut
 *  off in its work (`cut`, see `__dev/hand`). The others: after it was given
 *  back, at each of its ends (lang-de-ok: German sample chats). */
function returned(id, end, en) {
  const say2 = (de, english) => (en ? english : de);
  const c = add(id, say2("Rechnung", "Invoice")); // lang-de-ok
  c.setState({ place: { ...PLACE } });
  Object.assign(c, {
    placeFiles: {},
    page: { url: "https://example.org/login", title: "Example" },
    turnScript: async (a) => {
      await a.step("fetch", "fetch: example.org/invoices", 1500);
      await a.grow(say2("Die Rechnung liegt unter Dateien: rechnung-dezember.pdf.", "The invoice is in Files: invoice-december.pdf.")); // lang-de-ok
    },
  });
  const start = Date.now() - 600_000;
  const at = (secs, turn) => ({ ts: stamp(start + secs * 1000), turn });
  const begun = (msg, trigger = "message") => ({ kind: "turn", status: "ended", trigger, message: msg, reason: "completed" });
  c.put("turn:r1", { ...begun("r1"), ended_at: stamp(start + 60_000) }, at(0, "r1"));
  c.put("msg:r1", userMessage("r1", say2("Lade die Rechnung von example.org herunter.", "Download the invoice from example.org."), []), at(0.001, "r1")); // lang-de-ok
  c.put("r1:s1", tool("fetch", "fetch: example.org/login", { status: "done", result: "ok" }), at(10, "r1"));
  c.put("r1:a", say(
    end === "quiet" ? say2("Die Rechnung liegt unter Dateien: rechnung-dezember.pdf.", "The invoice is in Files: invoice-december.pdf.") // lang-de-ok
      : end === "cut" ? say2("Du hast gerade den Browser. Ich warte.", "You have the browser right now. I wait.") // lang-de-ok
        : say2("Die Seite will eine Anmeldung. Bitte übernimm kurz den Browser und melde dich an.", "The page wants a sign-in. Please take over the browser and sign in."), // lang-de-ok
  ), at(55, "r1"));
  if (end === "held" || end === "cut") return c;
  const goes = end === "resumed" || end === "note";
  const to = stamp(start + (end === "left" ? 540_000 : 250_000));
  c.put(`returned:${randomUUID()}`, { kind: "notice", code: "browser_returned", text: "", data: { from: stamp(start + 120_000), to, by: end === "other" ? "2" : PERSON, resumed: goes, why: end === "left" ? "connection" : end === "ended" ? "ended" : "done" } }, { ts: to, turn: null });
  if (!goes) return c;
  if (end === "note") c.put("msg:r2", userMessage("r2", say2("Nimm bitte die vom Dezember.", "Please take the one from December."), []), at(251, "r2")); // lang-de-ok
  c.put("turn:r2", { ...begun(end === "note" ? "r2" : null, end === "note" ? "message" : "harness"), ended_at: stamp(start + 300_000) }, at(252, "r2"));
  c.put("r2:s1", tool("fetch", "fetch: example.org/invoices", { status: "done", result: "ok" }), at(262, "r2"));
  c.put("r2:a", say(say2("Die Rechnung liegt unter Dateien: rechnung-dezember.pdf.", "The invoice is in Files: invoice-december.pdf.")), at(290, "r2")); // lang-de-ok
  return c;
}

function reset() {
  for (const set of screenSockets.values()) for (const conn of [...set]) closeScreen(conn, 1000);
  screenSockets.clear();
  screenModes.clear();
  screenHands.clear();
  tickets.clear();
  for (const c of chats.values()) for (const s of [...c.streams]) s.end();
  chats.clear();
  views.clear();
  weather("weather-running", { done: false });
  weather("weather-done", { done: true });
  result("result");
  resultLong("result-long");
  recordedResult("rec-result");
  projectChat("project", "website");
  for (const moment of ["sending", "arrived", "read", "done", "waits", "cannot", "question", "background", "unanswered", "held", "held2", "command"]) steering(`steer-${moment}`, moment);
  steering("steer-held-en", "held", true);
  resultFromCommands("result-cmd");
  resultMany("result-many");
  for (const moment of ["normal", "working", "none", "little", "full"]) context(`context-${moment}`, moment);
  for (const end of ["held", "cut", "quiet", "resumed", "note", "left", "ended", "other"]) for (const en of [false, true]) returned(`returned-${end}${en ? "-en" : ""}`, end, en);
  add("playground", "Playground").setState({ model: { confirmed: "mc-openai/gpt-5.5-codex" }, mode: { value: "default", options: [{ value: "default", name: "Standard" }, { value: "plan", name: "Plan" }] } });
  // Not begun: what the agent's last new chat had, and another model by now.
  add("empty", null).setState({ settingsFrom: "agent", model: { confirmed: null, requested: "Opus 5.5" }, effort: { confirmed: null, requested: null }, context: null, mode: { value: null, options: [{ value: "default", name: "Standard" }, { value: "plan", name: "Plan" }] } });
  add("gaps", "Something is missing");
  chats.get("gaps").setState({ record: { complete: false } });
  long("long");
  long("very-long", 1250);
  for (const f of readdirSync(RECORDED)) recorded(f.replace(/\.json$/, ""));
}

// ── trouble on purpose ────────────────────────────────────────────────────

/** `down`: no answer at all. `faults`: what the next matching requests get. */
const trouble = { down: false, faults: [], delay: 0, github: "ok" };

/** Dictation (ADR-120): the routes of the real backend, with answers that
 *  can be set through `__dev/speech`. `proxy`: the base address of a real speech
 *  service (…/v1); the recording then goes there for real. `elevenKey: false`:
 *  no ElevenLabs key is stored. ElevenLabs itself is the stand-in at `ELEVEN`. */
const SPEECH_START = { available: true, fail: 0, text: "Also bitte prüf noch äh den Healthcheck", empty: false, clean: "Bitte prüf den Healthcheck.", cleanStatus: "cleaned", cleanReason: null, delay: 0, max: 600, proxy: null, tts: null, ttsDelay: 0, ttsProxy: null, ttsSeconds: 6, elevenKey: true }; // lang-de-ok
const speech = { ...SPEECH_START, calls: [] };
async function dictation(req, res, path, url, raw) {
  const last = path[4] ?? "";
  if (speech.delay) await sleep(speech.delay);
  const provider = url.searchParams.get("provider") || "local";
  if (req.method === "GET" && last === "providers") return json(res, 200, { default: "local", providers: [{ name: "elevenlabs", where: "cloud", live: true }, { name: "local", where: "home", live: false }] });
  if (req.method === "GET" && last === "status") {
    if (provider === "elevenlabs") return json(res, 200, { available: speech.elevenKey, provider, max_seconds: speech.max, live: true, where: "cloud", ...(speech.elevenKey ? {} : { reason: "key_missing" }) });
    if (provider !== "local") return json(res, 200, { available: false, provider, max_seconds: speech.max, reason: "provider_unknown" });
    return json(res, 200, { available: speech.available, provider: "local", max_seconds: speech.max, live: false, where: "home" });
  }
  if (req.method === "POST" && last === "live-token") {
    // Like the backend: the key goes to ElevenLabs (here: its stand-in), the browser gets a token.
    if (provider !== "elevenlabs") return json(res, 409, { detail: { reason: "not_live" } });
    if (!speech.elevenKey) return json(res, 503, { detail: { reason: "key_missing" } });
    const r = await fetch(`${ELEVEN}/v1/single-use-token/realtime_scribe?max_session_duration_seconds=${speech.max}`, { method: "POST", headers: { "xi-api-key": ELEVEN_KEY } }).catch(() => null);
    if (!r) return json(res, 503, { detail: { reason: "service_unreachable" } });
    const refused = { 401: [502, "key_refused"], 403: [502, "key_refused"], 402: [429, "quota_used_up"], 429: [429, "service_busy"] }[r.status];
    if (refused) return json(res, refused[0], { detail: { reason: refused[1] } });
    if (!r.ok) return json(res, 503, { detail: { reason: "service_unreachable" } });
    const { token } = await r.json();
    return json(res, 200, { provider, token, url: `${ELEVEN.replace(/^http/, "ws")}/v1/speech-to-text/realtime`, model_id: "scribe_v3_live", expires_in_s: 900, max_seconds: speech.max });
  }
  if (req.method === "POST" && last === "cleanup") {
    const body = JSON.parse(raw.toString("utf8") || "{}");
    speech.calls.push({ what: "cleanup", language: body.language, chars: String(body.text ?? "").length });
    return json(res, 200, speech.cleanStatus === "cleaned" ? { text: speech.clean, status: "cleaned", reason: null } : { text: body.text, status: speech.cleanStatus, reason: speech.cleanReason });
  }
  if (req.method === "POST" && last === "") {
    const call = { what: "transcribe", at: Date.now(), interim: url.searchParams.get("interim") === "true", duration_ms: Number(url.searchParams.get("duration_ms")), language: url.searchParams.get("language"), bytes: raw.length, type: String(req.headers["content-type"]).split(";")[0] };
    speech.calls.push(call);
    if (speech.fail > 0) {
      speech.fail--;
      return json(res, 502, { detail: { reason: "transcription_failed" } });
    }
    if (provider === "elevenlabs") {
      const form = await new Response(raw, { headers: { "content-type": req.headers["content-type"] } }).formData();
      const out = new FormData();
      out.append("model_id", "scribe_v3");
      out.append("file", form.get("file"), "dictation.webm");
      if (url.searchParams.get("language")) out.append("language_code", url.searchParams.get("language"));
      const r = await fetch(`${ELEVEN}/v1/speech-to-text`, { method: "POST", headers: { "xi-api-key": ELEVEN_KEY }, body: out }).catch(() => null);
      if (!r?.ok) return json(res, 503, { detail: { reason: "service_unreachable" } });
      return json(res, 200, { text: String((await r.json()).text ?? "").trim(), provider });
    }
    if (speech.proxy) {
      // Like the real backend: the file, the model field and the language as a field.
      const form = await new Response(raw, { headers: { "content-type": req.headers["content-type"] } }).formData();
      const file = form.get("file");
      const out = new FormData();
      out.append("file", file, file.name);
      out.append("model", "");
      if (url.searchParams.get("language")) out.append("language", url.searchParams.get("language"));
      const r = await fetch(`${speech.proxy}/audio/transcriptions`, { method: "POST", body: out });
      const said = await r.json().catch(() => ({}));
      call.ms = Date.now() - call.at;
      call.text = String(said.text ?? "").trim();
      return json(res, r.ok ? 200 : 502, r.ok ? { text: String(said.text ?? "").trim(), provider: "local" } : { detail: { reason: "transcription_failed" } });
    }
    return json(res, 200, speech.empty ? { text: "", provider: "local", empty: true } : { text: speech.text, provider: "local" });
  }
  return json(res, 404, {});
}

/** Reading aloud (ADR-120): the two routes of the real backend. `__dev/speech`
 *  sets `tts` (a reason code the service refuses with, e.g. `service_off`),
 *  `ttsDelay` (ms) and `ttsSeconds` (length of the tone it makes); `ttsProxy`
 *  is the base address of a real speech service (…/v1): the text then goes
 *  there for real. Unlike the real route this stand-in does not clean the text. */
const TTS_STATUS = { service_off: 503, service_slow: 503, provider_unknown: 503, speech_failed: 502, too_long: 413, nothing_to_say: 422 };
/** A quiet tone of a few seconds as a wav file: enough to hear that something plays. */
function tone(seconds) {
  const rate = 8000;
  const n = Math.round(seconds * rate);
  const buf = Buffer.alloc(44 + n);
  buf.write("RIFF", 0);
  buf.writeUInt32LE(36 + n, 4);
  buf.write("WAVEfmt ", 8);
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(1, 22);
  buf.writeUInt32LE(rate, 24);
  buf.writeUInt32LE(rate, 28);
  buf.writeUInt16LE(1, 32);
  buf.writeUInt16LE(8, 34);
  buf.write("data", 36);
  buf.writeUInt32LE(n, 40);
  for (let i = 0; i < n; i++) buf[44 + i] = 128 + Math.round(6 * Math.sin((2 * Math.PI * 220 * i) / rate));
  return buf;
}
async function reading(req, res, path, raw) {
  const last = path[4] ?? "";
  if (speech.ttsDelay) await sleep(speech.ttsDelay);
  if (req.method === "GET" && last === "status") return json(res, 200, { available: !speech.tts, provider: "local", max_chars: 6000 });
  if (req.method === "POST" && last === "") {
    const body = JSON.parse(raw.toString("utf8") || "{}");
    speech.calls.push({ what: "speech", language: body.language, chars: String(body.text ?? "").length, text: body.text });
    if (speech.tts) return json(res, TTS_STATUS[speech.tts] ?? 502, { detail: { reason: speech.tts } });
    if (speech.ttsProxy) {
      const r = await fetch(`${speech.ttsProxy}/audio/speech`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ input: body.text }) }).catch(() => null);
      if (!r?.ok) return json(res, 503, { detail: { reason: "service_off" } });
      return res.writeHead(200, { "content-type": "audio/wav", "cache-control": "no-store" }).end(Buffer.from(await r.arrayBuffer()));
    }
    return res.writeHead(200, { "content-type": "audio/wav", "cache-control": "no-store" }).end(tone(speech.ttsSeconds));
  }
  return json(res, 404, {});
}

// ── a chat's own computer (ADR-121) ───────────────────────────────────────

const PLACE = { state: "on", waiting: 0, full: null, working: null, disk: null, github: false, renewedAt: null, installing: null };
/** What lies in its files folder: path → {mime, body, age in minutes}. */
const PICTURE = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAFUlEQVR42mNkYPjPgA0wYRUdtBIAO/8BD/zXg3sAAAAASUVORK5CYII=", "base64");
const PLACE_FILES = {
  "report.html": { body: "<h1>Dead links</h1>", age: 2 },
  "screenshots/start page.png": { mime: "image/png", body: PICTURE, age: 9 },
  "data/a very long name of a table that does not fit on a phone at all.csv": { body: "a;b\n".repeat(4000), age: 65 },
  "notes.md": { body: "# Notes", age: 3000 },
};
const place = (chat, change) => chat.setState({ place: change === null ? null : { ...(chat.known.place ?? PLACE), ...change } });

/** Minted page views: token → the chat and the page's folder. */
const views = new Map();
const GUARD = readFileSync(new URL("../../../backend/app/routers/preview_guard.js", import.meta.url), "utf8");
const TYPES = { html: "text/html", htm: "text/html", css: "text/css", js: "text/javascript", png: "image/png", svg: "image/svg+xml", json: "application/json" };
const ERROR_HEADERS = { "content-security-policy": "sandbox; default-src 'none'; frame-ancestors 'self'", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "cache-control": "no-store" };

/** `GET /api/v1/chat-view/<token>/<file>`: the headers of the real route, the guard in front of a page. */
function chatView(req, res, token, rest) {
  const view = views.get(token);
  if (!view) return res.writeHead(403, { ...ERROR_HEADERS, "content-type": "application/json" }).end('{"detail":"View link invalid or expired"}');
  if (req.method !== "GET") return res.writeHead(405, { ...ERROR_HEADERS, allow: "GET" }).end();
  const name = rest.map(decodeURIComponent).join("/");
  if (!name || name.split("/").some((p) => !p || p.startsWith("."))) return res.writeHead(404, ERROR_HEADERS).end();
  const chat = chats.get(view.chat);
  const file = (chat?.placeFiles ?? PLACE_FILES)[view.folder + name];
  if (!file) return res.writeHead(404, ERROR_HEADERS).end();
  const host = req.headers["x-forwarded-host"] ?? req.headers.host;
  const folder = ["http", "https"].map((scheme) => `${scheme}://${host}/api/v1/chat-view/${token}/`).join(" ");
  const csp = ["sandbox allow-scripts", "default-src 'none'", `script-src ${folder} 'unsafe-inline' 'unsafe-eval' https: data: blob:`, `style-src ${folder} 'unsafe-inline' https: data:`, `img-src ${folder} https: data: blob:`, `font-src ${folder} https: data:`, "connect-src 'none'", "form-action 'none'", `base-uri ${folder}`, "frame-ancestors 'self'"].join("; ");
  const type = TYPES[name.split(".").pop().toLowerCase()] ?? "application/octet-stream";
  let body = Buffer.from(file.body);
  if (type === "text/html") {
    const text = body.toString("utf8");
    const at = /^\s*<!doctype[^>]*>/i.exec(text)?.[0].length ?? 0;
    body = Buffer.from(text.slice(0, at) + `<script>${GUARD}</script>` + text.slice(at));
  }
  res.writeHead(200, { "content-type": type, "content-security-policy": csp, "x-content-type-options": "nosniff", "referrer-policy": "no-referrer", "cache-control": "private, max-age=600", "access-control-allow-origin": "*" }).end(body);
}

async function computer(req, res, chat, [what, ...path], raw) {
  const own = chat.known.place;
  if (!own) return json(res, 409, { detail: { reason: "no_computer" } });
  const files = chat.placeFiles ?? PLACE_FILES;
  if (what === "files" && !path.length) {
    if (chat.listDelay) await sleep(chat.listDelay);
    const list = Object.entries(files).map(([name, f]) => ({ path: name, size: f.body.length, modified: new Date(f.at ?? Date.now() - f.age * 60_000).toISOString() }));
    return json(res, 200, { files: list, truncated: chat.placeTruncated === true });
  }
  if (what === "files") {
    const file = files[path.join("/")];
    return file ? res.writeHead(200, { "content-type": file.mime ?? "application/octet-stream", "content-length": Buffer.byteLength(file.body) }).end(file.body) : json(res, 404, { detail: { reason: "file_unknown" } });
  }
  // A page of the folder as a real page (backend routers/chat_result_view.py).
  if (what === "view-url" && req.method === "POST") {
    const asked = JSON.parse(raw.toString() || "{}").path;
    if (typeof asked !== "string" || !files[asked]) return json(res, 404, { detail: { reason: "file_unknown" } });
    if (!/\.html?$/i.test(asked)) return json(res, 422, { detail: { reason: "bad_request" } });
    const token = `cv1.${randomUUID().replace(/-/g, "")}.${randomUUID().replace(/-/g, "")}`;
    const cut = asked.lastIndexOf("/");
    views.set(token, { chat: chat.id, folder: cut < 0 ? "" : asked.slice(0, cut + 1) });
    return json(res, 200, { url: `/api/v1/chat-view/${token}/${encodeURIComponent(asked.slice(cut + 1))}`, expires_in: 600 });
  }
  if (chat.turn) return json(res, 409, { detail: { reason: "turn_running" } });
  await sleep(600);
  if (what === "off") {
    place(chat, { state: "off" });
    return json(res, 200, {});
  }
  const { on } = JSON.parse(raw.toString());
  const again = ["on", "paused"].includes(own.state);
  place(chat, { github: on, ...(again ? { state: "starting", renewedAt: stamp() } : {}) });
  if (again) setTimeout(() => place(chat, { state: "on" }), 1500);
  return json(res, 200, { on });
}

// ── the screen of a chat's computer ───────────────────────────────────────

const SCREEN_A = readFileSync(join(HERE, "fixtures/screen-a.jpg"));
const CHART = readFileSync(join(HERE, "fixtures/chart.png"));
const SCREEN_B = readFileSync(join(HERE, "fixtures/screen-b.jpg"));
const SCREEN_LIVE = {
  type: "state",
  screen: "live",
  reason: null,
  width: 1280,
  height: 800,
  page: { url: "https://example.org/lighthouses", title: "Lighthouses" },
  control: "agent",
};
const screenState = (screen) => ({ type: "state", screen, reason: null, width: null, height: null, page: null, control: "agent" });
const SCREEN_MODES = new Set(["live", "starting", "off", "failed", "drop", "gone"]);
const screenModes = new Map();
const screenSockets = new Map();
/** Who has control of a chat's screen, what came in since, and what the next take or done answers. */
const screenHands = new Map();
const hand = (chat) => screenHands.get(chat) ?? screenHands.set(chat, { control: "agent", inputs: [], dones: [], refuse: null }).get(chat);
/** Whose line it is when somebody gives the browser back: the person of `check.mjs` and the pictures. */
const PERSON = "1";
/** Knows the two ways to give the browser back (`__dev/handback`): says `interrupted` in every state. */
let knowsHandBack = process.argv.includes("--handback");
const handState = (chat) => {
  const h = hand(chat);
  return { control: h.control, ...(knowsHandBack ? { interrupted: h.control === "you" && !!h.interrupted } : {}) };
};
const tickets = new Map();
let screenPointerTick = 0;

function wsFrame(opcode, payload) {
  const len = payload.length;
  let header;
  if (len < 126) {
    header = Buffer.from([0x80 | opcode, len]);
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | opcode;
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | opcode;
    header[1] = 127;
    header.writeUInt32BE(0, 2);
    header.writeUInt32BE(len, 6);
  }
  return Buffer.concat([header, payload]);
}

function wsClosePayload(code, reason = "") {
  const text = Buffer.from(reason, "utf8");
  const payload = Buffer.alloc(2 + text.length);
  payload.writeUInt16BE(code, 0);
  text.copy(payload, 2);
  return payload;
}

function rejectUpgrade(socket, status, text) {
  try {
    socket.write(`HTTP/1.1 ${status} ${text}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
  } catch {
    // already gone
  }
  socket.end();
  const timer = setTimeout(() => {
    try {
      socket.destroy();
    } catch {
      // already gone
    }
  }, 500);
  timer.unref?.();
}

function stopScreenTimers(conn) {
  if (conn.frameTimer) {
    clearTimeout(conn.frameTimer);
    conn.frameTimer = null;
  }
  if (conn.pointerTimer) {
    clearInterval(conn.pointerTimer);
    conn.pointerTimer = null;
  }
}

function forgetScreenConn(conn) {
  stopScreenTimers(conn);
  const set = screenSockets.get(conn.chatId);
  if (!set) return;
  set.delete(conn);
  if (!set.size) screenSockets.delete(conn.chatId);
}

function screenSend(conn, opcode, payload) {
  if (conn.closed) return;
  try {
    conn.socket.write(wsFrame(opcode, payload));
  } catch {
    // already gone
  }
}

function closeScreen(conn, code, reason = "") {
  if (conn.closed) return;
  conn.closed = true;
  forgetScreenConn(conn);
  try {
    conn.socket.write(wsFrame(0x8, wsClosePayload(code, reason)));
    conn.socket.end();
  } catch {
    // already gone
  }
  const timer = setTimeout(() => {
    try {
      conn.socket.destroy();
    } catch {
      // already gone
    }
  }, 500);
  timer.unref?.();
}

function sendScreenPicture(conn) {
  if (conn.closed || conn.mode !== "live") return;
  conn.n += 1;
  const jpeg = conn.n % 2 === 1 ? SCREEN_A : SCREEN_B;
  const message = Buffer.alloc(4 + jpeg.length);
  message.writeUInt32BE(conn.n, 0);
  jpeg.copy(message, 4);
  screenSend(conn, 0x2, message);
}

function sendScreenPointer(conn) {
  if (conn.closed || conn.mode !== "live") return;
  screenPointerTick += 1;
  const x = 0.5 + 0.3 * Math.sin(screenPointerTick / 3);
  const y = 0.5 + 0.3 * Math.cos(screenPointerTick / 5);
  const message = { type: "pointer", x: Number(x.toFixed(4)), y: Number(y.toFixed(4)), click: screenPointerTick % 6 === 0 };
  screenSend(conn, 0x1, Buffer.from(JSON.stringify(message), "utf8"));
}

function screenSeen(conn, n) {
  if (conn.closed || conn.mode !== "live") return;
  if (!Number.isInteger(n) || n !== conn.n) return;
  if (conn.frameTimer) return;
  conn.frameTimer = setTimeout(() => {
    conn.frameTimer = null;
    if (!conn.closed && conn.mode === "live") sendScreenPicture(conn);
  }, 500);
  conn.frameTimer.unref?.();
}

/** Giving back, at a server that knows the two ways (`interrupted` in the
 *  state): no message in the person's name, one quiet line. The agent goes on
 *  when the person said so (`resume`): what they pressed counts, also when the
 *  agent was cut off in that moment. Words the
 *  person adds are their own message. At a server that does not (`handback`
 *  off, the default): the person's message, whatever else was sent. */
function giveBack(chatId, h, message) {
  const c = chats.get(chatId);
  if (!c) return;
  if (!knowsHandBack) return void take(c, { messageId: randomUUID(), text: h.lang === "de" ? "Ich bin fertig im Browser." : "I'm done in the browser.", attachments: [] }); // lang-de-ok: what the backend says
  const note = typeof message.note === "string" ? message.note.trim() : "";
  const resumed = message.resume === true || !!note;
  c.put(`returned:${randomUUID()}`, { kind: "notice", code: "browser_returned", text: "", data: { from: h.since ?? stamp(), to: stamp(), by: PERSON, resumed, why: "done" } }, { turn: null });
  Object.assign(h, { interrupted: false, since: null });
  if (note) take(c, { messageId: randomUUID(), text: note, attachments: [] });
  else if (resumed && !c.turn) void runTurn(c, null, c.turnScript ?? shortTurn);
}

/** One message of a person: take, done, or input while they are in control. */
function screenHand(conn, message) {
  const h = hand(conn.chatId);
  const tell = (value) => screenSend(conn, 0x1, Buffer.from(JSON.stringify(value), "utf8"));
  if (message.type === "take" || message.type === "done") {
    if (h.refuse) return tell({ type: "refused", op: message.type, reason: h.refuse });
    if (message.type === "done") h.dones.push(message);
    if (message.type === "done" && knowsHandBack) {
      if (h.control !== "you") return tell({ type: "refused", op: "done", reason: "already_returned" });
      const note = message.note;
      if (note !== undefined && (typeof note !== "string" || !note.trim() || [...note.trim()].length > 2000)) return tell({ type: "refused", op: "done", reason: "bad_note" });
    }
    if (message.type === "done" && h.control === "you") giveBack(conn.chatId, h, message);
    if (message.type === "take") Object.assign(h, { since: stamp(), lang: message.lang });
    h.control = message.type === "take" ? "you" : "agent";
    if (message.type === "take" && conn.mode !== "live") screenModes.set(conn.chatId, "live");
    // A moment, as the real one waits for the browser.
    setTimeout(() => {
      for (const other of [...(screenSockets.get(conn.chatId) ?? [])]) applyScreenMode(other, screenModes.get(conn.chatId) ?? "live");
    }, 400).unref?.();
    return;
  }
  if (["mouse", "text", "key"].includes(message.type)) {
    if (h.control === "you") h.inputs.push(message);
    else tell({ type: "refused", op: "input", reason: "failed" });
  }
}

function applyScreenMode(conn, mode) {
  if (conn.closed) return;
  stopScreenTimers(conn);
  conn.mode = mode;
  if (mode === "gone") return closeScreen(conn, 4404);
  if (mode === "drop") return closeScreen(conn, 1011);
  if (mode === "live") {
    conn.n = 0;
    screenSend(conn, 0x1, Buffer.from(JSON.stringify({ ...SCREEN_LIVE, page: chats.get(conn.chatId)?.page ?? SCREEN_LIVE.page, ...handState(conn.chatId) }), "utf8"));
    if (hand(conn.chatId).control === "agent") {
      sendScreenPointer(conn);
      conn.pointerTimer = setInterval(() => sendScreenPointer(conn), 250);
      conn.pointerTimer.unref?.();
    }
    sendScreenPicture(conn);
    return;
  }
  screenSend(conn, 0x1, Buffer.from(JSON.stringify({ ...screenState(mode), ...handState(conn.chatId) }), "utf8"));
}

function screenSocketData(conn, chunk) {
  if (conn.closed) return;
  conn.buffer = Buffer.concat([conn.buffer, chunk]);
  for (;;) {
    if (conn.buffer.length < 2) return;
    const b0 = conn.buffer[0];
    const b1 = conn.buffer[1];
    const fin = (b0 & 0x80) !== 0;
    const opcode = b0 & 0x0f;
    const masked = (b1 & 0x80) !== 0;
    let len = b1 & 0x7f;
    let offset = 2;
    if (len === 126) {
      if (conn.buffer.length < 4) return;
      len = conn.buffer.readUInt16BE(2);
      offset = 4;
    } else if (len === 127) {
      if (conn.buffer.length < 10) return;
      const high = conn.buffer.readUInt32BE(2);
      const low = conn.buffer.readUInt32BE(6);
      if (high !== 0) return closeScreen(conn, 1009);
      len = low;
      offset = 10;
    }
    let mask = null;
    if (masked) {
      if (conn.buffer.length < offset + 4) return;
      mask = conn.buffer.subarray(offset, offset + 4);
      offset += 4;
    }
    if (conn.buffer.length < offset + len) return;
    const payload = Buffer.from(conn.buffer.subarray(offset, offset + len));
    conn.buffer = conn.buffer.subarray(offset + len);
    if (mask) for (let i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
    if (opcode === 0x8) {
      const code = payload.length >= 2 ? payload.readUInt16BE(0) : 1000;
      closeScreen(conn, code);
      return;
    }
    if (opcode === 0x9) {
      screenSend(conn, 0xa, payload);
      continue;
    }
    if (opcode === 0xa) continue;
    let type = opcode;
    let body = payload;
    if (opcode === 0x0) {
      conn.fragments.push(payload);
      if (!fin) continue;
      type = conn.fragmentOpcode;
      body = Buffer.concat(conn.fragments);
      conn.fragments = [];
    } else if (!fin) {
      conn.fragmentOpcode = opcode;
      conn.fragments = [payload];
      continue;
    }
    if (type === 0x1) {
      try {
        const message = JSON.parse(body.toString("utf8"));
        if (message?.type === "seen") screenSeen(conn, message.n);
        else if (message) screenHand(conn, message);
      } catch {
        // not a message for us
      }
    }
  }
}

function acceptScreenSocket(req, socket, head, chatId) {
  const key = req.headers["sec-websocket-key"];
  if (!key || String(req.headers.upgrade ?? "").toLowerCase() !== "websocket") {
    rejectUpgrade(socket, 400, "Bad Request");
    return;
  }
  const accept = createHash("sha1").update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
  socket.write(
    `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`,
  );
  const conn = {
    chatId,
    socket,
    mode: null,
    n: 0,
    frameTimer: null,
    pointerTimer: null,
    closed: false,
    buffer: Buffer.alloc(0),
    fragments: [],
    fragmentOpcode: 0,
  };
  let set = screenSockets.get(chatId);
  if (!set) {
    set = new Set();
    screenSockets.set(chatId, set);
  }
  set.add(conn);
  socket.on("data", (chunk) => screenSocketData(conn, chunk));
  socket.on("close", () => {
    if (conn.closed) return;
    conn.closed = true;
    forgetScreenConn(conn);
  });
  socket.on("error", () => {
    if (conn.closed) return;
    conn.closed = true;
    forgetScreenConn(conn);
  });
  if (head?.length) screenSocketData(conn, head);
  const mode = () => (chats.has(chatId) ? (screenModes.get(chatId) ?? "live") : "gone");
  if (mode() !== "live") return applyScreenMode(conn, mode());
  // As the real one: on a new line it first says "starting", with the agent, whoever has control.
  screenSend(conn, 0x1, Buffer.from(JSON.stringify({ ...screenState("starting"), ...(knowsHandBack ? { interrupted: false } : {}) }), "utf8"));
  setTimeout(() => applyScreenMode(conn, mode()), 300).unref?.();
}

const played = playedDevices(chats);

const dev = {
  /** Devices a chat may use: see `devices.mjs`. */
  devices: (scene) => played.set(scene),
  /** Changes what a chat's project says; `null` takes it away. */
  project: ({ chat, project: change = {} }) => project(chats.get(chat), change),
  /** GitHub answers (`ok`), does not (`down`), takes for ever (`slow`); the list of projects: `none` (empty), `listDown` (503), `off` (404). */
  github: ({ mode = "ok" }) => void (trouble.github = mode),
  /** What the screen stream of a chat sends from now on: live, starting, off, failed, drop or gone. */
  screen: ({ chat, mode = "live" }) => {
    if (!SCREEN_MODES.has(mode)) throw new Error(`unknown screen mode: ${mode}`);
    screenModes.set(chat, mode);
    const set = screenSockets.get(chat);
    if (set) for (const conn of [...set]) applyScreenMode(conn, mode);
    return { chat, mode };
  },
  /** Which server this is: with (`on`) or without the two ways to give the browser back. Stays over a reset. */
  handback: ({ on = true }) => {
    knowsHandBack = !!on;
    for (const [chat, set] of screenSockets) for (const conn of [...set]) applyScreenMode(conn, screenModes.get(chat) ?? "live");
    return { on: knowsHandBack };
  },
  /** Who has control (`control`), what the next take or done is refused with (`refuse`); gives back what a person sent. */
  hand: ({ chat, control, refuse, interrupted }) => {
    const h = hand(chat);
    if (refuse !== undefined) h.refuse = refuse;
    // Taking over cut the agent off in its work: it goes on by itself afterwards.
    if (interrupted !== undefined) h.interrupted = interrupted;
    if (control === "you") h.since ??= stamp(Date.now() - 120_000);
    if (control) {
      h.control = control;
      for (const conn of [...(screenSockets.get(chat) ?? [])]) applyScreenMode(conn, screenModes.get(chat) ?? "live");
    }
    return { control: h.control, inputs: h.inputs, dones: h.dones };
  },
  /** Gives a chat a computer of its own, or changes it; `place: null` takes it away. `files: {}` empties its folder. */
  place: ({ chat, place: change = {}, files, truncated }) => {
    const c = chats.get(chat);
    if (files) c.placeFiles = files;
    if (truncated !== undefined) c.placeTruncated = truncated;
    place(c, change);
  },
  /** One file of a chat's folder is gone (the agent deleted it). */
  unfile: ({ chat, path }) => {
    const c = chats.get(chat);
    const { [path]: gone, ...rest } = c.placeFiles ?? PLACE_FILES;
    c.placeFiles = rest;
    return { gone: !!gone };
  },
  /** Whose server this is: `check.mjs` asks before it touches anything. */
  token: () => ({ token: arg("--token", null), real: false }),
  reset: () => {
    Object.assign(trouble, { down: false, faults: [], delay: 0, stopFails: false, slowStop: false, opening: false, doubt: false, late: false, full: false, github: "ok" });
    Object.assign(speech, SPEECH_START, { calls: [] });
    reset();
  },
  /** What the dictation and reading-aloud routes answer from now on (see `speech`). */
  speech: (set) => (Object.assign(speech, set), speech),
  /** Nobody answers, and every open connection breaks. */
  down: ({ on }) => {
    trouble.down = on;
    if (on) for (const c of chats.values()) for (const s of [...c.streams]) s.cut();
  },
  files: () => ({}),
  /** How many chats `POST /chat-record/chats` made since the start. */
  created: () => ({ created }),
  rename: ({ chat, title }) => chats.get(chat).setState({ title }),
  /** Three other chats of the agent work: there is no place for one more. */
  fill: () => ((trouble.full = true), { count: 3, called: [TEXTS.title, "A very long title"] }),
  /** From now on a stop cannot be confirmed. */
  stopFails: ({ on = true }) => void (trouble.stopFails = on),
  /** The agent takes five seconds to end what it does. */
  slowStop: ({ on = true }) => void (trouble.slowStop = on),
  opening: () => void (trouble.opening = true),
  delay: ({ ms }) => void (trouble.delay = ms),
  /** {match, times, status, reason} refuses; {match, dropAnswer} does the work and cuts the answer. */
  doubt: ({ on }) => void (trouble.doubt = on),
  /** A held message is read in the very moment it is taken back. */
  late: ({ on = true }) => void (trouble.late = on),
  fault: (f) => void trouble.faults.push({ times: 1, ...f }),
  put: ({ chat, key, event, turn, ts }) => {
    chats.get(chat).put(key, event, { turn, ts });
    if (event.kind === "turn") chats.get(chat).setState();
  },
  remove: ({ chat, key }) => chats.get(chat).remove(key),
  state: ({ chat, state }) => chats.get(chat).setState(state),
  /** Nothing is heard from the agent any more, though it should work. */
  silent: ({ chat, on }) => {
    chats.get(chat).silent = on;
    chats.get(chat).setState();
  },
  /** The agent's process: gone means its queue is lost and its turn breaks. */
  agent: ({ chat, alive }) => {
    const c = chats.get(chat);
    c.agentAlive = alive;
    if (alive) return void next(c);
    // Nobody knows yet that it never got them: see `outcome`.
    for (const id of c.queue) if (c.sent.get(id).state === "queued") c.sent.get(id).state = "accepted";
    c.setState();
    if (c.turn) Object.assign(c.turn, { stopped: true, lost: true });
  },
  look: ({ chat }) => {
    const c = chats.get(chat);
    return { rev: c.nextRev - 1, received: c.received, entries: c.sorted(), state: c.state, sent: [...c.sent] };
  },
};

// ── HTTP ──────────────────────────────────────────────────────────────────

const json = (res, status, body) => {
  res.writeHead(status, { "content-type": "application/json", date: new Date().toUTCString() });
  res.end(body === undefined ? "" : JSON.stringify(body));
};
const readBody = async (req) => {
  const parts = [];
  for await (const p of req) parts.push(p);
  return Buffer.concat(parts);
};

function stream(req, res, chat, after) {
  res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
  let rev = after;
  const s = {
    frame: (event, data, id) => res.write(`${id === undefined ? "" : `id: ${id}\n`}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
    end: () => {
      clearInterval(ping);
      chat.streams.delete(s);
      res.end();
    },
    cut: () => {
      clearInterval(ping);
      chat.streams.delete(s);
      res.destroy();
    },
    look: () => {
      const current = chat.nextRev - 1;
      if (!Number.isInteger(rev) || rev < chat.resetRev || rev > current) {
        s.frame("reload", {});
        return s.end();
      }
      const changed = [...chat.entries.values()].filter((e) => e.rev > rev).sort((a, b) => a.rev - b.rev);
      for (const e of changed) s.frame("entry", e, e.rev);
      rev = current;
    },
  };
  const ping = setInterval(() => s.frame("ping", {}), PING_MS);
  req.on("close", () => {
    clearInterval(ping);
    chat.streams.delete(s);
  });
  s.look();
  if (res.writableEnded) return;
  chat.streams.add(s);
  // A client that joins in the middle sees the half-written text (ADR-117 §1.6).
  s.frame("state", chat.state);
  if (chat.live.size) s.frame("live", { parts: [...chat.live.values()] });
  s.frame("caught_up", { rev }, rev);
}

function page(chat, query) {
  const limit = Number(query.get("limit") ?? 200);
  const all = chat.sorted();
  const after = query.get("after_rev");
  if (after !== null) {
    // What changed since then, in the order it changed.
    const reload = Number(after) < chat.resetRev || Number(after) >= chat.nextRev;
    const changed = reload ? [] : all.filter((e) => e.rev > Number(after)).sort((a, b) => a.rev - b.rev);
    return { entries: changed.slice(0, limit), rev: changed.length > limit ? changed[limit - 1].rev : chat.nextRev - 1, resetRev: chat.resetRev, hasMore: changed.length > limit, reload, state: chat.state };
  }
  const before = query.get("before");
  const end = before ? Math.max(0, all.findIndex((e) => e.id === before)) : all.length;
  const start = Math.max(0, end - limit);
  return { entries: all.slice(start, end), rev: chat.nextRev - 1, resetRev: chat.resetRev, hasMore: start > 0, reload: false, state: chat.state };
}

/** Takes a message once per id; a lost or broken one is delivered again. */
/** As the server does it: a chat without a name is called like its first words. */
const nameOf = (text) => { const line = text.trim().split("\n")[0]; return line.length > 60 ? `${line.slice(0, 59)}…` : line; };
function take(chat, { messageId, text, attachments, deliver }) {
  const known = chat.sent.get(messageId);
  const fine = known && known.state !== "lost" && (["queued", "handed_over"].includes(known.state) || ["answered", "cancelled", "withdrawn", "empty_turn", "stop_incomplete"].includes(known.reason));
  if (fine) return { messageId, duplicate: true, delivery: known };
  chat.sent.set(messageId, { text, attachments: attachments.map((id) => chat.files.get(id)), state: "queued", attempt: (known?.attempt ?? 0) + 1, reason: null });
  if (!chat.queue.includes(messageId)) chat.queue.push(messageId);
  // While an operator's turn runs and nothing waits before it, the message goes
  // into that turn, unless the operator asked it to wait for the end.
  if (deliver === "steer" && steersAsWords(text) && chat.turn?.steers && chat.known.capabilities.steer === "yes" && chat.queue.length === 1 && chat.agentAlive) return steer(chat, messageId);
  if (!chat.known.title) chat.known.title = nameOf(text);
  chat.setState();
  void next(chat);
  const away = !chat.agentAlive && !trouble.opening;
  if (away) {
    chat.sent.get(messageId).state = "accepted";
    chat.setState();
    return null;
  }
  // `trouble.opening`: a chat that is just being opened knows no more yet.
  return { messageId, duplicate: false, delivery: trouble.opening ? null : { state: "queued", attempt: chat.sent.get(messageId).attempt } };
}

/** As the program does it: it says at once that it has the message; the agent
 *  reads it at its next step. Was the turn over meanwhile, it starts a new one.
 *  While the agent thinks or writes, Argyelan holds it until that step ends
 *  (`held`, it can still be taken back); while a command runs it goes at once. */
function steer(chat, messageId) {
  const sent = chat.sent.get(messageId);
  const turn = chat.turn;
  const commandRuns = [...chat.entries.values()].some((e) => e.turn === turn.id && e.event.kind === "tool" && e.event.status === "running");
  sent.state = commandRuns ? "steering" : "held";
  chat.setState();
  if (!commandRuns) {
    setTimeout(() => {
      if (sent.state !== "held") return;
      sent.state = "steering";
      chat.setState();
      handOver(chat, messageId, turn);
    }, trouble.holdMs ?? 6000);
    return { messageId, duplicate: false, delivery: { state: "held", attempt: sent.attempt } };
  }
  handOver(chat, messageId, turn);
  return { messageId, duplicate: false, delivery: { state: "steering", attempt: sent.attempt } };
}

function handOver(chat, messageId, turn) {
  const sent = chat.sent.get(messageId);
  setTimeout(() => {
    if (sent.state !== "steering") return;
    if (chat.turn !== turn || turn.stopped) {
      sent.state = "queued";
      chat.setState();
      return void next(chat);
    }
    sent.state = "handed_over";
    chat.queue = chat.queue.filter((q) => q !== messageId);
    turn.steers.push({ id: messageId, text: sent.text });
    chat.received.push(messageId);
    chat.put(`msg:${messageId}`, { ...userMessage(messageId, sent.text, sent.attachments), steered: true }, { turn: turn.id });
    chat.setState();
  }, trouble.steerMs ?? 700);
}

/** What became of a message. While the agent is away nobody can say; that it
 *  never got one comes out only when it is back AND somebody asks. */
function outcome(chat, id) {
  const sent = chat.sent.get(id);
  if (sent.state === "accepted" && !chat.agentAlive) return [503, { reason: "agent_unreachable" }];
  if (sent.state === "accepted") {
    Object.assign(sent, { state: "lost", reason: "not_handed_over" });
    chat.setState();
  }
  return [200, { messageId: id, delivery: { state: sent.state, attempt: sent.attempt, reason: sent.reason } }];
}

/** Takes a message back, as often as it is asked; an id nobody knows is
 *  withdrawn from now on. */
function withdraw(chat, id) {
  const sent = chat.sent.get(id);
  // `late`: the agent's step ended in the same moment; it read the message first.
  if (sent?.state === "held" && trouble.late) {
    sent.state = "steering";
    handOver(chat, id, chat.turn);
    return [409, { reason: "already_running" }];
  }
  if (sent && !["queued", "accepted", "held", "lost", "withdrawn"].includes(sent.state)) return [409, { reason: "already_running" }];
  if (sent && trouble.doubt) return [409, { reason: "outcome_unknown", messageId: id, text: sent.text, attachments: sent.attachments }];
  // Never seen: withdrawn for good all the same, and nobody here knows whose it is.
  if (!sent) chat.sent.set(id, { text: "", attachments: [], state: "withdrawn", origin: null });
  else if (sent.state !== "withdrawn") {
    sent.state = "withdrawn";
    chat.queue = chat.queue.filter((q) => q !== id);
    chat.setState();
  }
  const { text, attachments, origin = "operator" } = chat.sent.get(id);
  return [200, { messageId: id, text, attachments, origin }];
}

/** Kept by the server, but the agent is away. */
const answered = (taken) => (taken ? [200, taken] : [503, { reason: "agent_unreachable" }]);

async function command(req, chat, rest, raw) {
  const body = req.headers["content-type"]?.startsWith("application/json") && raw.length ? JSON.parse(raw) : {};
  const [what, id, sub] = rest;
  if (what === "messages" && !id && req.method === "POST") {
    if (body.text.length > MAX_TEXT) return [422, { reason: "too_long" }];
    if (chat.sent.get(body.messageId)?.state === "withdrawn") return [409, { reason: "message_withdrawn" }];
    if (/^\/(new|clear)$/.test(body.text.trim())) {
      const id = `new-${randomUUID().slice(0, 8)}`;
      chats.set(id, new Chat(id, null));
      return [201, { messageId: body.messageId, duplicate: false, delivery: null, newChat: { id } }];
    }
    if (trouble.full) {
      // As the real one does it: written down first, refused then, and gone again.
      trouble.full = false;
      chat.sent.set(body.messageId, { text: body.text, attachments: [], state: "accepted", attempt: 1, reason: null });
      chat.queue.push(body.messageId);
      chat.setState();
      await sleep(300);
      chat.queue = chat.queue.filter((q) => q !== body.messageId);
      chat.sent.delete(body.messageId);
      chat.setState();
      await sleep(50);
      return [409, { reason: "chats_busy", limit: 3, chats: [{ chatId: "weather-running", title: TEXTS.title }, { chatId: "long", title: "A very long title that does not fit on a phone and has to end in three dots" }, { chatId: "empty", title: null }] }];
    }
    return answered(take(chat, body));
  }
  if (what === "messages") {
    const sent = chat.sent.get(id);
    if (req.method === "DELETE") return withdraw(chat, id);
    if (!sent) return [404, { reason: "message_unknown" }];
    if (sub === "again") return sent.state === "withdrawn" ? [409, { reason: "message_withdrawn" }] : answered(take(chat, { messageId: id, text: sent.text, attachments: sent.attachments.map((a) => a.id) }));
    if (req.method === "GET") return outcome(chat, id);
  }
  if (what === "cancel") {
    const outcome = trouble.stopFails ? "incomplete" : "stopped";
    // The turn ends with the next tick; before that the queue is empty.
    // A stop that went out late names its turn: another one is not to be ended.
    const over = !!body.turn && chat.turn?.id !== body.turn;
    if (over && !Array.isArray(body.takeBack)) return [409, { reason: "turn_over" }];
    // Only what the asking device wrote goes back to it; the rest stays as not sent.
    const own = Array.isArray(body.takeBack) ? body.takeBack : body.takeBack ? [...chat.queue] : [];
    // Also when only a helper works: the lists count for every stop.
    const settles = chat.turn || over || (chat.helpers.length && Array.isArray(body.takeBack));
    const withdrawn = settles ? own.filter((m) => chat.queue.includes(m)).map((m) => withdraw(chat, m)[1]).filter((m) => m?.messageId) : [];
    // `others`: those the view saw waiting. What is in neither list was written after the press, and runs.
    if (settles && Array.isArray(body.takeBack)) for (const m of chat.queue) if ((!body.others || body.others.includes(m)) && ["queued", "accepted"].includes(chat.sent.get(m).state)) Object.assign(chat.sent.get(m), { state: "lost", reason: "cancelled" });
    // Nothing is stopped then, and the lists count all the same.
    if (over) return chat.setState(), [200, { stopped: false, reason: "turn_over", withdrawn, kept: [] }];
    if (chat.turn) {
      const { id: turn } = chat.turn;
      if (trouble.slowStop) await sleep(5_000);
      if (chat.turn?.id === turn) Object.assign(chat.turn, { stopped: true, unsure: trouble.stopFails });
      while (chat.turn?.id === turn) await sleep(20);
      chat.setState({ lastStop: { turn, outcome, at: stamp() } });
      return [202, { withdrawn }];
    }
    if (!chat.helpers.length && chat.known.lastStop?.outcome === "incomplete") {
      await sleep(400);
      chat.setState({ lastStop: { turn: chat.known.lastStop.turn, outcome, at: stamp() } });
      return [202, {}];
    }
    if (!chat.helpers.length) return [409, { reason: "nothing_running" }];
    clearTimeout(chat.helper);
    await sleep(400);
    chat.known.lastStop = { turn: null, outcome, at: stamp() };
    await chat.helperEnds("stopped");
    return [202, { withdrawn }];
  }
  if (what === "requests" && sub === "answer") {
    if (!chat.turn || !chat.turn.open.has(id)) return [409, { reason: "conflict" }];
    const accepted = body.action === "accept";
    chat.patch(id, { status: accepted ? "answered" : body.action === "decline" ? "declined" : "cancelled", answer: body.content ?? null, ended_at: stamp() });
    chat.turn.open.delete(id);
    chat.turn.answers.set(id, accepted ? body.content : null);
    return [200, {}];
  }
  if (what === "open") {
    if (!chat.known.notOpen?.nextTry) return [409, { reason: "nothing_to_open" }];
    chat.setState({ notOpen: null });
    return [202, {}];
  }
  if (what === "mode") {
    chat.setState({ mode: { ...chat.known.mode, value: body.mode } });
    return [200, {}];
  }
  if (what === "effort") {
    // The program decides: `xhigh` is refused, `off` is taken as `low`, as omp does; the rest is confirmed after a moment.
    if (!LEVELS.includes(body.level)) return [409, { reason: "unsupported" }];
    if (body.level === "xhigh") return [409, { reason: "agent_refused" }];
    setTimeout(() => chat.setState({ effort: { confirmed: body.level === "off" ? "low" : body.level } }), 700);
    return [200, {}];
  }
  if (what === "attachments") {
    if (raw.length > MAX_FILE) return [413, { reason: "too_large" }];
    const name = /filename="([^"]*)"/.exec(raw.subarray(0, 2000).toString())?.[1] ?? "file";
    // One part: its headers, an empty line, the bytes, the closing boundary.
    const head = raw.indexOf("\r\n\r\n");
    const mime = /content-type: *([^\r\n]+)/i.exec(raw.subarray(0, head).toString())?.[1] ?? null;
    const file = { id: randomUUID(), name, size: raw.length, mime };
    chat.files.set(file.id, file);
    chat.bytes.set(file.id, raw.subarray(head + 4, raw.lastIndexOf("\r\n--")));
    return [201, file];
  }
  return [404, {}];
}

const server = createServer(async (req, res) => {
  if (req.headers.origin) {
    res.setHeader("access-control-allow-origin", req.headers.origin);
    res.setHeader("access-control-allow-credentials", "true");
    res.setHeader("access-control-allow-headers", "authorization,content-type");
    res.setHeader("access-control-allow-methods", "GET,POST,PUT,DELETE");
    res.setHeader("access-control-expose-headers", "date");
  }
  if (req.method === "OPTIONS" && !trouble.down) return res.writeHead(204).end();
  const url = new URL(req.url, "http://dev");
  const raw = await readBody(req).catch(() => Buffer.alloc(0));
  const path = url.pathname.split("/").filter(Boolean).map(decodeURIComponent);
  if (path[0] === "__dev") {
    try {
      if (!dev[path[1]]) return json(res, 501, { error: `${path[1]}: only with the tap in front of it` });
      return json(res, 200, dev[path[1]](raw.length ? JSON.parse(raw) : {}) ?? {});
    } catch (e) {
      return json(res, 400, { error: String(e) });
    }
  }
  if (trouble.down) return req.socket.destroy();
  if (url.pathname === "/api/v1/auth/stream-ticket") {
    let path = "";
    try {
      path = String(JSON.parse(raw.toString("utf8") || "{}").path ?? "");
    } catch {
      // no path named
    }
    const ticket = randomUUID();
    tickets.set(ticket, path);
    return json(res, 200, { ticket, expires_in: 60 });
  }
  if (path.slice(0, 4).join("/") === "api/v1/chat/dictation") return dictation(req, res, path, url, raw);
  if (path.slice(0, 4).join("/") === "api/v1/chat/speech") return reading(req, res, path, raw);
  if (url.pathname === "/api/v1/chat-dev/chats") return json(res, 200, [...chats.keys()]);
  if (url.pathname === "/api/v1/chat-projects") {
    if (trouble.github === "off") return json(res, 404, { detail: { reason: "projects_off" } });
    return trouble.github === "listDown" ? json(res, 503, { detail: { reason: "projects_unreachable" } }) : json(res, 200, { projects: trouble.github === "none" ? [] : PROJECTS() });
  }
  // A chat that is not made yet asks the agent (`/chat-record/new-chat/{agent}/…`):
  // here the agent is the chat "empty", which has not begun. Its files go with
  // the chat that is made, as the real server keeps them by agent.
  if (path.slice(0, 4).join("/") === "api/v1/chat-record/new-chat") {
    const [, , , , , what, ...more] = path;
    const empty = chats.get("empty");
    if (trouble.delay) await sleep(trouble.delay);
    if (what === "state") return json(res, 200, { ...empty.state, rev: 1 });
    const [status, body] = await command(req, empty, [what, ...more], raw);
    return json(res, status, status >= 400 ? { detail: body } : body);
  }
  // `POST /chat-record/chats`: makes a chat ("created" counts how many).
  if (url.pathname === "/api/v1/chat-record/chats" && req.method === "POST") {
    if (trouble.delay) await sleep(trouble.delay);
    const fault = trouble.faults.find((f) => f.times > 0 && f.match === "create");
    if (fault) {
      fault.times--;
      return json(res, fault.status, { detail: { reason: fault.reason } });
    }
    const { id: asked, project: on } = JSON.parse(raw.toString() || "{}");
    // As the real server: a project is its `id` and `branch`, anything more is refused.
    if (on && Object.keys(on).some((k) => k !== "id" && k !== "branch")) return json(res, 422, { detail: [{ type: "extra_forbidden", loc: ["body", "project"] }] });
    // The same id again is the chat that exists, as the real server does it.
    if (asked && chats.has(asked)) return json(res, 201, { id: asked, title: null, legacyAgentId: "a1", core: true });
    created++;
    const id = asked ?? `made-${randomUUID().slice(0, 8)}`;
    const c = new Chat(id, null);
    const empty = chats.get("empty");
    for (const [k, f] of empty.files) (c.files.set(k, f), c.bytes.set(k, empty.bytes.get(k)));
    chats.set(id, c);
    if (on && projectOf(on)) {
      c.setState({ place: { ...PLACE, state: "new" }, project: projectOf(on) });
      fetchProject(c);
    }
    return json(res, 201, { id, title: null, legacyAgentId: "a1", core: true });
  }
  if (path.slice(0, 3).join("/") === "api/v1/devices") return json(res, ...played.person(req.method, path.slice(3), raw, url.searchParams));
  if (path[0] === "api" && path[1] === "v1" && path[2] === "chat-view" && path[3]) return chatView(req, res, path[3], path.slice(4));
  if (path.slice(0, 4).join("/") !== "api/v1/chat-record/chats") return json(res, 404, {});
  if (trouble.delay) await sleep(trouble.delay);
  const [, , , , chatId, ...rest] = path;
  const chat = chats.get(chatId);
  if (!chat) return json(res, 404, { detail: { reason: "chat_gone" } });
  const line = `${req.method} /${rest.join("/")}`;
  const fault = trouble.faults.find((f) => f.times > 0 && line.includes(f.match));
  if (fault) {
    fault.times--;
    if (!fault.dropAnswer) return json(res, fault.status, fault.reason ? { detail: { reason: fault.reason, ...fault.beside } } : { detail: "refused" });
  }
  if (rest[0] === "entries") return json(res, 200, page(chat, url.searchParams));
  if (rest[0] === "attachments" && req.method === "GET") {
    const file = chat.files.get(rest[1]);
    return file ? res.writeHead(200, { "content-type": file.mime ?? "application/octet-stream" }).end(chat.bytes.get(file.id)) : json(res, 404, {});
  }
  if (rest[0] === "devices") return json(res, ...played.chat(req.method, chatId, rest.slice(1), raw));
  if (rest[0] === "project") return projectRoute(req, res, chat, rest.slice(1), raw);
  if (rest[0] === "computer") return computer(req, res, chat, rest.slice(1), raw);
  if (rest[0] === "events") return stream(req, res, chat, Number(url.searchParams.get("after_rev") ?? NaN));
  const [status, body] = await command(req, chat, rest, raw);
  if (fault?.dropAnswer) return req.socket.destroy();
  json(res, status, status >= 400 ? { detail: body } : body);
});

server.on("upgrade", (req, socket, head) => {
  let url;
  try {
    url = new URL(req.url, "http://dev");
  } catch {
    rejectUpgrade(socket, 400, "Bad Request");
    return;
  }
  const match = /^\/api\/v1\/chat-record\/chats\/([^/]+)\/computer\/screen$/.exec(url.pathname);
  if (!match) {
    rejectUpgrade(socket, 404, "Not Found");
    return;
  }
  if (trouble.down) {
    socket.destroy();
    return;
  }
  const ticket = url.searchParams.get("ticket");
  if (!ticket || tickets.get(ticket) !== url.pathname) {
    rejectUpgrade(socket, 401, "Unauthorized");
    return;
  }
  tickets.delete(ticket);
  let chatId;
  try {
    chatId = decodeURIComponent(match[1]);
  } catch {
    rejectUpgrade(socket, 400, "Bad Request");
    return;
  }
  acceptScreenSocket(req, socket, head, chatId);
});

reset();
server.listen(PORT, "127.0.0.1", () => console.log(`chat-dev: http://127.0.0.1:${PORT} (${chats.size} chats)`));
