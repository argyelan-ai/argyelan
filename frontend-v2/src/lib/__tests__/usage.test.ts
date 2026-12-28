import { describe, expect, it } from "vitest";
import {
  formatShare,
  usageWeekOf,
  weekNumber,
  type DailyMetrics,
} from "../usage";
import { mkDaily } from "./usageFixtures";

describe("usage helpers", () => {
  it("reads the ISO week number", () => {
    expect(weekNumber("2026-W09")).toBe(9);
    expect(weekNumber("2026-W40")).toBe(40);
  });

  it("formats shares per locale", () => {
    expect(formatShare(0.049, "en")).toBe("4.9%");
    expect(formatShare(0.25, "en")).toBe("25%");
    expect(formatShare(null, "en")).toBeNull();
  });

  it("returns the usage week only when there is one", () => {
    const base: DailyMetrics = mkDaily();
    expect(usageWeekOf(base)?.week).toBe("2026-W40");
    expect(usageWeekOf({ ...base, usage_week: null })).toBeNull();
    expect(usageWeekOf({ ...base, usage_week: { error: true } })).toBeNull();
    expect(usageWeekOf(undefined)).toBeNull();
  });
});
