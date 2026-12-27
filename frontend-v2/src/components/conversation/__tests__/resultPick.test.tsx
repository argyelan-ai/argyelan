import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import { Refused } from "@/lib/chatCore/transport";

vi.unmock("next-intl");
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  readPlaceFile: async (_chat: string, path: string) => {
    if (path.endsWith(".md")) return new Blob(["# Notes"]);
    throw new Refused(404, "file_unknown");
  },
}));

const { NextIntlClientProvider } = await import("next-intl");
const { ResultView } = await import("../ResultView");
const { ChatResultsContext } = await import("../chatResults");
const { forgetComputerViews, closeComputer } = await import("@/lib/chatCore/computerWindow");
const win = await import("@/lib/chatCore/computerWindow");

const today = (h: number, m: number) => { const d = new Date(); d.setHours(h, m, 0, 0); return d.toISOString(); };
const ALL = [
  { path: "b.md", at: today(20, 18) },
  { path: "kopie.png", at: today(20, 3) },
  { path: "a.md", at: today(19, 28) },
];
const view = (all: typeof ALL, path = "b.md") =>
  render(
    <NextIntlClientProvider locale="de" messages={de}>
      <ChatResultsContext.Provider value={{ perTurn: new Map(), all }}>
        <ResultView chatId="c1" path={path} />
      </ChatResultsContext.Provider>
    </NextIntlClientProvider>,
  );

beforeEach(() => {
  closeComputer();
  forgetComputerViews();
  window.history.replaceState(null, "", "/chat");
});
afterEach(cleanup);

describe("the choice between a chat's results", () => {
  it("one result: the name stays plain words, as before", async () => {
    view(ALL.slice(0, 1));
    const name = await screen.findByTestId("result-name");
    expect(name.tagName).toBe("SPAN");
    expect(screen.queryByTestId("result-pick-row")).toBeNull();
  });

  it("more than one: the name opens all of them, newest first with its time, and switches", async () => {
    const spy = vi.spyOn(win, "openResult");
    view(ALL);
    const name = await screen.findByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(name).toHaveAccessibleName("b.md, eines von 3 Ergebnissen. Wechseln"); // lang-de-ok
    await act(async () => fireEvent.click(name));
    const list = await screen.findByRole("dialog", { name: "3 Ergebnisse in diesem Chat" }); // lang-de-ok
    const rows = within(list).getAllByRole("button");
    expect(rows.map((r) => r.textContent)).toEqual(["b.md20:18", "kopie.png20:03", "a.md19:28"]);
    expect(rows[0]).toHaveAttribute("aria-current", "true");
    await act(async () => fireEvent.click(rows[1]));
    expect(spy).toHaveBeenCalledWith("c1", "kopie.png");
  });

  it("the second draft: a slim row above, older and newer", async () => {
    window.history.replaceState(null, "", "/chat?resultPick=top");
    const spy = vi.spyOn(win, "openResult");
    view(ALL, "kopie.png");
    const row = await screen.findByTestId("result-pick-row");
    expect(row).toHaveTextContent("Ergebnis 2 von 3 · 20:03"); // lang-de-ok
    await act(async () => fireEvent.click(within(row).getByRole("button", { name: "Älteres Ergebnis" }))); // lang-de-ok
    expect(spy).toHaveBeenLastCalledWith("c1", "a.md");
    await act(async () => fireEvent.click(within(row).getByRole("button", { name: "Neueres Ergebnis" }))); // lang-de-ok
    expect(spy).toHaveBeenLastCalledWith("c1", "b.md");
  });

  it("a file that is not among the results gets no choice", async () => {
    view(ALL, "other.md");
    expect((await screen.findByTestId("result-name")).tagName).toBe("SPAN");
  });
});
