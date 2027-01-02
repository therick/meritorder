import { expect, test as base, type Page } from "@playwright/test";

// The static demo (playwright.demo.config.ts): every page and tab loads its sample data with no console error and no
// failed request, signed in as the demo's admin with no gateway anywhere.
const test = base.extend<{ problems: string[] }>({
  problems: [async ({ page }, use) => {
    const problems: string[] = [];
    page.on("pageerror", (e) => problems.push(`uncaught: ${e.message}`));
    page.on("console", (msg) => { if (msg.type() === "error") problems.push(`console: ${msg.text()}`); });
    page.on("requestfailed", (r) => problems.push(`failed: ${r.url()} (${r.failure()?.errorText})`));
    page.on("response", (r) => { if (r.status() >= 400) problems.push(`${r.status()}: ${r.url()}`); });
    await use(problems);
    expect(problems, "console errors, uncaught exceptions or failed requests").toEqual([]);
  }, { auto: true }],
});

const PAGES: [string, string][] = [
  ["dispatch", "Live dispatch"], ["reports", "Reports"], ["gpus", "GPUs"], ["controls", "Controls"], ["backends", "Backends"],
  ["models", "Models"], ["teams", "Teams & budgets"], ["people", "People"], ["keys", "API keys"], ["tools", "Tools"], ["config", "Configuration"],
  ["load-test", "Load test"], ["me", "My usage"],
];

async function loaded(page: Page) {
  await expect(page.getByText("Couldn't load this")).toHaveCount(0);
  await expect(page.getByText(/The demo has no sample answer/)).toHaveCount(0);
}

for (const [hash, heading] of PAGES) {
  test(`${hash}: the page and each of its tabs load`, async ({ page }) => {
    await page.goto(`./#${hash}`);
    await expect(page.getByRole("note", { name: "Demo" })).toBeVisible();
    await expect(page.getByText(heading, { exact: true }).first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    await loaded(page);
    const tabs = page.getByRole("tab");
    for (let i = 0; i < (await tabs.count()); i++) {
      await tabs.nth(i).click();
      await page.waitForTimeout(400);  // the demo answers in a fraction of a second, as a gateway would
      await loaded(page);
    }
  });
}

test("signed in as the demo's admin, with the banner's links", async ({ page }) => {
  await page.goto("./");
  await expect(page.getByRole("button", { name: "Alex Morgan" })).toBeVisible();
  const banner = page.getByRole("note", { name: "Demo" });
  await expect(banner.getByRole("link", { name: "meritorder.dev" })).toHaveAttribute("href", "https://meritorder.dev");
  await expect(banner.getByRole("link", { name: "GitHub" })).toHaveAttribute("href", "https://github.com/therick/meritorder");
  await expect(page.getByText(/Merit Order .*\(demo\) · AGPL-3\.0-only/)).toBeVisible();
  const notices = await page.request.get(await page.getByRole("link", { name: "Third-party notices" }).getAttribute("href") ?? "");
  expect(await notices.text()).toContain("Name: react");
});

test("spend says what was APIs and what GPUs, and the GPUs' idle time is the organization's", async ({ page }) => {
  await page.goto("./#dispatch");
  await expect(page.locator(".kpi").filter({ hasText: "Spend this month" }).getByText(/^APIs \$[\d.,]+ · GPUs \$[\d.,]+$/)).toBeVisible();
  await page.goto("./#reports/breakdown");
  await expect(page.getByRole("columnheader", { name: "GPUs" })).toBeVisible();
  await expect(page.getByRole("row", { name: /GPU idle, unallocated/ })).toBeVisible();
});

test("the live feed moves", async ({ page }) => {
  await page.goto("./#dispatch");
  await expect(page.getByText("Live dispatch").first()).toBeVisible();  // the demo answers the console's calls from here on
  const feed = async () => page.evaluate(async () => (await (await fetch("/v1/console/feed?limit=5")).json()).events[0].ts as string);
  const first = await feed();
  await expect.poll(feed, { timeout: 15_000 }).not.toBe(first);
});

test("Requests pages, filters, keeps both in the URL, and opens a request's details", async ({ page }) => {
  await page.goto("./#reports/requests?limit=25");
  const panel = page.locator(".panel").filter({ has: page.getByRole("button", { name: "Next" }) });
  await expect(panel.getByText(/^1–25 of \d+$/)).toBeVisible();
  const firstPage = await panel.locator("tbody tr").first().textContent();
  await panel.getByRole("button", { name: "Next" }).click();
  await expect(panel.getByText(/^26–50 of \d+$/)).toBeVisible();
  await expect(page).toHaveURL(/cursor=/);
  await expect(panel.locator("tbody tr").first()).not.toHaveText(firstPage ?? "");
  await panel.getByRole("button", { name: "Previous" }).click();
  await expect(panel.getByText(/^1–25 of \d+$/)).toBeVisible();

  await page.getByRole("combobox", { name: "Status" }).fill("success");
  await expect(page).toHaveURL(/status=success/);
  await expect(page).not.toHaveURL(/cursor=/);
  await expect(panel.locator("tbody tr").first()).toBeVisible();
  await page.reload();  // the filters survive a refresh
  await expect(page.getByRole("combobox", { name: "Status" })).toHaveValue("success");

  await panel.locator("tbody tr").first().click();
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText("Why it went there")).toBeVisible();
  await expect(drawer.getByText("Savings by cause")).toBeVisible();
  const session = drawer.getByRole("row", { name: /^Session/ }).getByRole("button");
  if (await session.count()) {
    await session.click();
    await expect(page).toHaveURL(/session=/);
  }
});

test("a change works for the session and says it isn't saved", async ({ page }) => {
  await page.goto("./#keys");
  await page.getByLabel("User").fill("new.person@example.com");
  await page.getByRole("button", { name: "Issue key" }).click();
  await expect(page.getByText("Demo: not saved")).toBeVisible();
  await expect(page.getByText(/mo-demo-/).first()).toBeVisible();
  await expect(page.getByRole("cell", { name: "new.person@example.com" }).first()).toBeVisible();
});

test("a refresh stays on the page, and the host's 404 page sends a path to it", async ({ page, problems }) => {
  await page.goto("./#gpus");
  await page.reload();
  await expect(page.getByText("GPUs", { exact: true }).first()).toBeVisible();
  await expect(page).toHaveURL(/#gpus$/);
  // The host (CloudFront, GitHub Pages) answers /gpus with 404.html; opened there, it goes on to #gpus. vite preview
  // doesn't, so here it is played by hand; against a deployed copy (DEMO_URL) the host does it.
  if (!process.env.DEMO_URL) {
    await page.route("**/gpus", async (route) => route.fulfill({ status: 200, contentType: "text/html",
      body: await (await page.request.get("./404.html")).text() }));
  }
  await page.goto("./gpus");
  await expect(page).toHaveURL(/\/#gpus$/);
  await expect(page.getByText("GPUs", { exact: true }).first()).toBeVisible();
  // The host's answer for /gpus is a 404, as it should be, and Chrome logs it as an error: both are expected.
  for (const expected of [/^404: .*\/gpus$/, /^console: Failed to load resource: .* status of 404/]) {
    const i = problems.findIndex((p) => expected.test(p));
    if (i >= 0) problems.splice(i, 1);
  }
});

test("MCP servers and a team's agent tools are set on the Configuration page, and the Tools page lists what agents bring", async ({ page }) => {
  await page.goto("./#config");
  await page.getByRole("tab", { name: "MCP" }).click();
  await expect(page.getByRole("cell", { name: /^github/ })).toBeVisible();
  await page.getByRole("cell", { name: /^linear/ }).click();
  await expect(page.getByRole("combobox", { name: "Credential", exact: true })).toHaveValue("Each person's own token");
  await page.getByRole("button", { name: "Done" }).click();
  await page.getByRole("tab", { name: "Teams" }).click();
  await page.getByRole("cell", { name: /tools: shadow/ }).click();
  await expect(page.getByText("What agents bring (Claude Code, Codex, pi)")).toBeVisible();
  await page.getByRole("combobox", { name: "Agent tools policy" }).click();
  await page.getByRole("option", { name: /Enforce/ }).click();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(page.getByText(/Unsaved: Teams/)).toBeVisible();
  await page.goto("./#tools");
  await expect(page.getByText("What agents bring")).toBeVisible();
  await expect(page.getByRole("cell", { name: "personal-notion" })).toBeVisible();
  await expect(page.getByText("would be left out").first()).toBeVisible();
});

test("OCR models are priced per page, and their pages show in Reports", async ({ page }) => {
  await page.goto("./#models");
  await expect(page.getByRole("row", { name: /mistral-ocr-4-0\s*OCR.*0\.0040\/page.*0\.0050 annotated/ })).toBeVisible();
  await page.goto("./#reports/breakdown");
  await page.locator("label").filter({ hasText: /^Model$/ }).click();
  await expect(page.getByRole("columnheader", { name: "Pages" })).toBeVisible();
  await expect(page.getByRole("row", { name: /^mistral-ocr-4-0\b/ })).toBeVisible();
});

test("Speech-to-text models are priced per second, and their audio shows in Reports and Requests", async ({ page }) => {
  await page.goto("./#models");
  await expect(page.getByRole("row", { name: /gpt-transcribe\s*speech to text.*\$0\.0045\/min/ })).toBeVisible();
  await page.goto("./#reports/breakdown");
  await page.locator("label").filter({ hasText: /^Model$/ }).click();
  await expect(page.getByRole("columnheader", { name: "Media" })).toBeVisible();
  await expect(page.getByRole("row", { name: /^gpt-4o-transcribe-diarize\b/ })).toBeVisible();
  for (const model of ["gpt-image-flare", "gemini-tts", "rerank-fast"]) {  // images, speech and rerank too
    await expect(page.getByRole("row", { name: new RegExp(`^${model}\\b`) })).toBeVisible();
  }
});

test("Reports → Work shows tasks by work type and how well they're classified", async ({ page }) => {
  await page.goto("./#reports/work");
  await expect(page.getByRole("columnheader", { name: "What the agents did" })).toBeVisible();
  await expect(page.getByRole("row", { name: /^tests\b.*edited tests/ })).toBeVisible();
  await expect(page.getByRole("row", { name: /^potion-base-32m\s+[\d,]+\s+\d+%/ })).toBeVisible();
  await page.getByRole("tab", { name: "Breakdown" }).click();  // the same page: a new hash alone doesn't switch tabs
  await page.locator("label").filter({ hasText: /^Work$/ }).click();
  await expect(page.getByRole("row", { name: /^review\b/ })).toBeVisible();
});

test("Work types are set per team and for the organization", async ({ page }) => {
  await page.goto("./#config");
  await page.getByRole("tab", { name: "Reporting" }).click();
  await expect(page.getByText("Types (the shipped ones)")).toBeVisible();
  await page.getByRole("button", { name: "Customize" }).click();
  await expect(page.getByText(/Types \(12, in order/)).toBeVisible();
});

test("Reports → Security shows findings, redactions and the audit", async ({ page }) => {
  await page.goto("./#reports/security");
  await expect(page.getByText("What screening found")).toBeVisible();
  await expect(page.getByRole("row", { name: /^platform\s+[\d,]+\s+\d+ \(/ })).toBeVisible();
  await expect(page.getByRole("row", { name: /^support-bots\s+off\s+off\s+off\s+any model\s+route\s+off$/ })).toBeVisible();
  await expect(page.getByText(/after untrusted content: sent to the safer models/)).toBeVisible();
});

test("a kill switch stops a team with a reason, and is lifted", async ({ page }) => {
  await page.goto("./#controls");
  await page.getByRole("button", { name: "Stop something" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("combobox", { name: "What to stop" }).click();
  await page.getByRole("option", { name: "A team" }).click();
  await dialog.getByLabel("Team", { exact: true }).fill("platform");
  await dialog.getByLabel("Reason (optional)").fill("Leaked key");
  await dialog.getByRole("button", { name: "Stop", exact: true }).click();
  const row = page.getByRole("row", { name: /platform.*Leaked key/ });
  await expect(row).toBeVisible();
  await row.getByRole("button", { name: "Let it run again" }).click();
  await expect(page.getByText(/Nothing is stopped/)).toBeVisible();
});

test("the audit trail filters by kind, and a refused request is found by its id", async ({ page }) => {
  await page.goto("./#reports/audit");
  await expect(page.getByText("teams.platform.budget_usd_month: 4000 → 5000")).toBeVisible();
  await page.getByRole("combobox", { name: "Kind of event" }).click();
  await page.getByRole("option", { name: "Keys", exact: true }).click();
  await expect(page.getByText("key.create")).toBeVisible();
  await expect(page.getByText("config.save")).toHaveCount(0);
  await page.goto("./#reports/refused");
  await page.reload();
  await page.getByLabel("Find a refused request").fill("000000000003");
  await expect(page.getByText(/monthly budget of \$200\.00 reached/)).toBeVisible();
  await expect(page.getByText("invalid API key")).toHaveCount(0);
});

test("My usage lists the tools signed in as you, and signs one out", async ({ page }) => {
  await page.goto("./#me");
  const panel = page.locator(".panel").filter({ hasText: "Tools signed in as you" });
  await expect(page.getByRole("row", { name: /Claude Code \(github\)/ })).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("row", { name: /Claude Code \(github\)/ })).toHaveCount(0);
  await expect(panel.getByText(/A sign-in lasts 30 days/)).toBeVisible();
});

test("Load test shows a ramp's capacity and what it recommends, opens an older run, and won't start one in the demo", async ({ page }) => {
  await page.goto("./#load-test");
  await expect(page.getByText("No provider is called and nothing is charged.", { exact: false }).first()).toBeVisible();
  await expect(page.locator(".kpi").filter({ hasText: "Capacity" }).getByText(/^[\d.]+ req\/s$/)).toBeVisible();
  await expect(page.locator(".kpi").filter({ hasText: "What limited it" }).getByText("Time added")).toBeVisible();
  await expect(page.getByText("Enough gateway replicas for your peak")).toBeVisible();
  await expect(page.getByText(/Your busiest minute in the last 7 days/)).toBeVisible();
  await expect(page.getByRole("img", { name: /Time the gateway added at each step/ })).toBeVisible();
  await expect(page.getByText("…x2kqp")).toBeVisible();  // requests per replica, from the run's own detail
  await expect(page.getByText(/spread requests evenly across 2 replicas/)).toBeVisible();

  await page.getByRole("row", { name: /Hold 32 at once/ }).click();
  await expect(page.locator(".kpi").filter({ hasText: "Held" }).first()).toBeVisible();
  await expect(page.getByText("Add 1 gateway replica for your peak")).toBeVisible();

  await page.getByRole("button", { name: "Start a load test…" }).click();
  const dialog = page.getByRole("dialog", { name: "Start a load test" });
  await expect(dialog.getByRole("combobox", { name: "Team" })).toHaveValue("platform");
  await dialog.getByText("Hold a load").click();
  await expect(dialog.getByLabel("Requests at once")).toHaveValue("32");
  await dialog.getByRole("button", { name: "Start the test" }).click();
  await expect(dialog.getByText("Not started")).toBeVisible();
  await expect(dialog.getByText(/The demo can't run a load test/)).toBeVisible();
  await expect(page.getByText("Demo: not saved")).toHaveCount(0);
});
