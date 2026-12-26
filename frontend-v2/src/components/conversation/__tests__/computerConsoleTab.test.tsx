// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { Step } from "@/lib/chatCore/steps";
import type { TimelineItem } from "@/lib/chatCore/timeline";

const state = vi.hoisted(() => ({
  tab: "screen" as "screen" | "files" | "console",
  open: vi.fn(),
  close: vi.fn(),
  dict: {
    "conversation.computer.title": "Computer of this chat",
    "conversation.screen.tab": "Screen",
    "conversation.screen.console": "Console",
    "conversation.computerFiles.title": "Files",
  } as Record<string, string>,
}));

vi.mock("next-intl", () => ({
  useTranslations: (ns?: string) => (key: string) => state.dict[ns ? `${ns}.${key}` : key] ?? key,
  useLocale: () => "en",
}));

vi.mock("@/lib/chatCore/computerWindow", () => ({
  useComputerWindow: () => ({ tab: state.tab }),
  openComputer: (...args: unknown[]) => state.open(...args),
  closeComputer: (...args: unknown[]) => state.close(...args),
}));

vi.mock("@/lib/chatCore/console", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/chatCore/console")>();
  return { ...actual, commandsOf: vi.fn(actual.commandsOf) };
});

vi.mock("@/components/foundation/Overlay", () => ({
  Dialog: ({ children }: { children?: unknown }) => <div>{children as never}</div>,
  usePhone: () => false,
}));

vi.mock("@/components/foundation/Tabs", () => ({
  Tabs: ({ items, value, onValueChange, children }: { items: { value: string; label: string }[]; value: string; onValueChange: (v: string) => void; children?: unknown }) => (
    <div>
      {items.map((item) => (
        <button key={item.value} type="button" aria-pressed={value === item.value} onClick={() => onValueChange(item.value)}>
          {item.label}
        </button>
      ))}
      {children as never}
    </div>
  ),
  TabPanel: ({ value, children }: { value: string; children?: unknown }) => <div data-panel={value}>{children as never}</div>,
}));

vi.mock("../ChatFilesPage", () => ({ ChatFilesPage: () => <div data-files /> }));
vi.mock("../ComputerPage", () => ({ ComputerPage: () => <div data-computer /> }));
vi.mock("../ScreenView", () => ({ ScreenView: () => <div data-screen /> }));
vi.mock("../usePlaceFiles", () => ({ usePlaceFiles: () => ({ reload: () => {} }) }));

import { commandsOf } from "@/lib/chatCore/console";
import { ComputerWindow } from "../ComputerWindow";

const step = (key: string): Step => ({
  key,
  kind: "command",
  status: "done",
  began: null,
  object: `echo ${key}`,
});

const turn = (steps: Step[]): TimelineItem =>
  ({
    type: "turn",
    key: "t",
    at: { ts: null, seq: 0 },
    turn: null,
    turnId: null,
    steps,
    waiting: [],
    answers: [],
    files: [],
  }) as TimelineItem;

const props = { chatId: "c", place: { state: "on" } as never, turnEnd: 0, running: false, isAdmin: false };

beforeEach(() => {
  state.tab = "screen";
  state.open.mockClear();
  state.close.mockClear();
  vi.mocked(commandsOf).mockClear();
});

afterEach(() => {
  cleanup();
});

describe("ComputerWindow", () => {
  it("shows the Console tab as the third tab and opens it", () => {
    render(<ComputerWindow {...props} items={[]} />);
    const tabs = screen.getAllByRole("button").filter((b) => ["Screen", "Files", "Console"].includes(b.textContent ?? ""));
    expect(tabs.map((b) => b.textContent)).toEqual(["Screen", "Files", "Console"]);
    fireEvent.click(screen.getByRole("button", { name: "Console" }));
    expect(state.open).toHaveBeenCalledWith("c", "console");
  });

  it("computes commands only while the Console tab is shown", () => {
    state.tab = "files";
    const items = [turn([step("c")])];
    const { rerender } = render(<ComputerWindow {...props} items={items} />);
    expect(commandsOf).not.toHaveBeenCalled();
    state.tab = "console";
    rerender(<ComputerWindow {...props} items={items} />);
    expect(commandsOf).toHaveBeenCalledTimes(1);
    expect(screen.getByText("$ echo c")).toBeTruthy();
  });
});
