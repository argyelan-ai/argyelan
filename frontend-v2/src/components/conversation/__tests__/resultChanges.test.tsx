import { act, cleanup, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { ResultCard } from "../ResultCard";
import { ResultView } from "../ResultView";

vi.unmock("next-intl");
const files = vi.hoisted(() => new Map<string, unknown>());
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  readPlaceFile: async (_chat: string, path: string) => files.get(path),
  resultViewUrl: async () => "/api/v1/chat-view/cv1.a.b/x",
}));

const wrap = (node: ReactNode) => (
  <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">{node}</NextIntlClientProvider>
);
const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 20)); });

afterEach(() => {
  cleanup();
  files.clear();
});

it("two results with the same title: each card shows its file name", async () => {
  files.set("index.html", new Blob(["<title>Weather</title><h1>13° on Thursday</h1>"]));
  files.set("other.html", new Blob(["<title>Weather</title><h1>13° on Thursday</h1>"]));
  const card = (path: string) => wrap(<ResultCard chatId="c" paths={[path]} version="1" changes={null} />);
  render(<>{card("index.html")}{card("other.html")}</>);
  await settle();
  const cards = document.querySelectorAll('[data-region="result-card"]');
  expect(cards).toHaveLength(2);
  expect(cards[0]).toHaveTextContent("index.html");
  expect(cards[1]).toHaveTextContent("other.html");
});

it("the card shows nothing of its last main file once another one leads", async () => {
  files.set("index.html", new Blob(["<title>Weather</title><h1>Old heading</h1>"]));
  const card = (paths: string[]) => wrap(<ResultCard chatId="c" paths={paths} version="1" changes={null} />);
  const view = render(card(["index.html", "report.pdf"]));
  await settle();
  expect(screen.getAllByText("Old heading").length).toBeGreaterThan(0);
  view.rerender(card(["report.pdf"]));
  await settle();
  expect(screen.queryAllByText("Old heading")).toHaveLength(0);
});

it("a file whose text arrives late never replaces the one opened after it", async () => {
  let late: (text: string) => void = () => {};
  files.set("a.txt", { size: 5, text: () => new Promise<string>((done) => { late = done; }) });
  files.set("b.txt", new Blob(["the new file"]));
  const view = render(wrap(<ResultView chatId="c" path="a.txt" />));
  await settle();
  view.rerender(wrap(<ResultView chatId="c" path="b.txt" />));
  await settle();
  await act(async () => late("the old file"));
  await settle();
  expect(document.body.textContent).toContain("the new file");
  expect(document.body.textContent).not.toContain("the old file");
});
