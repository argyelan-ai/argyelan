import { terminalText, type StepStatus } from "./steps";
import type { TimelineItem } from "./timeline";

export interface ConsoleCommand {
  key: string;
  command: string;
  output?: string;
  status: StepStatus;
  exitCode?: number;
  began?: string | null;
  ended?: string | null;
}

const LIMIT = 200;

/** Every command of the conversation, oldest first, with only what was recorded. */
export function commandsOf(items: TimelineItem[]): { commands: ConsoleCommand[]; cut: boolean } {
  const commands: ConsoleCommand[] = [];
  for (const item of items) {
    if (item.type !== "turn") continue;
    for (const step of item.steps) {
      if (step.kind !== "command") continue;
      commands.push({
        key: step.key,
        command: terminalText(step.object ?? ""),
        status: step.status,
        ...(step.output == null ? {} : { output: terminalText(step.output) }),
        ...(typeof step.exitCode === "number" ? { exitCode: step.exitCode } : {}),
        ...(step.began == null ? {} : { began: step.began }),
        ...(step.ended == null ? {} : { ended: step.ended }),
      });
    }
  }
  const cut = commands.length > LIMIT;
  return { commands: cut ? commands.slice(-LIMIT) : commands, cut };
}
