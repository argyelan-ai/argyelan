// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

const dict: Record<string, string> = {
  "conversation.screen.live": "Live",
  "conversation.screen.its": "Its computer",
  "conversation.screen.lost": "Connection lost.",
  "conversation.screen.rest": "Its browser is open",
  "conversation.screen.restHint": "Watch or take over",
  "conversation.screen.restWatch": "Watch",
  "conversation.screen.other": "Somebody else is in control.",
  "conversation.screen.restYou": "You are still in control",
  "conversation.screen.restYouHint": "The agent waits for you",
  "conversation.screen.watch": "Watch the computer",
  "conversation.screen.screenAlt": "Screen of the computer",
};

vi.mock("next-intl", () => ({
  useTranslations: (ns?: string) => (key: string) => dict[ns ? `${ns}.${key}` : key] ?? key,
  useLocale: () => "en",
}));

vi.mock("@/lib/chatCore/computerWindow", () => ({
  openComputer: vi.fn(),
  useComputerWindow: () => null,
}));

let current: {
  frame: string | null;
  state: { screen: string; control?: string } | null;
  pointer: { x: number; y: number } | null;
  connection: "connecting" | "open" | "lost" | "closed";
} = { frame: null, state: null, pointer: null, connection: "connecting" };

vi.mock("../useScreen", () => ({ useScreen: () => current }));

import { ScreenCard } from "../ScreenCard";

afterEach(() => {
  cleanup();
});

describe("ScreenCard", () => {
  it("at rest: a row that says whose turn it is, and nothing once the browser is closed", () => {
    const base = { frame: "data:image/jpeg;base64,AA==", pointer: null, connection: "open" as const };
    current = { ...base, state: { screen: "live", control: "agent" } };
    render(<ScreenCard chatId="c" on rest />);
    expect(screen.getByTestId("screen-rest")).toHaveTextContent("Its browser is openWatch or take over");
    cleanup();
    current = { ...base, state: { screen: "live", control: "you" } };
    render(<ScreenCard chatId="c" on rest />);
    expect(screen.getByTestId("screen-rest")).toHaveTextContent("You are still in controlThe agent waits for you");
    cleanup();
    current = { ...base, state: { screen: "live", control: "other" } };
    render(<ScreenCard chatId="c" on rest />);
    expect(screen.getByTestId("screen-rest")).toHaveTextContent("Its browser is openSomebody else is in control.");
    cleanup();
    current = { ...base, state: { screen: "live", control: "agent" } };
    render(<ScreenCard chatId="c" on rest mayTake={false} />);
    expect(screen.getByTestId("screen-rest").textContent).toBe("Its browser is openWatch");
    cleanup();
    current = { ...base, state: { screen: "off" } };
    render(<ScreenCard chatId="c" on rest />);
    expect(screen.queryByTestId("screen-rest")).toBeNull();
  });

  it("hides the pointer and dims the picture while lost", () => {
    current = {
      frame: "data:image/jpeg;base64,AA==",
      state: { screen: "live" },
      pointer: { x: 1, y: 2 },
      connection: "lost",
    };
    render(<ScreenCard chatId="c" on />);
    expect(screen.queryByTestId("screen-pointer")).toBeNull();
    expect(screen.getByRole("img").className).toContain("opacity-40");
  });

  it("shows the pointer while open", () => {
    current = {
      frame: "data:image/jpeg;base64,AA==",
      state: { screen: "live" },
      pointer: { x: 1, y: 2 },
      connection: "open",
    };
    render(<ScreenCard chatId="c" on />);
    expect(screen.getByTestId("screen-pointer")).toBeTruthy();
  });

  it("draws nothing when closed", () => {
    current = {
      frame: "data:image/jpeg;base64,AA==",
      state: { screen: "live" },
      pointer: { x: 1, y: 2 },
      connection: "closed",
    };
    const { container } = render(<ScreenCard chatId="c" on />);
    expect(container.firstChild).toBeNull();
    expect(screen.queryByTestId("screen-pointer")).toBeNull();
  });
});
