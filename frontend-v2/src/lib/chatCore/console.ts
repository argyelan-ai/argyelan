import { terminalText, type Step, type StepStatus } from "./steps";
import type { TimelineItem } from "./timeline";

export interface ConsoleCommand {
  key: string;
  command: string;
  /** A device of the person; without it the chat's own computer. */
  device?: string;
  output?: string;
  status: StepStatus;
  exitCode?: number;
  began?: string | null;
  ended?: string | null;
}

const LIMIT = 200;

/** Outputs cleaned last time: a conversation grows by a step, its old outputs stay the same. */
let cleaned = new Map<string, string>();

/** The conversation's last commands, oldest first, with only what was recorded. */
export function commandsOf(items: TimelineItem[]): { commands: ConsoleCommand[]; cut: boolean } {
  const steps: Step[] = [];
  // From the newest on, so that a long conversation costs no more than its end.
  for (let i = items.length - 1; i >= 0 && steps.length <= LIMIT; i -= 1) {
    const item = items[i];
    if (item.type !== "turn") continue;
    for (let k = item.steps.length - 1; k >= 0 && steps.length <= LIMIT; k -= 1) if (item.steps[k].kind === "command") steps.push(item.steps[k]);
  }
  const cut = steps.length > LIMIT;
  const known = new Map<string, string>();
  const clean = (raw: string) => {
    const text = known.get(raw) ?? cleaned.get(raw) ?? terminalText(raw);
    known.set(raw, text);
    return text;
  };
  const commands = steps
    .slice(0, LIMIT)
    .reverse()
    .map((step) => ({
      key: step.key,
      command: clean(step.object ?? ""),
      status: step.status,
      ...(step.device ? { device: step.device } : {}),
      ...(step.output == null ? {} : { output: clean(step.output) }),
      ...(typeof step.exitCode === "number" ? { exitCode: step.exitCode } : {}),
      ...(step.began == null ? {} : { began: step.began }),
      ...(step.ended == null ? {} : { ended: step.ended }),
    }));
  cleaned = known;
  return { commands, cut };
}
