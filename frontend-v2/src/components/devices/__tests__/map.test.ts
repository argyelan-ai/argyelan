import { describe, expect, it } from "vitest";
import { parseTime, mapDevice, mapVisitPage } from "../map";

const raw = (over: Record<string, unknown> = {}) => ({
  id: "h1", slug: "pc", name: "Study", address: "192.0.2.20", account: "argyelan",
  setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 KEY", checkedAt: null,
  removingSince: null, openVisits: [], ...over,
});

describe("server words to view words", () => {
  it("maps every reach the server names and never makes a missing one an error", () => {
    const reach = (r: unknown) => mapDevice(raw({ reach: r }))!.reach;
    expect(reach("ok")).toBe("ok");
    expect(reach("changed")).toBe("changed");
    expect(reach(null)).toBe("unreachable");
    expect(reach("off")).toBe("unreachable");
    expect(reach("closed")).toBe("unreachable");
    expect(reach("refused")).toBe("unreachable");
    expect(reach("something-new")).toBe("unreachable");
  });

  it("maps setup and does not let an unknown setup look ready", () => {
    const setup = (s: unknown) => mapDevice(raw({ setup: s }))!.setup;
    expect(["none", "waiting", "ready", "removing"].map(setup)).toEqual(["none", "waiting", "ready", "removing"]);
    expect(setup("invented")).toBe("waiting");
  });

  it("reads ISO times and keeps a visit of two chats apart", () => {
    const d = mapDevice(raw({
      openVisits: [
        { id: "v1", hostId: "h1", chatId: "c1", chatTitle: "One", state: "open", openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z" },
        { id: "v2", hostId: "h1", chatId: "c2", chatTitle: "Two", state: "open", openedAt: "2027-01-02T09:00:00+02:00", until: "2027-01-02T10:00:00+02:00" },
      ],
    }))!;
    expect(d.grants).toHaveLength(2);
    expect(d.grants[0]).toMatchObject({ chatId: "c1", chat: "One", from: Date.parse("2027-01-02T10:00:00Z"), until: Date.parse("2027-01-02T11:00:00Z") });
    expect(d.grants[1].from).toBe(Date.parse("2027-01-02T07:00:00Z"));
  });

  it("an unknown visit word looks like a stop that is not confirmed, never like access or nothing", () => {
    const d = mapDevice(raw({ openVisits: [{ id: "v", hostId: "h1", chatId: "c", chatTitle: "Chat", state: "weird", openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z" }] }))!;
    expect(d.grants[0].ending).toBe("unsure");
  });

  it("reads the visit's ending field: open with null is access, running stays running, rest is unsure", () => {
    const visit = (over: Record<string, unknown> = {}) => ({
      id: "v", hostId: "h1", chatId: "c", chatTitle: "Chat", state: "open",
      openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z", ending: null, ...over,
    });
    const ending = (v: Record<string, unknown>) => mapDevice(raw({ openVisits: [v] }))!.grants[0].ending;
    expect(ending(visit())).toBeUndefined();
    expect(ending(visit({ ending: "running" }))).toBe("running");
    expect(ending(visit({ ending: "unsure" }))).toBe("unsure");
    expect(ending(visit({ ending: "whatever" }))).toBe("unsure");
    const missing = { ...visit() } as Record<string, unknown>;
    delete missing.ending;
    expect(ending(missing)).toBe("unsure");
    expect(ending(visit({ state: "ended", ending: "running" }))).toBe("running");
    expect(ending(visit({ state: "ended", ending: null }))).toBe("unsure");
  });

  it("keeps a visit whose chat was deleted (chatId null)", () => {
    const d = mapDevice(raw({
      openVisits: [{ id: "v", hostId: "h1", chatId: null, chatTitle: null, state: "ended", openedAt: "2027-01-02T10:00:00Z", until: "2027-01-02T11:00:00Z", ending: "running" }],
    }))!;
    expect(d.grants).toHaveLength(1);
    expect(d.grants[0]).toMatchObject({ chatId: null, chat: "", ending: "running" });
  });

  it("reads checkedAt as a time and keeps an absent address empty", () => {
    const d = mapDevice(raw({ address: null, checkedAt: "2027-01-02T10:00:00Z" }))!;
    expect(d.address).toBe("");
    expect(d.checkedAt).toBe(Date.parse("2027-01-02T10:00:00Z"));
    expect(mapDevice(raw({ checkedAt: null }))!.checkedAt).toBeNull();
  });

  it("history visits and runs keep times, output and unknown words", () => {
    const page = mapVisitPage({
      visits: [{
        id: "v", hostId: "h1", chatId: "c", chatTitle: "Chat", state: "open", wants: "access", why: "w", command: "c",
        askedAt: "2027-01-02T10:00:00Z", askUntil: null, span: "hour", openedAt: "2027-01-02T10:00:00Z",
        until: "2027-01-02T11:00:00Z", endedAt: null, endedWhy: null, createdAt: "2027-01-02T09:59:00Z",
        runs: [{ id: "r", command: "Get-Date", startedAt: "2027-01-02T10:05:00Z", state: "odd", reason: null, exitCode: null, seconds: 2, output: "ok", cut: false, masked: 3 }],
      }],
      hasMore: true,
      nextBefore: "v",
    })!;
    expect(page.visits[0]).toMatchObject({ id: "v", chat: "Chat", from: Date.parse("2027-01-02T10:00:00Z"), until: Date.parse("2027-01-02T11:00:00Z") });
    expect(page.visits[0].runs[0]).toMatchObject({ id: "r", at: "2027-01-02T10:05:00Z", command: "Get-Date", state: "unknown", output: "ok" });
    expect(page.visits[0].runs[0].cut).toBeFalsy();
    expect(page.hasMore).toBe(true);
    expect(page.nextBefore).toBe("v");
  });

  it("drops a malformed device, and time parsing never throws", () => {
    expect(mapDevice({ slug: "x" })).toBeNull();
    expect(parseTime("not a time")).toBeNull();
    expect(parseTime(null)).toBeNull();
    expect(parseTime("2027-01-02T10:00:00Z")).toBe(Date.parse("2027-01-02T10:00:00Z"));
  });
});
