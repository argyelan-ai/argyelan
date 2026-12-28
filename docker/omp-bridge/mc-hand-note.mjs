// docker/omp-bridge/mc-hand-note.mjs — what happened to the browser of a chat's
// computer while the model did not look, said to it once (ADR-122 §5): a person
// gave it back, or it ended and started anew.
//
// WHY: the model knows nothing of what the person did there. A real model opened
// the address again, which reloads the page, and sent the empty form (measured,
// omp 18.14.2: 3 of 5 with a sentence in the prompt alone, 0 of 10 with this).
//
// The screen keeper holds the latest such event that is untold (`/mc/hand-back`
// at the agent's door of the browser). It is asked before every model request, so the
// note is in the next thing the model reads: a new message, a message that
// steers a running turn, or the next step of one. A custom entry of the
// session holds where it stands: every later request shows it at the same
// place, also after a restart of omp. It is no message of the conversation, so
// the person never sees it.
//
// Loaded with `--hook` in a chat's computer only (`acp_client.py`). Any failure
// here is silent: the request goes out as it is.

const ENTRY = "mc-hand-note";
const DOOR = "http://127.0.0.1:9222/mc/hand-back"; // place_screen_keeper.py, DOOR_PORT
// The door answers in a millisecond, but the first call of a busy computer may
// take far longer: a second for it. A keeper that hangs costs that once, then
// little until the door answers again; what it holds comes with a later call.
const ASK_MS = 1000;
const HUNG_MS = 300;

export const WORDS = "[Browser handed back] The person had your browser and has given it back. The page is as they left it. "
  + "Attach to it without a url (browser.open({name})), look at it first, and do not reload it or open its address again. "
  + "Do not mention this note.";
// The words of the model that close the note, as measured: without an answer
// of its own a real model read a note and the message behind it as one.
const HEARD = "Understood. I will attach to the page as it is, look first and not reload it.";
export const ANEW = "[Browser started anew] Your browser ended and started again; the page you had open in it is gone. "
  + "Open its address again when you need it. Do not mention this note.";
const SAID = {
  handed_back: [WORDS, HEARD],
  started_anew: [ANEW, "Understood. I will open the address again when I need the page."],
};

// It remembers whether the door hung.
function asker() {
  let wait = ASK_MS;
  return async (query = "") => {
    try {
      const answer = await fetch(DOOR + query, { signal: AbortSignal.timeout(wait) });
      wait = ASK_MS;
      const { id, kind = "handed_back" } = answer.ok ? await answer.json() : {};
      return typeof id === "string" && id && SAID[kind] ? { id, kind } : null;
    } catch (e) {
      if (e?.name === "TimeoutError") wait = HUNG_MS;
      return null; // no screen here, or a person has control
    }
  };
}

// A sub-agent has a session of its own, its file inside the folder of the one
// that started it. It must not take the note away from the conversation the
// person writes in.
function helper(sessionManager) {
  const parent = sessionManager.getHeader()?.parentSession, file = sessionManager.getSessionFile();
  return Boolean(parent && file && file.startsWith(`${parent.replace(/\.jsonl$/, "")}/`));
}

const at = (m) => ({ role: m.role, at: m.timestamp, ...(m.toolCallId && { call: m.toolCallId }) });
const is = (m, note) => m && m.role === note.role && m.timestamp === note.at && (m.toolCallId || undefined) === note.call;

// In front of the person's message, where it was measured; behind anything
// else (a step's result), so that no call is parted from its result.
export function placed(messages, notes) {
  const out = [];
  let left = [...notes];
  let spoke = null; // an answer of this model, for the form of ours
  for (const m of messages) {
    // Two at one place (the request failed, then more happened): the latest.
    const here = left.filter((note) => is(m, note)), note = here.at(-1);
    if (here.length) left = left.filter((n) => !here.includes(n));
    if (m && m.role === "assistant") spoke = m;
    if (!note) { out.push(m); continue; }
    const [words, heard] = SAID[note.kind] || SAID.handed_back; // a note from before kinds is a hand-back
    const said = { role: "user", content: [{ type: "text", text: words }], attribution: "agent", timestamp: m.timestamp };
    if (m.role !== "user") { out.push(m, said); continue; }
    out.push(said);
    if (spoke) {
      const { errorMessage: _m, errorId: _i, errorStatus: _s, providerPayload: _p, ...form } = spoke;
      out.push({ ...form, content: [{ type: "text", text: heard }], stopReason: "stop", timestamp: m.timestamp });
    }
    out.push(m);
  }
  return out;
}

const notesOf = (ctx) => ctx.sessionManager.getBranch()
  .filter((e) => e.type === "custom" && e.customType === ENTRY && e.data).map((e) => e.data);

export default function mcHandNote(api) {
  const ask = asker();
  api.on("context", async (event, ctx) => {
    try {
      if (helper(ctx.sessionManager)) return undefined;
      // A file named with `@` stands behind the person's message, as one of its own.
      const got = await ask(), id = got?.id, last = event.messages.findLast((m) => m.role !== "fileMention");
      let notes = notesOf(ctx);
      if (id && last) {
        if (!notes.some((note) => note.id === id)) api.appendEntry(ENTRY, { ...got, ...at(last) });
        notes = notesOf(ctx);
        // Told only what is stored: else the keeper keeps it for the next request.
        if (notes.some((note) => note.id === id)) await ask(`?told=${id}`);
      }
      return notes.length ? { messages: placed(event.messages, notes) } : undefined;
    } catch (_e) { return undefined; }
  });
}
