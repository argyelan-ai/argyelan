import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { AUTH_TOKEN_KEY, USER_INFO_KEY } from "@/lib/api";

vi.mock("next/navigation", () => ({ usePathname: () => "/" }));
vi.mock("@/hooks/usePageBeacon", () => ({ usePageBeacon: () => {} }));
vi.mock("@/hooks/useKeyboardInset", () => ({ useKeyboardInset: () => {} }));
vi.mock("@/lib/theme", () => ({ startThemeSync: () => () => {} }));
vi.mock("@/components/voice/live/VoiceLiveCall", () => ({
  VoiceCallRoot: ({ children }: { children: ReactNode }) => children,
}));

import { Providers } from "@/app/providers";
import { resetLeaving } from "@/lib/leaveAccount";

afterEach(() => {
  cleanup();
  resetLeaving();
  localStorage.clear();
  sessionStorage.clear();
});

describe("Providers", () => {
  it("mounts the cross-tab session watcher", () => {
    const admin = { id: "u-admin", email: "admin@example.test", name: "Admin", role: "admin" };
    const member = { id: "u-member", email: "m@example.test", name: "Member", role: "viewer" };
    localStorage.setItem(AUTH_TOKEN_KEY, "token-a");
    localStorage.setItem(USER_INFO_KEY, JSON.stringify(admin));
    sessionStorage.setItem("mc.bench.w1.truncationAck", "[]");
    sessionStorage.setItem("mc_locale_reload", "de");
    render(<Providers><div>page</div></Providers>);

    localStorage.setItem(AUTH_TOKEN_KEY, "token-b");
    localStorage.setItem(USER_INFO_KEY, JSON.stringify(member));
    window.dispatchEvent(new StorageEvent("storage", { key: USER_INFO_KEY, newValue: JSON.stringify(member) }));

    expect(sessionStorage.getItem("mc.bench.w1.truncationAck")).toBeNull();
    expect(sessionStorage.getItem("mc_locale_reload")).toBe("de");
  });
});
