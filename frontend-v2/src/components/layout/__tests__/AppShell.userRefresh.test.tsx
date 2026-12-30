/**
 * AppShell — the signed-in user comes from the server, not only from the
 * login form's localStorage copy.
 *
 * With a token but no (or an outdated) `mc_user` entry, the shell showed "?"
 * as avatar, "—" as name and the wrong role until the next login. It now asks
 * /auth/me once and stores the answer.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, waitFor } from "@testing-library/react";

const setCurrentUser = vi.fn();
const me = vi.fn();
const setStoredUser = vi.fn();
let token = "t";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/api", () => ({
  getToken: () => token,
  getStoredUser: () => null,
  setStoredUser: (u: unknown) => setStoredUser(u),
  api: { auth: { me: () => me() } },
}));
vi.mock("@/lib/store", () => ({
  useAppStore: () => ({ setCurrentUser }),
}));
vi.mock("@/hooks/useKeyboardShortcuts", () => ({ useKeyboardShortcuts: vi.fn() }));
vi.mock("../MobileNav", () => ({
  __esModule: true,
  default: () => null,
  MobileNavProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock("../ChatSidebar", () => ({ ChatSidebar: () => null }));
vi.mock("@/components/shared/CommandPalette", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/shared/ToastRenderer", () => ({ __esModule: true, default: () => null }));
vi.mock("@/components/voice/VoiceWidget", () => ({
  VoiceProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  VoiceOverlay: () => null,
}));

vi.mock("@/lib/boards", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/boards")>()),
  useBoardsBootstrap: () => {},
}));
async function renderShell() {
  // Fresh module resets AppShell's once-per-page-load userRefreshed guard.
  vi.resetModules();
  const { default: AppShell } = await import("../AppShell");
  return render(<AppShell>content</AppShell>);
}

beforeEach(() => {
  vi.clearAllMocks();
  token = "t";
});

describe("AppShell user refresh", () => {
  it("loads /auth/me when no user is stored and keeps the answer", async () => {
    const user = { id: "u1", email: "op@example.com", name: "Operator", role: "admin" };
    me.mockResolvedValue(user);
    await renderShell();
    await waitFor(() => expect(setCurrentUser).toHaveBeenCalledWith(user));
    expect(setStoredUser).toHaveBeenCalledWith(user);
  });

  it("does not store a profile answer after the token changed", async () => {
    const user = { id: "u1", email: "op@example.com", name: "Operator", role: "admin" };
    const pending = Promise.withResolvers<typeof user>();
    me.mockReturnValue(pending.promise);
    await renderShell();
    await waitFor(() => expect(me).toHaveBeenCalled());
    token = "other";
    await act(async () => {
      pending.resolve(user);
    });
    expect(setStoredUser).not.toHaveBeenCalled();
    expect(setCurrentUser).not.toHaveBeenCalled();
  });
});
