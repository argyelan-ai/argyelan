/** Settings › Insights: the switch "count everything on this computer". */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { UsageScopeCard } from "../UsageScopeCard";

const readers = [
  { id: "claude" as const, readable: false },
  { id: "hermes" as const, readable: false },
  { id: "boxes" as const, readable: true },
];

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(<QueryClientProvider client={qc}><UsageScopeCard /></QueryClientProvider>);
  return screen.getByRole("switch", { name: "Count everything on this computer" });
}

/** A server that keeps what was saved. */
function server(machine: boolean) {
  vi.spyOn(api.intelligence, "usageScope").mockImplementation(async () => ({ machine, readers }));
  return vi.spyOn(api.intelligence, "setUsageScope").mockImplementation(async (next) => ({ machine: (machine = next), readers }));
}

beforeEach(() => vi.restoreAllMocks());

describe("UsageScopeCard", () => {
  it("stands at once and stays locked until the state is known", () => {
    vi.spyOn(api.intelligence, "usageScope").mockReturnValue(new Promise(() => {}));
    const toggle = show();
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription("Claude, Grok, Hermes and your boxes too, only numbers, never content.");
  });

  it("is off as shipped; switching on saves it and says what cannot be read", async () => {
    const save = server(false);
    const toggle = show();
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(screen.queryByTestId("usage-scope-readers")).toBeNull();
    await userEvent.click(toggle);
    expect(save).toHaveBeenCalledWith(true);
    expect(await screen.findByTestId("usage-scope-readers")).toHaveTextContent(/^Claude on this computernot readableHermesnot readable$/);
    expect(toggle).toHaveAttribute("aria-checked", "true");
  });

  it("switches off again", async () => {
    const save = server(true);
    const toggle = show();
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
    await userEvent.click(toggle);
    expect(save).toHaveBeenCalledWith(false);
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "false"));
  });

  it("goes back and says so when saving failed", async () => {
    vi.spyOn(api.intelligence, "usageScope").mockResolvedValue({ machine: false, readers });
    vi.spyOn(api.intelligence, "setUsageScope").mockRejectedValue(new Error("boom"));
    const toggle = show();
    await waitFor(() => expect(toggle).toBeEnabled());
    await userEvent.click(toggle);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved");
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });

  it("offers to try again when the state did not load", async () => {
    vi.spyOn(api.intelligence, "usageScope").mockRejectedValueOnce(new Error("boom")).mockResolvedValue({ machine: true, readers });
    const toggle = show();
    await userEvent.click(await screen.findByRole("button", { name: "Try again" }));
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows the server's state after a save whose answer got lost: on is never shown as off", async () => {
    vi.spyOn(api.intelligence, "usageScope").mockResolvedValueOnce({ machine: false, readers }).mockResolvedValue({ machine: true, readers });
    vi.spyOn(api.intelligence, "setUsageScope").mockRejectedValue(new Error("network"));
    const toggle = show();
    await waitFor(() => expect(toggle).toBeEnabled());
    await userEvent.click(toggle);
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(screen.queryByRole("alert")).toBeNull(); // it was saved
  });

  it("locks the switch and offers to try again while nobody knows its state after a save", async () => {
    vi.spyOn(api.intelligence, "usageScope").mockResolvedValueOnce({ machine: false, readers }).mockRejectedValueOnce(new Error("network")).mockResolvedValue({ machine: true, readers });
    vi.spyOn(api.intelligence, "setUsageScope").mockRejectedValue(new Error("network"));
    const toggle = show();
    await waitFor(() => expect(toggle).toBeEnabled());
    await userEvent.click(toggle);
    const again = await screen.findByRole("button", { name: "Try again" });
    expect(toggle).toBeDisabled();
    await userEvent.click(again);
    await waitFor(() => expect(toggle).toHaveAttribute("aria-checked", "true"));
  });
});
