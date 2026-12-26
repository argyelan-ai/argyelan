// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

const dict: Record<string, string> = {
  "conversation.screen.off": "The screen is off.",
  "conversation.screen.failed": "The screen could not be shown.",
  "conversation.screen.closed": "This chat's computer cannot be shown.",
  "conversation.screen.lost": "Connection lost.",
  "conversation.screen.starting": "Starting the screen …",
  "conversation.screen.watching": "Watching.",
  "conversation.screen.live": "Live",
  "conversation.screen.connecting": "Connecting …",
  "conversation.screen.fullscreen": "Full screen",
  "conversation.screen.closeFullscreen": "Close full screen",
  "conversation.screen.fullscreenTitle": "Screen, full screen",
  "conversation.screen.screenAlt": "Screen of the computer",
  "conversation.screen.addressLocked": "Encrypted connection",
  "conversation.screen.notSecure": "Not secure",
};

vi.mock("next-intl", () => ({
  useTranslations: (ns?: string) => (key: string) => dict[ns ? `${ns}.${key}` : key] ?? key,
  useLocale: () => "en",
}));

import { ScreenView } from "../ScreenView";

const state = {
  screen: "live",
  width: 400,
  height: 300,
  page: { url: "https://example.com/path" },
} as never;
const pointer = { x: 10, y: 20, click: false } as never;

afterEach(() => {
  cleanup();
});

describe("ScreenView", () => {
  it("hides the pointer and dims the address line while the line is lost", () => {
    const { container } = render(
      <ScreenView frame="data:image/jpeg;base64,AA==" state={state} pointer={pointer} connection="lost" />,
    );
    expect(screen.queryByTestId("screen-pointer")).toBeNull();
    expect(screen.getByTestId("screen-address-line").className).toContain("opacity-40");
    expect(container.querySelector("img")?.className).toContain("opacity-40");
  });

  it("hides the pointer and dims the address line when closed", () => {
    render(<ScreenView frame="data:image/jpeg;base64,AA==" state={state} pointer={pointer} connection="closed" />);
    expect(screen.queryByTestId("screen-pointer")).toBeNull();
    expect(screen.getByTestId("screen-address-line").className).toContain("opacity-40");
  });

  it("shows the pointer and no dimming while open", () => {
    render(<ScreenView frame="data:image/jpeg;base64,AA==" state={state} pointer={pointer} connection="open" />);
    expect(screen.getByTestId("screen-pointer")).toBeTruthy();
    expect(screen.getByTestId("screen-address-line").className).not.toContain("opacity-40");
  });

  it("hides the pointer in full screen while the line is lost", () => {
    render(<ScreenView frame="data:image/jpeg;base64,AA==" state={state} pointer={pointer} connection="lost" />);
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(screen.getByTestId("screen-fullscreen")).toBeTruthy();
    expect(screen.queryByTestId("screen-fullscreen-pointer")).toBeNull();
  });
});
