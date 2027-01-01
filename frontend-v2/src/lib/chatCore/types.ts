/**
 * What a chat is on the wire: its entries, the live stream's frames and the
 * state document. The contract is `docs/specs/chat-entries.md`; the words of
 * every code and reason stand in `docs/specs/chat-journal.md`. Keyed by chat
 * only — no agent, and no condition on a harness name.
 *
 * Whatever is missing is unknown, and unknown is not shown.
 */
import type { ElicitationSchema, ToolDiffLine } from "@/lib/chatTypes";
import type { PermissionChoice } from "@/lib/permission";

interface Base {
  /** The place in the chat; `began` is the time a person is shown. */
  ts?: string | null;
  began?: string | null;
  /** The writer lost this content; what was known before stays. */
  replaced?: string | null;
}

/** Who a message comes from. Everything but `operator` can say anything and is
 *  never shown as the operator's own; `other`: nobody knows, or a word this
 *  version does not know. */
export type Origin = "operator" | "task" | "nudge" | "handoff" | "voice" | "request" | "other";

/** Whose words an entry has. `mc`: written down here when it was sent;
 *  `none`: nobody knows how it came; `before`: from before that was kept. */
export type Written = "mc" | "place" | "before" | "none";
interface Recorded {
  record?: Written | null;
  /** The agent's own record has other words. */
  differs?: boolean;
  /** It had been taken back, and the agent ran it all the same. */
  withdrawn?: boolean;
}

export interface MessageEvent extends Base, Recorded {
  kind: "message";
  role: "user" | "assistant";
  text: string;
  /** Of a user message: who sent it; `null` = unknown. */
  origin?: Origin | null;
  /** Of a user message: the id the sending device chose. */
  message?: string | null;
  /** Of a user message: the agent took it in while it worked, inside the
   *  running turn (`turn` of its entry), instead of after it. */
  steered?: boolean;
  /** Steered, and that turn ended before the agent did anything after it. */
  unanswered?: boolean;
  incomplete?: boolean;
  attachments?: SentAttachment[] | null;
}

export interface ThinkingEvent extends Base {
  kind: "thinking";
  text: string;
}

export type ToolKind = "read" | "edit" | "delete" | "move" | "search" | "execute" | "think" | "fetch" | "other";

export interface FileDiff {
  path: string | null;
  oldText?: string | null;
  newText?: string | null;
  truncated?: boolean;
  /** Only in chats from before the journal: the lines, already compared. */
  lines?: ToolDiffLine[];
}

export interface Helper {
  id: string | null;
  agent?: string | null;
  task?: string | null;
  status: "running" | "done" | "failed" | "stopped" | "interrupted";
  duration_ms?: number | null;
}

export interface ToolEvent extends Base {
  kind: "tool";
  /** The last state counts: `running` can come after `done`. */
  status: "running" | "done" | "failed" | "stopped" | "unfinished";
  tool_kind?: ToolKind | null;
  /** Names this call: a request can say that it came of it. */
  call?: string | null;
  name?: string | null;
  title?: string | null;
  input?: Record<string, unknown> | null;
  result?: string | null;
  exit_code?: number | null;
  found?: { matches?: number | null; files?: number | null } | null;
  locations?: string[] | null;
  ended_at?: string | null;
  diffs?: FileDiff[] | null;
  images?: { sha256: string; missing?: boolean }[] | null;
  helpers?: Helper[] | null;
  /** Its command works on beside the turn. */
  background?: boolean;
  /** The device of a whole `mc device run <slug> …` command (`""` for
   *  `mc device list`); for display only. */
  device?: string | null;
  /** Only in the live stream: it does not run yet, the model is still writing
   *  what it is to do. So many characters are there. */
  writing?: number;
}

export interface PlanEvent extends Base {
  kind: "plan";
  items: { content: string; status: "pending" | "in_progress" | "completed" }[];
}

/** `code` picks the sentence, `text` is the source's own (English). */
export interface NoteEvent extends Base {
  kind: "error" | "notice";
  code?: string | null;
  text: string;
  data?: Record<string, string | number | boolean> | null;
}

export interface TurnEvent extends Base {
  kind: "turn";
  status: "running" | "ended";
  /** `harness`: nobody sent anything, it began by itself. */
  trigger?: "message" | "harness" | null;
  message?: string | null;
  attempt?: number | null;
  reason?: "completed" | "cancelled" | "error" | "interrupted" | null;
  code?: string | null;
  detail?: string | null;
  ended_at?: string | null;
  /** Its start was lost: no length can be told. */
  beginning?: "unknown";
}

export interface RequestEvent extends Base, Recorded {
  kind: "request";
  type: "question" | "permission" | null;
  /** It can open again. */
  status: "open" | "answered" | "declined" | "cancelled" | "expired";
  message?: string;
  schema?: ElicitationSchema | null;
  /** Then `message` is the program's sentence, and the whole plan below it. */
  plan_approval?: boolean;
  plan_title?: string | null;
  /** Not all of the plan is here. */
  plan_cut?: boolean;
  /** `message` only counts the questions: the view says it in its own words. */
  counted?: boolean;
  /** Of a permission: what is to be allowed. */
  title?: string | null;
  input?: Record<string, unknown> | null;
  /** Of a permission: what it can be answered with. */
  choices?: PermissionChoice[];
  /** Something of it is missing: its line was too long for the record. */
  cut?: boolean;
  answer?: unknown;
  ended_at?: string | null;
  /** Names the question as it stands: goes back with the answer, unchanged. */
  fingerprint?: string | null;
  /** The operator answered, and the agent was not reached before it ended. */
  undelivered?: boolean;
  /** Argyelan had no text of its own of it: it stands as the agent has it. */
  unproven?: boolean;
  /** The tool call that asked it. */
  call?: string | null;
  reason?: string | null;
}

export interface CompactionEvent extends Base {
  kind: "compaction";
  text?: string | null;
  /** The size of the context before and after, as the harness counted it. */
  tokens_before?: number | null;
  tokens_after?: number | null;
}

/** Something is missing here. `lost: null` = nobody knows how much. */
export interface GapEvent extends Base {
  kind: "gap";
  reason?: string | null;
  lost?: number | null;
}

/** A kind this version does not know. */
export interface OtherEvent extends Base {
  kind: "other";
  was: string;
  text?: string | null;
}

export type EntryEvent = MessageEvent | ThinkingEvent | ToolEvent | PlanEvent | NoteEvent | TurnEvent | RequestEvent | CompactionEvent | GapEvent | OtherEvent;

export interface ChatEntry {
  id: string;
  /** The producer's name for it, also of the text that grows into it. */
  key: string;
  rev: number;
  seq: number;
  /** Fixed-width UTC text, sortable as it is; `null` sorts last. */
  ts: string | null;
  turn: string | null;
  /** The harness's own name for it (its line in the harness's file). */
  nativeRef?: string | null;
  event: EntryEvent;
}

/** `GET …/chats/{id}/entries` */
export interface EntriesPage {
  entries: ChatEntry[];
  rev: number;
  resetRev: number;
  hasMore: boolean;
  reload: boolean;
  state?: ChatStateDoc | null;
}

/** One piece of what is not finished yet. */
export interface LivePart {
  key: string;
  turn: string | null;
  ts: string;
  event: EntryEvent;
}

export type Known = "yes" | "no" | "unknown";

/** The chat's own computer (ADR-121): what MC knows of it from its notes. */
export interface ChatPlace {
  state: "new" | "starting" | "on" | "paused" | "off" | "failed" | "disabled" | "gone";
  waiting: number;
  full: boolean | null;
  working: number | null;
  /** The disk is nearly full, or cannot be read: no computer starts. */
  disk: "low" | "unknown" | null;
  github: boolean;
  renewedAt: string | null;
  installing: { since: string } | null;
}

/** A device of a chat's state document (ADR-129, docs/specs/chat-devices.md). */
export interface ChatDeviceAsk {
  visit: string;
  wants: "access" | "more";
  why: string | null;
  command: string | null;
  at: string | null;
}

export interface ChatDevice {
  id: string;
  /** The host's slug. */
  name: string;
  visit: string;
  from: string | null;
  until: string | null;
  /** `running` or `unsure`: an end that is not confirmed; `null`: none. */
  ending: "running" | "unsure" | null;
  ask: ChatDeviceAsk | null;
}

/** The GitHub project a chat works on, in a copy of its own (ADR-124). */
export interface ChatProject {
  name: string;
  /** Everybody can read what is proposed there. */
  public: boolean;
  branch: string;
  /** The project's main branch, which is not named to a person; `null` = not known. */
  main: string | null;
  /** The day of the branch's newest change the copy holds. */
  at: string | null;
  /** `unreachable`: there is no copy, and no turn starts without one. */
  copy: "fetching" | "ready" | "unreachable";
  /** While `copy` is `fetching`: the disk keeps it from coming. */
  waits: "disk" | "disk_unknown" | null;
  /** Why there is no copy (`copy` is `unreachable`); any other word is "it did not work". */
  why: string | null;
  /** With `project_too_big`: the first limit it went over. */
  tooBig: { what: string; most: number } | null;
}

/** Only `confirmed` may be shown as the state. */
export interface Confirmed<T> {
  requested?: T | null;
  confirmed?: T | null;
}

/**
 * The state document (ADR-117 §4), "The state of the chat" in the contract.
 * No document (`null`) means: nothing is known, which is not "idle". Only the
 * fields this client reads are named here.
 */
export interface ChatStateDoc {
  rev: number;
  title?: string | null;
  /** For the program's logo only — never a condition. */
  harness?: string | null;
  /** Does anything of this chat still work: a turn, one the harness began by
   *  itself, or a helper after the reply? */
  working: Known;
  canStop?: Known;
  /** `unknown`: Argyelan holds a message of this chat and has read no journal
   *  of it yet. Never idle. */
  turn?: { status: string | null } | null;
  /** Helpers at work, and the keys of the steps that started them. */
  background?: { running: number; steps: string[] } | null;
  /** Messages that are no entry yet. */
  queue?: QueuedMessage[];
  /** The last sign of life of the chat's program, by the server's clock. */
  heardAt?: string | null;
  /** The chat's program does not start. `nextTry`: when it is tried again by
   *  itself (in the past: right now); null = with the next message. */
  notOpen?: { since: string | null; reason: string | null; nextTry: string | null } | null;
  lastStop?: { turn: string | null; outcome: "stopped" | "incomplete" | "unknown"; at?: string | null } | null;
  model?: Confirmed<string> | null;
  /** `levels`: what this chat's program offers right now, in its order. Empty:
   *  it offers none, and nothing is chosen here. */
  effort?: (Confirmed<string> & { levels?: { value: string; name: string }[] }) | null;
  mode?: { value: string | null; options: { value: string; name: string }[] } | null;
  /** Who says model, effort and mode. `agent`: the chat has not begun, and
   *  this is what it begins with. */
  settingsFrom?: "chat" | "agent" | null;
  /** Each only when the program said it. `usedPct` needs a `size`. `at`: when it
   *  said so, by the server's clock. */
  context?: { usedPct?: number | null; used?: number | null; size?: number | null; at?: string | null; breakdown?: ContextBreakdown | null } | null;
  /** `false`: this person may only read. Missing: nobody has said so. */
  canSend?: boolean;
  /** The part of the server this chat belongs to is switched off: nothing can
   *  be sent, for nobody. Stop and taking back work. */
  paused?: boolean;
  /** Only while the devices switch is on and the chat has an open ask, an
   *  open window or an end that is not confirmed. */
  devices?: ChatDevice[];
  /** Only in a chat with a computer of its own (ADR-121). */
  place?: ChatPlace | null;
  /** Only in a chat that works on a GitHub project. */
  project?: ChatProject | null;
  /** `false`: something of this chat is missing (its `gap` entries). */
  record?: { complete: boolean } | null;
  /** What the harness can do (ADR-117 §9). `messageIds`: does it confirm the
   *  ids of messages? Without that this view is not for the chat. */
  /** `open`: a program that does not start can be asked to try at once. */
  capabilities?: { open?: boolean; cancel?: "yes" | "turn-boundary" | "no"; queue?: "native" | "adapter" | "no"; /** `yes`: a message sent while the agent works reaches it at its next step. */ steer?: "yes" | "no"; messageIds?: boolean; attachments?: string[]; attachmentLimits?: { bytes: number | null; count: number | null } | null } | null;
}

/** What fills the context, as the program counted it at one moment (`at`).
 *  The parts add up to what was used then; the program is only asked while
 *  nothing runs, so during work this is the last such moment. */
export interface ContextBreakdown {
  at: string | null;
  /** `system`, `tools`, `skills`, `memory`, `messages`; another id is shown
   *  by its `label`. Parts with nothing in them are left out. */
  parts: { id: string; label?: string | null; tokens: number }[];
  /** Kept free for summarising the chat when it gets full. */
  reserve?: number | null;
}

export interface QueuedMessage {
  /** `null`: sent from the other view, without an id. */
  messageId: string | null;
  /** `accepted`: Argyelan has it, more is not known. `steering`: handed to the
   *  working agent, its program has not said that it has it yet. */
  /** `held`: Argyelan keeps it for the work that runs, until the agent's next step; it can still be taken back. */
  state: "accepted" | "queued" | "starting" | "handed_over" | "held" | "steering" | "lost";
  /** Why it is lost, as a code. `cancelled`: a stop came first. */
  reason?: string | null;
  origin?: MessageEvent["origin"];
  record?: Written | null;
  at?: string | null;
  /** A preview: never sent again, never put into the field. */
  text: string;
  /** The length of the whole text, when the preview is shorter. */
  chars?: number | null;
  attachments?: SentAttachment[] | null;
}

export interface SentAttachment {
  id: string;
  name: string;
  size?: number | null;
  mime?: string | null;
}

/** One file of a chat's working folder, relative to it. */
export interface ChatFile {
  path: string;
  name: string;
}

/** `GET …/files`: the folder as the agent names it and its best matches. */
export interface ChatFileList {
  root: string;
  files: ChatFile[];
  /** The folder was larger than one listing walks. */
  truncated: boolean;
}

/** One slash command of the chat's program, without its `/`. */
export interface ChatCommand {
  name: string;
  description: string | null;
}

/** `GET …/commands`: the commands the chat's program reports. */
export interface ChatCommandList {
  commands: ChatCommand[];
}

/** What became of a sent message; `null` = it is accepted, more is not known. */
export interface Delivery {
  state: "accepted" | "queued" | "starting" | "handed_over" | "ended" | "lost" | "withdrawn" | "dismissed";
  attempt?: number;
  reason?: string | null;
}
