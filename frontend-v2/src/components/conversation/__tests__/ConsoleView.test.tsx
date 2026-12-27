// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { Step } from "@/lib/chatCore/steps";
import type { TimelineItem } from "@/lib/chatCore/timeline";
import { MASK } from "@/lib/maskSecrets";

const i18n = vi.hoisted(() => ({
  locale: "en",
  dict: {
    en: {
      "conversation.console.empty": "No commands yet.",
      "conversation.console.cut": "Older commands are in the conversation.",
      "conversation.console.part": "Only commands from the loaded part of the conversation are shown here.",
      "conversation.console.exitCode": "Exit code {code}",
      "conversation.console.showAll": "Show all {count} lines",
      "conversation.message.less": "Show less",
      "conversation.step.failed": "failed",
      "conversation.step.stopped": "stopped",
      "conversation.step.unfinished": "no result",
      "conversation.step.runningPlain": "running",
    },
    de: {
      "conversation.console.empty": "Noch keine Befehle.", // lang-de-ok
      "conversation.console.cut": "Ältere Befehle stehen im Gespräch.", // lang-de-ok
      "conversation.console.part": "Hier stehen nur die Befehle aus dem geladenen Teil des Gesprächs.", // lang-de-ok
      "conversation.console.exitCode": "Exit-Code {code}", // lang-de-ok
      "conversation.console.showAll": "Alle {count} Zeilen anzeigen", // lang-de-ok
      "conversation.message.less": "Weniger anzeigen", // lang-de-ok
      "conversation.step.failed": "fehlgeschlagen", // lang-de-ok
      "conversation.step.stopped": "gestoppt", // lang-de-ok
      "conversation.step.unfinished": "kein Ergebnis", // lang-de-ok
      "conversation.step.runningPlain": "läuft", // lang-de-ok
    },
  },
}));

vi.mock("next-intl", () => ({
  useTranslations: (ns?: string) => (key: string, values?: Record<string, unknown>) => {
    const full = ns ? `${ns}.${key}` : key;
    const raw = (i18n.dict as Record<string, Record<string, string>>)[i18n.locale][full] ?? full;
    return raw.replace(/\{(\w+)\}/g, (_, name: string) => String(values?.[name] ?? ""));
  },
  useLocale: () => i18n.locale,
}));

vi.mock("@/hooks/useNow", () => ({ useNow: () => {} }));
vi.mock("@/lib/chatCore/transport", () => ({ serverNow: () => Date.parse("2026-01-01T00:00:14Z") }));
vi.mock("@/lib/chatCore/console", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/chatCore/console")>();
  return { ...actual, commandsOf: vi.fn(actual.commandsOf) };
});

import { commandsOf } from "@/lib/chatCore/console";
import { ConsoleView } from "../ConsoleView";

const step = (key: string, extra: Partial<Step> = {}): Step => ({
  key,
  kind: "command",
  status: "done",
  began: null,
  object: `echo ${key}`,
  ...extra,
});

const turn = (steps: Step[]): TimelineItem =>
  ({
    type: "turn",
    key: `turn:${steps.map((s) => s.key).join(",")}`,
    at: { ts: null, seq: 0 },
    turn: null,
    turnId: null,
    steps,
    waiting: [],
    answers: [],
    files: [],
  }) as TimelineItem;

beforeEach(() => {
  i18n.locale = "en";
  vi.mocked(commandsOf).mockClear();
});

afterEach(() => {
  cleanup();
});

describe("ConsoleView", () => {
  it("masks secrets in command and output", () => {
    const { container } = render(
      <ConsoleView
        active
        items={[turn([step("c", { object: "echo password=hunter2", output: "token: shh-secret" })])]}
      />,
    );
    const text = container.textContent ?? "";
    expect(text).toContain(`$ echo password=${MASK}`);
    expect(text).toContain(`token: ${MASK}`);
    expect(text).not.toContain("hunter2");
    expect(text).not.toContain("shh-secret");
  });

  it("shows the last 40 lines and opens all of them", () => {
    const output = Array.from({ length: 50 }, (_, i) => `L${String(i + 1).padStart(2, "0")}`).join("\n");
    render(<ConsoleView active items={[turn([step("c", { output })])]} />);
    expect(screen.queryByText(/L01/)).toBeNull();
    expect(screen.getByText(/L11/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show all 50 lines" }));
    expect(screen.getByText(/L01/)).toBeTruthy();
  });

  it("shows running, failed, stopped and unfinished states", () => {
    const { rerender, container } = render(
      <ConsoleView
        active
        items={[turn([step("run", { status: "running", began: "2026-01-01T00:00:00Z" })])]}
      />,
    );
    expect(screen.getByText("0:14")).toBeTruthy();

    rerender(
      <ConsoleView active items={[turn([step("fail", { status: "failed", exitCode: 2 })])]} />,
    );
    expect(container.textContent).toContain("Exit code 2");
    expect(screen.getByText("Exit code 2").className).toContain("text-ui-destructive");

    rerender(<ConsoleView active items={[turn([step("stop", { status: "stopped" })])]} />);
    expect(screen.getByText("stopped")).toBeTruthy();

    rerender(<ConsoleView active items={[turn([step("over", { status: "unfinished" })])]} />);
    expect(screen.getByText("no result")).toBeTruthy();
  });

  it("speaks both languages", () => {
    i18n.locale = "de";
    const { rerender } = render(<ConsoleView active items={[]} />);
    expect(screen.getByText("Noch keine Befehle.")).toBeTruthy(); // lang-de-ok
    const many = Array.from({ length: 201 }, (_, i) => step(`c${i}`));
    rerender(<ConsoleView active items={[turn(many)]} />);
    expect(screen.getByText("Ältere Befehle stehen im Gespräch.")).toBeTruthy(); // lang-de-ok
  });

  it("says that it only knows the loaded part of the conversation", () => {
    const { rerender } = render(<ConsoleView active more items={[turn([step("c")])]} />);
    expect(screen.getByText("Only commands from the loaded part of the conversation are shown here.")).toBeTruthy();
    rerender(<ConsoleView active more items={[]} />);
    expect(screen.getByText("Only commands from the loaded part of the conversation are shown here.")).toBeTruthy();
    expect(screen.queryByText("No commands yet.")).toBeNull();
    rerender(<ConsoleView active items={[turn([step("c")])]} />);
    expect(screen.queryByText("Only commands from the loaded part of the conversation are shown here.")).toBeNull();
  });

  it("computes nothing while another tab is shown", () => {
    const items = [turn([step("c")])];
    const { rerender, container } = render(<ConsoleView active={false} items={items} />);
    expect(commandsOf).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain("$ echo c");
    rerender(<ConsoleView active items={items} />);
    expect(commandsOf).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("$ echo c");
  });
});
