/** Settings › Costs: the two newer model price fields. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type {
  ModelPrice,
  ModelPriceCreate,
  ModelPriceUpdate,
  UnmatchedModel,
} from "@/lib/types";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";

vi.unmock("next-intl");
vi.setConfig({ testTimeout: 15_000 });

const m = vi.hoisted(() => ({
  list: vi.fn<() => Promise<ModelPrice[]>>(),
  unmatched: vi.fn<() => Promise<UnmatchedModel[]>>(),
  create: vi.fn<(data: ModelPriceCreate) => Promise<ModelPrice>>(),
  update: vi.fn<(id: string, data: ModelPriceUpdate) => Promise<ModelPrice>>(),
  delete: vi.fn<(id: string) => Promise<void>>(),
  recompute: vi.fn<() => Promise<{ updated: number }>>(),
}));

vi.mock("@/lib/api", () => ({ api: { modelPrices: m } }));

const { NextIntlClientProvider } = await import("next-intl");
const { CostPricesTab } = await import("../CostPricesTab");

const PATTERN = "claude-sonnet-*";

function basePrice(over: Partial<ModelPrice> = {}): ModelPrice {
  return {
    id: "p1",
    model_pattern: PATTERN,
    input_per_mtok: 3,
    output_per_mtok: 15,
    cache_read_per_mtok: 0.3,
    cache_write_per_mtok: 3.75,
    cache_write_1h_per_mtok: 6,
    prompt_over_tokens: 100_000,
    currency: "USD",
    valid_from: "2026-01-01T00:00:00Z",
    priority: 50,
    note: null,
    ...over,
  };
}

function renderTab(locale: "en" | "de" = "en") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <NextIntlClientProvider
      locale={locale}
      messages={locale === "de" ? de : en}
      timeZone="Europe/Berlin"
    >
      <QueryClientProvider client={qc}>
        <CostPricesTab />
      </QueryClientProvider>
    </NextIntlClientProvider>,
  );
}

async function openEdit() {
  await screen.findByText(PATTERN);
  await userEvent.click(screen.getByRole("button", { name: `Edit price for ${PATTERN}` }));
}

beforeEach(() => {
  m.list.mockReset();
  m.unmatched.mockReset();
  m.create.mockReset();
  m.update.mockReset();
  m.delete.mockReset();
  m.recompute.mockReset();
  m.list.mockResolvedValue([basePrice()]);
  m.unmatched.mockResolvedValue([]);
  m.update.mockImplementation(async (_id, data) => ({ ...basePrice(), ...data }));
  m.create.mockImplementation(async (data) => ({ ...basePrice(), ...data }));
});

describe("CostPricesTab new price fields", () => {
  it("keeps both new values when editing and saving without touching them", async () => {
    m.list.mockResolvedValue([
      basePrice({ cache_write_1h_per_mtok: 6, prompt_over_tokens: 100_000 }),
    ]);
    renderTab();
    await openEdit();
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));

    expect(m.update).toHaveBeenCalledWith(
      "p1",
      expect.objectContaining({
        cache_write_1h_per_mtok: 6,
        prompt_over_tokens: 100_000,
      }),
    );
  });

  it("sends null when the 1 hour price field is empty", async () => {
    m.list.mockResolvedValue([basePrice({ cache_write_1h_per_mtok: 6 })]);
    renderTab();
    await openEdit();
    const input = screen.getByRole("textbox", { name: "Cache-W 1h $/Mtok" });
    await userEvent.clear(input);
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));

    expect(m.update).toHaveBeenCalledWith(
      "p1",
      expect.objectContaining({ cache_write_1h_per_mtok: null }),
    );
  });

  it("sends 0 when the 1 hour price field is 0", async () => {
    m.list.mockResolvedValue([basePrice({ cache_write_1h_per_mtok: null })]);
    renderTab();
    await openEdit();
    const input = screen.getByRole("textbox", { name: "Cache-W 1h $/Mtok" });
    expect(input).toHaveValue("");
    await userEvent.type(input, "0");
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));

    expect(m.update).toHaveBeenCalledWith(
      "p1",
      expect.objectContaining({ cache_write_1h_per_mtok: 0 }),
    );
  });

  it("renders and saves an older server response without the new fields", async () => {
    const { cache_write_1h_per_mtok: _a, prompt_over_tokens: _b, ...old } = basePrice();
    m.list.mockResolvedValue([old]);
    const { container } = renderTab();
    await screen.findByText(PATTERN);

    expect(container).not.toHaveTextContent(/undefined|NaN/);
    expect(screen.getByText(PATTERN).closest("tr")).toHaveTextContent("—");

    await openEdit();
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));
    expect(m.update).toHaveBeenCalledTimes(1);
    const data = m.update.mock.calls[0][1];
    expect(data.cache_write_1h_per_mtok).toBeNull();
    expect(data.prompt_over_tokens).toBe(0);
  });

  it("opens the form outside the table, which scrolls sideways and would cut it off", async () => {
    renderTab();
    await openEdit();
    expect(screen.getByRole("button", { name: "Save price" }).closest("table")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Cache-W 1h $/Mtok" })).toHaveValue("6");
  });

  it("shows the 1 hour price beside the existing cache write price", async () => {
    renderTab();
    await screen.findByText(PATTERN);
    const header = screen.getByRole("columnheader", { name: "Cache-W 1h $/M" });
    const cacheW = screen.getByRole("columnheader", { name: "Cache-W $/M" });
    expect(header.compareDocumentPosition(cacheW) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
    expect(screen.getByText(PATTERN).closest("tr")).toHaveTextContent("$6");
  });

  it("shows null as the note column's dash", async () => {
    m.list.mockResolvedValue([basePrice({ cache_write_1h_per_mtok: null, note: "has a note" })]);
    renderTab();
    await screen.findByText(PATTERN);
    const row = screen.getByText(PATTERN).closest("tr");
    expect(row).toHaveTextContent("—");
  });

  it.each([
    ["en", "over 100,000 tokens"],
    ["de", /^über 100['’]000 Tokens$/], // lang-de-ok
  ])("shows the threshold beside the pattern in %s", async (locale, expected) => {
    renderTab(locale as "en" | "de");
    await screen.findByText(PATTERN);
    expect(screen.getByText(expected)).toBeInTheDocument();
  });

  it.each([
    ["en", "Only above … tokens", "Cache-W 1h $/Mtok", "Add new price"],
    ["de", "Nur über … Tokens", "Cache-W 1h $/Mtok", "Neuen Preis hinzufügen"], // lang-de-ok
  ])("labels the new fields in %s", async (locale, thresholdLabel, oneHourLabel, addLabel) => {
    m.list.mockResolvedValue([]);
    renderTab(locale as "en" | "de");
    await userEvent.click(screen.getByRole("button", { name: addLabel }));

    expect(screen.getByText(thresholdLabel)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: thresholdLabel })).toBeInTheDocument();
    expect(screen.getByText(oneHourLabel)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: oneHourLabel })).toBeInTheDocument();
  });

  it.each([
    ["200,000", 200_000], ["200.000", 200_000], ["200’000", 200_000], ["200 000", 200_000], ["250000", 250_000], ["", 0],
  ])("reads the size limit %j the way the table writes it", async (typed, sent) => {
    renderTab();
    await openEdit();
    fireEvent.change(screen.getByRole("textbox", { name: "Only above … tokens" }), { target: { value: typed } });
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));
    expect(m.update.mock.calls[0][1].prompt_over_tokens).toBe(sent);
  });

  it.each([
    ["Only above … tokens", "1.5"], ["Only above … tokens", "-5"], ["Only above … tokens", "20,0000"],
    ["Cache-W 1h $/Mtok", "6e"], ["Cache-W 1h $/Mtok", "-1"], ["Input $/Mtok", "x"],
  ])("does not save %s = %j and says why", async (name, typed) => {
    renderTab();
    await openEdit();
    fireEvent.change(screen.getByRole("textbox", { name }), { target: { value: typed } });
    expect(screen.getByRole("alert")).toHaveTextContent("Enter numbers only.");
    expect(screen.getByRole("button", { name: "Save price" })).toBeDisabled();
  });

  it("takes a price with a comma", async () => {
    renderTab();
    await openEdit();
    fireEvent.change(screen.getByRole("textbox", { name: "Cache-W 1h $/Mtok" }), { target: { value: "0,2" } });
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));
    expect(m.update.mock.calls[0][1].cache_write_1h_per_mtok).toBe(0.2);
  });

  it("keeps what is typed while a second form opens, and says when the server refuses", async () => {
    m.unmatched.mockResolvedValue([{ model: "new-model", event_count: 1, total_input_tokens: 1, total_output_tokens: 1 }]);
    m.update.mockRejectedValue(new Error("422"));
    renderTab();
    await openEdit();
    fireEvent.change(screen.getByRole("textbox", { name: "Input $/Mtok" }), { target: { value: "9" } });
    await userEvent.click(await screen.findByRole("button", { name: /new-model/ }));
    const [, edit] = screen.getAllByRole("textbox", { name: "Input $/Mtok" });
    expect(edit).toHaveValue("9");
    await userEvent.click(screen.getAllByRole("button", { name: "Save price" })[1]);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved.");
    expect(edit).toHaveValue("9");
  });

  it("opens a new form without the message of the one before", async () => {
    m.unmatched.mockResolvedValue([{ model: "new-model", event_count: 1, total_input_tokens: 1, total_output_tokens: 1 }]);
    m.create.mockRejectedValue(new Error("422"));
    renderTab();
    const open = await screen.findByRole("button", { name: /new-model/ });
    await userEvent.click(open);
    fireEvent.change(screen.getByRole("textbox", { name: "Model Pattern" }), { target: { value: "x*" } });
    await userEvent.click(screen.getByRole("button", { name: "Save price" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved.");
    await userEvent.click(screen.getAllByRole("button", { name: "Cancel" }).at(-1)!);
    await userEvent.click(open);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
