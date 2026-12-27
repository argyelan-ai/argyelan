import { afterEach, describe, expect, it } from "vitest";
import {
  COMPUTER_PANEL_COMFORT,
  COMPUTER_PANEL_MIN,
  CONVERSATION_COMFORT,
  COMPUTER_PANEL_WIDTH_KEY,
  CONVERSATION_MIN,
  computerPanelWidth,
  currentSidebarWidth,
  loadComputerPanelWidth,
  panelFitsBeside,
  saveComputerPanelWidth,
  sidebarMustYield,
} from "../computerPanel";

afterEach(() => window.localStorage.clear());

describe("computer panel width", () => {
  it("starts a little over half of the room and keeps the conversation's floor", () => {
    expect(computerPanelWidth(null, 1140)).toBe(627);
    expect(computerPanelWidth(2000, 1140)).toBe(1140 - CONVERSATION_MIN);
    expect(computerPanelWidth(100, 1140)).toBe(COMPUTER_PANEL_MIN);
  });

  it("before the room is measured only the floor applies", () => {
    expect(computerPanelWidth(null, 0)).toBe(COMPUTER_PANEL_MIN);
    expect(computerPanelWidth(900, 0)).toBe(900);
  });

  it("a width remembered on a wide screen shrinks on a narrow one", () => {
    expect(computerPanelWidth(900, 800)).toBe(800 - CONVERSATION_MIN);
  });

  it("is remembered on this device and forgotten on reset; garbage is no width", () => {
    saveComputerPanelWidth(512.4);
    expect(window.localStorage.getItem(COMPUTER_PANEL_WIDTH_KEY)).toBe("512");
    expect(loadComputerPanelWidth()).toBe(512);
    saveComputerPanelWidth(null);
    expect(loadComputerPanelWidth()).toBeNull();
    window.localStorage.setItem(COMPUTER_PANEL_WIDTH_KEY, "wide");
    expect(loadComputerPanelWidth()).toBeNull();
  });
});

describe("when the chat list steps aside", () => {
  it("when, beside the list, conversation and panel would not both be comfortable", () => {
    expect(panelFitsBeside(CONVERSATION_MIN + COMPUTER_PANEL_MIN)).toBe(true);
    expect(panelFitsBeside(CONVERSATION_MIN + COMPUTER_PANEL_MIN - 1)).toBe(false);
    expect(sidebarMustYield(1440, 300)).toBe(false);
    expect(sidebarMustYield(300 + CONVERSATION_COMFORT + COMPUTER_PANEL_COMFORT, 300)).toBe(false);
    expect(sidebarMustYield(300 + CONVERSATION_COMFORT + COMPUTER_PANEL_COMFORT - 1, 300)).toBe(true);
    // The operator's upright PC window: the list folds, the panel gets the room.
    expect(sidebarMustYield(1085, 300)).toBe(true);
    expect(computerPanelWidth(null, 1085)).toBe(597);
    expect(sidebarMustYield(900, 300)).toBe(true);
    expect(sidebarMustYield(0, 300)).toBe(false);
  });

  it("reads the list as wide as the person made it", () => {
    expect(currentSidebarWidth(1440)).toBe(300);
    window.localStorage.setItem("mc.sidebar.width", "400");
    expect(currentSidebarWidth(1440)).toBe(400);
    expect(sidebarMustYield(1440, currentSidebarWidth(1440))).toBe(false);
    expect(sidebarMustYield(1300, currentSidebarWidth(1300))).toBe(true);
  });
});
