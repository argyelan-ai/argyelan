import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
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
const view = (all: typeof ALL, path = "b.md", truncated = false, locale: "en" | "de" = "de") =>
  render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <ChatResultsContext.Provider value={{ perTurn: new Map(), all, truncated, names: new Map(), listed: true, gone: new Set() }}>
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
    expect(screen.queryByTestId("result-position")).toBeNull();
  });

  it("more than one: the name opens all of them, newest first with its time, and switches", async () => {
    const spy = vi.spyOn(win, "openResult");
    view(ALL);
    const name = await screen.findByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(name).toHaveAccessibleName("b.md. 3 Ergebnisse. Wechseln"); // lang-de-ok
    expect(within(name).getByTestId("result-position")).toHaveTextContent("1 von 3"); // lang-de-ok
    await act(async () => fireEvent.click(name));
    const list = await screen.findByRole("dialog", { name: "3 Ergebnisse in diesem Chat" }); // lang-de-ok
    const rows = within(list).getAllByRole("button");
    expect(rows.map((r) => r.textContent)).toEqual(["b.md20:18", "kopie.png20:03", "a.md19:28"]);
    expect(rows[0]).toHaveAttribute("aria-current", "true");
    await act(async () => fireEvent.click(rows[1]));
    expect(spy).toHaveBeenCalledWith("c1", "kopie.png");
  });

  it("opened far down the list, the open one takes the focus and so is in sight", async () => {
    view(ALL, "a.md");
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    await act(async () => fireEvent.click(await screen.findByTestId("result-name")));
    const list = await screen.findByRole("dialog", { name: "3 Ergebnisse in diesem Chat" }); // lang-de-ok
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(document.activeElement).toBe(within(list).getAllByRole("button")[2]);
  });

  it("a clean list shows the position beside the name, in both languages", async () => {
    const deView = view(ALL, "b.md", false, "de");
    expect(await screen.findByTestId("result-position")).toHaveTextContent("1 von 3"); // lang-de-ok
    deView.unmount();
    view(ALL, "b.md", false, "en");
    expect(await screen.findByTestId("result-position")).toHaveTextContent("1 of 3");
  });

  it("a cut list does not claim completeness: no count in the heading, no position", async () => {
    const deView = view(ALL, "b.md", true, "de");
    const name = await screen.findByTestId("result-name");
    expect(name).toHaveAccessibleName("b.md. Ergebnis wechseln"); // lang-de-ok
    expect(screen.queryByTestId("result-position")).toBeNull();
    await act(async () => fireEvent.click(name));
    expect(await screen.findByRole("dialog", { name: "Neueste Ergebnisse" })).toBeInTheDocument(); // lang-de-ok
    deView.unmount();
    view(ALL, "b.md", true, "en");
    const enName = await screen.findByTestId("result-name");
    await act(async () => fireEvent.click(enName));
    expect(await screen.findByRole("dialog", { name: "Newest results" })).toBeInTheDocument();
  });

  it("when the open file is gone, the others stay reachable", async () => {
    const spy = vi.spyOn(win, "openResult");
    view(ALL, "other.md");
    const name = await screen.findByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(screen.queryByTestId("result-position")).toBeNull();
    await act(async () => fireEvent.click(name));
    const list = await screen.findByRole("dialog", { name: "3 Ergebnisse in diesem Chat" }); // lang-de-ok
    const rows = within(list).getAllByRole("button");
    expect(rows).toHaveLength(3);
    await act(async () => fireEvent.click(rows[1]));
    expect(spy).toHaveBeenCalledWith("c1", "kopie.png");
  });

  it("the open file is gone: the first row of the choice takes the focus", async () => {
    view(ALL, "deleted.png");
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    await act(async () => fireEvent.click(await screen.findByTestId("result-name")));
    const list = await screen.findByRole("dialog", { name: "3 Ergebnisse in diesem Chat" }); // lang-de-ok
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(document.activeElement).toBe(within(list).getAllByRole("button")[0]);
  });

  it("the server no longer has the open file: the sentence says so, the choice stays, nothing to save", async () => {
    const spy = vi.spyOn(win, "openResult");
    view(ALL, "deleted.png", false, "en");
    expect(await screen.findByText(en.conversation.result.trouble.gone)).toBeInTheDocument();
    const name = screen.getByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(screen.queryByTestId("result-trouble-name")).toBeNull();
    expect(screen.queryByRole("button", { name: "Download deleted.png" })).toBeNull();
    await act(async () => fireEvent.click(name));
    await act(async () => fireEvent.click(within(screen.getByRole("dialog")).getAllByRole("button")[0]));
    expect(spy).toHaveBeenCalledWith("c1", "b.md");
  });

  it("the only result is gone: no bar, as before", async () => {
    view([], "deleted.png", false, "en");
    expect(await screen.findByText(en.conversation.result.trouble.gone)).toBeInTheDocument();
    expect(screen.queryByTestId("result-bar")).toBeNull();
  });

  it("one other result left when the open file is gone: still a way to it", async () => {
    const spy = vi.spyOn(win, "openResult");
    view(ALL.slice(2), "other.md");
    const name = await screen.findByTestId("result-name");
    expect(name.tagName).toBe("BUTTON");
    expect(name).toHaveAccessibleName("other.md. 1 Ergebnis. Wechseln"); // lang-de-ok
    await act(async () => fireEvent.click(name));
    const list = await screen.findByRole("dialog", { name: "1 Ergebnis in diesem Chat" }); // lang-de-ok
    await act(async () => fireEvent.click(within(list).getByRole("button")));
    expect(spy).toHaveBeenCalledWith("c1", "a.md");
  });
});
