// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

const dict: Record<string, string> = {
  "conversation.screen.live": "Live",
  "conversation.screen.its": "Its computer",
  "conversation.screen.lost": "Connection lost.",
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
  state: { screen: string } | null;
  pointer: { x: number; y: number } | null;
  connection: "connecting" | "open" | "lost" | "closed";
} = { frame: null, state: null, pointer: null, connection: "connecting" };

vi.mock("../useScreen", () => ({ useScreen: () => current }));

import { ScreenCard } from "../ScreenCard";

afterEach(() => {
  cleanup();
});

describe("ScreenCard", () => {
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
