// J-usage (docs/produkt/landkarte.yaml): "When I want to know what the work
// cost and how much ran locally, I want tokens and list price per week, day,
// source and model." Step F-insights, at phone width.
//
// Usage rows normally come from the token harvester reading real transcripts,
// so there is no API to create them: the fixture writes known rows straight
// into the test database and the journey checks that Insights shows exactly
// those numbers. Heads rows carry their own locality, so the local share
// does not depend on the runtime catalogue.
import { expect, test } from "@playwright/test";
import { operatorToken, signIn, sql } from "./lib/mc";

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, timezoneId: "UTC" });

type Row = { harness: string; locality: "local" | "cloud"; input: number; output: number; cost: number; age: string };

const ROWS: Row[] = [
  // this week: 6M local (4M in + 2M out), 2M cloud (1.5M + 0.5M) for $4.75
  { harness: "head-omp", locality: "local", input: 4_000_000, output: 2_000_000, cost: 0, age: "1 minute" },
  { harness: "head-claude", locality: "cloud", input: 1_500_000, output: 500_000, cost: 4.75, age: "1 minute" },
  // same time last week: 1M local (0.5M out), 1M cloud (0.2M out) for $1.00
  { harness: "head-omp", locality: "local", input: 500_000, output: 500_000, cost: 0, age: "7 days 1 minute" },
  { harness: "head-claude", locality: "cloud", input: 800_000, output: 200_000, cost: 1.0, age: "7 days 1 minute" },
];

function isoWeek(d: Date): number {
  const t = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
  t.setUTCDate(t.getUTCDate() + 4 - (t.getUTCDay() || 7));
  const yearStart = new Date(Date.UTC(t.getUTCFullYear(), 0, 1));
  return Math.ceil(((t.getTime() - yearStart.getTime()) / 86_400_000 + 1) / 7);
}

test("list price and own share per week, day, source and model match the recorded usage", async ({ page }) => {
  const now = new Date();
  test.skip(now.getUTCHours() === 0 && now.getUTCMinutes() < 5, "rows 1 minute old would fall on yesterday");

  const token = await operatorToken();
  // Fresh stack per night; clear anyway so a re-run on the same stack is exact.
  sql("delete from model_usage_events");
  const values = ROWS.map(
    (r, i) =>
      `(gen_random_uuid(), '${r.harness}', 'journey-run-${i}', '${r.locality}', '${r.locality}-model', ` +
      `'journey-session', 'journey-usage-${i}', ${r.input}, ${r.output}, ${r.cost}, now() - interval '${r.age}')`,
  );
  sql(
    "insert into model_usage_events (id, harness, head_run_id, locality, model, session_id, message_uuid, " +
      `input_tokens, output_tokens, cost_usd, ts) values ${values.join(", ")}`,
  );

  await signIn(page, token);
  await page.goto("/insights");
  const main = page.getByRole("main");

  // The week at the top: list price, and the share of written tokens from
  // the own boxes (2M of 2.5M).
  await expect(main.getByTestId("hero-list")).toContainText(/\$4\.75\s*list price/);
  await expect(main.getByTestId("hero-share")).toContainText(/80%\s*on your own boxes/);

  // Today in the day grid: 2.5M written tokens and their price.
  await expect(main.getByTestId("heatmap-day")).toContainText(/2\.5M tokens · \$4\.75/);

  // Where it came from and which model: the same numbers again.
  await expect(main.getByTestId("source-chats")).toContainText(/2\.5M\s*\$4\.75/);
  await expect(main.getByTestId("model-cloud-model")).toContainText(/0\.5M\s*\$4\.75/);
  // A local run stored at 0 has no list price, it was not free.
  await expect(main.getByTestId("model-local-model")).toContainText(/2\.0M\s*no price/);

  // Share per week: last week (0.5M of 0.7M) and this week.
  const weeks = main.getByRole("list", { name: /Share of your own boxes/ });
  const lastWeek = new Date(now.getTime() - 7 * 86_400_000);
  await expect(weeks.getByRole("listitem", { name: `Week ${isoWeek(lastWeek)}: 71%` })).toBeVisible();
  await expect(weeks.getByRole("listitem", { name: `Week ${isoWeek(now)}: 80%` })).toBeVisible();

  // The switch in the app bar moves every number together.
  await page.getByRole("radio", { name: "Local" }).filter({ visible: true }).click();
  await expect(main.getByTestId("hero-local")).toContainText(/2\.0M\s*tokens/);
  await expect(main.getByTestId("source-chats")).toContainText(/2\.0M/);
  await expect(main.getByTestId("model-cloud-model")).toHaveCount(0);
});
