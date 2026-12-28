import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");
const seen = vi.hoisted(() => [] as { path: string; text: string }[]);
vi.mock("@/lib/chatCore/computer", async (real) => ({
  ...(await real<object>()),
  readPlaceFile: async (_chat: string, path: string) => new Blob([`words of ${path}`]),
}));
vi.mock("@/components/task/FilePreview", async (real) => ({
  ...(await real<object>()),
  CodeView: ({ path, text }: { path: string; text: string }) => {
    seen.push({ path, text });
    return <pre>{text}</pre>;
  },
}));

const { NextIntlClientProvider } = await import("next-intl");
const { ResultView } = await import("../ResultView");

afterEach(cleanup);

const at = (path: string) => (
  <NextIntlClientProvider locale="en" messages={en}>
    <ResultView chatId="c1" path={path} />
  </NextIntlClientProvider>
);

describe("switching the open result", () => {
  it("the new file's name never stands over the old file's words, not even for one drawing", async () => {
    const shown = render(at("a.txt"));
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(seen.at(-1)).toEqual({ path: "a.txt", text: "words of a.txt" });
    shown.rerender(at("b.txt"));
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(seen.filter((s) => s.text !== `words of ${s.path}`)).toEqual([]);
    expect(seen.at(-1)).toEqual({ path: "b.txt", text: "words of b.txt" });
  });
});
