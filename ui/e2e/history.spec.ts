import { expect, test, type Page, type Route } from "@playwright/test";
import { mkdirSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

/** `count` ended sessions of a project, the lower numbered used later. */
function seed(s: Service, project: string, count: number) {
  const folder = join(s.root, ".claude/projects/-past");
  mkdirSync(folder, { recursive: true });
  const now = Date.now() / 1000;
  for (let n = 0; n < count; n++) {
    const thread = `${project}-thread-${n}`;
    const file = join(folder, `${thread}.jsonl`);
    writeFileSync(file, "{}\n");
    utimesSync(file, now - 3600 - n, now - 3600 - n);
    s.upsertRecord(`${project}-past-${n}`, {
      project, managed: true, tool: "claude", agent_session_id: thread, display_name: `${project}${n}`, work_dir: s.root,
      created_at: now - 7200 - n, ended_at: now - 3600 - n,
    });
  }
}

async function setUp(page: Page) {
  const s = await new Service("box").start();
  services.push(s);
  const auth = await fetch(`${s.url}/api/v3/auth`, {
    method: "POST", headers: { Authorization: `Bearer ${s.token}`, "Content-Type": "application/json" }, body: JSON.stringify({ name: "seed" }),
  }).then((r) => r.json());
  const api = async (path: string, body?: unknown) => {
    const response = await fetch(`${s.url}/api/v3${path}`, {
      method: "POST", headers: { Authorization: `Bearer ${auth.token}`, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined,
    });
    expect(response.ok, `${path}: ${response.status}`).toBe(true);
  };
  await api("/plugin/relay/enable");
  for (const name of ["red", "blue"]) await api("/plugin/relay/projects", { name, paxton: { tool: "claude" }, fox: { tool: "claude" } });
  for (const name of ["one", "two"]) {
    mkdirSync(join(s.root, name));
    await api("/core/projects/default/sessions", { tool: "claude", work_dir: join(s.root, name), name });
  }
  seed(s, "default", 23);
  seed(s, "red", 3);
  seed(s, "blue", 2);
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    localStorage.setItem("agentop.input.mode", "terminal");
  });
  const listings: string[] = [];
  page.on("request", (request) => {
    const url = request.url().replace(/^.*\/api\/v3/, "");
    if (url.includes("past_sessions?") || url.includes("past_sessions/page?") || url.endsWith("/past_sessions") || url === "/core/projects") listings.push(url);
  });
  return { s, listings };
}

const shown = (page: Page) => page.locator(".workbench:not([hidden]) .tab-group[data-area=left] .tab-pane:not([hidden])").getByTestId("terminal");
const history = (page: Page) => page.getByRole("region", { name: "Past sessions" });
const rows = (page: Page) => history(page).locator(".history-row .session-name");
const feature = (page: Page, name: string) => page.getByRole("navigation", { name: "Features" }).getByRole("button", { name, exact: true }).click();

let typed = 0;
/** Type into the terminal shown, and wait for the agent's answer. */
async function echo(page: Page) {
  const word = `ping${++typed}`;
  // A project's Paxton has its first prompt on screen by now, which may have pushed the greeting off.
  await expect(shown(page).locator(".xterm-rows")).toContainText(/fake agent ready|got:/, { timeout: 15_000 });
  await expect(page.locator(".workbench:not([hidden]) .tab-group[data-area=left] .tab-pane:not([hidden]) .terminal[data-status=live]")).toBeVisible();
  await shown(page).locator(".xterm-screen").click();
  await page.keyboard.type(`${word}\n`);
  await expect(shown(page).locator(".xterm-rows")).toContainText(`got: ${word}`, { timeout: 3000 });
}

async function select(page: Page, name: string) {
  await page.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button", { name }).click();
  await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
  await echo(page);
}

/** Switch sessions and projects, work the panel toggles and type, expecting each to answer. */
async function useEverything(page: Page) {
  await select(page, "one");
  await select(page, "two");
  for (const name of ["Toggle right panel", "Toggle left panel"]) {
    const toggle = page.getByRole("button", { name, exact: true });
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-pressed", "false");
    await echo(page);
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-pressed", "true");
  }
  await feature(page, "Relay");
  for (const name of ["red", "blue", "red"]) {
    await page.locator(".project-pick", { hasText: name }).click();
    await expect(page.getByRole("tab", { name: `Paxton: ${name}` })).toBeVisible();
    await page.getByRole("tab", { name: `Paxton: ${name}` }).click();
    await echo(page);
  }
  const right = page.getByRole("button", { name: "Toggle right area" });
  await right.click();
  await expect(right).toHaveAttribute("aria-pressed", "false");
  await echo(page);
  await right.click();
  await expect(right).toHaveAttribute("aria-pressed", "true");
  await feature(page, "Sessions");
  await select(page, "one");
}

test("while past sessions don't answer, everything else does, and only the shown project is asked for", async ({ page }) => {
  test.setTimeout(120_000);
  const { s, listings } = await setUp(page);
  const held: Route[] = [];
  let hold = true;
  await page.route("**/past_sessions/page?*", (route) => (hold ? void held.push(route) : route.continue()));
  await page.goto(s.signedInUrl);
  await expect(history(page)).toContainText("Loading…");
  await expect.poll(() => held.length).toBe(1);

  await useEverything(page);
  await expect(history(page)).toContainText("Loading…");
  await expect(page.getByRole("alert")).toHaveCount(0);
  for (const url of listings) expect(url).toMatch(/^\/core\/projects\/(default|red|blue)\/past_sessions\/page\?limit=20$/);
  // Once for each project whose list came into view and stayed, never again while it waited.
  expect(listings.filter((url) => url.includes("/default/")).length).toBeLessThanOrEqual(2);

  hold = false;
  // The requests left behind are gone; this answers the one still waited for.
  for (const route of held) await route.continue().catch(() => undefined);
  await expect(rows(page)).toHaveCount(20);
  await expect(rows(page).first()).toHaveText("default0");
  await expect(rows(page).last()).toHaveText("default19");
  await expect(history(page)).toContainText("latest 20");
  await expect(history(page).getByRole("button", { name: "Older sessions" })).toBeVisible();
});

test("when past sessions fail, the failure stays in their list, and a retry loads them", async ({ page }) => {
  test.setTimeout(120_000);
  const { s } = await setUp(page);
  let fail = true;
  await page.route("**/past_sessions/page?*", (route) =>
    fail ? route.fulfill({ status: 500, json: { detail: "history broke" } }) : route.continue());
  await page.goto(s.signedInUrl);
  await expect(history(page).getByRole("alert")).toContainText("history broke");

  await useEverything(page);
  await expect(history(page).getByRole("alert")).toContainText("history broke");
  await expect(page.locator(".toast")).toHaveCount(0);

  // Let the list's own reload, as it came back into view, fail before the service is mended.
  await page.waitForTimeout(1000);
  const retry = history(page).getByRole("button", { name: "Retry" });
  await expect(retry).toBeEnabled();
  fail = false;
  await retry.click();
  await expect(rows(page)).toHaveCount(20);
  await expect(history(page).getByRole("alert")).toHaveCount(0);
});

test("a tab of a session older than the latest 20 works after a reload, without reading every list", async ({ page }) => {
  const { s, listings } = await setUp(page);
  await page.goto(s.signedInUrl);
  await expect(rows(page)).toHaveCount(20);
  await history(page).getByRole("button", { name: /default19/ }).click();
  const view = page.getByRole("region", { name: "Past session default19" });
  await expect(view).toBeVisible();
  // Used since by newer ones, it falls out of the latest 20.
  seed(s, "default", 19);
  utimesSync(join(s.root, ".claude/projects/-past/default-thread-19.jsonl"), 1_700_000_000, 1_700_000_000);
  await page.reload();
  await expect(view).toBeVisible();
  await expect(rows(page)).toHaveCount(20);
  await expect(history(page).getByRole("button", { name: /default19\b/ })).toHaveCount(0);
  await expect(page.getByRole("complementary", { name: "Right panel" })).toContainText("default-thread-19");
  await expect(view.getByRole("button", { name: "Resume" })).toBeEnabled();
  expect(listings.every((url) => url === "/core/projects/default/past_sessions/page?limit=20")).toBe(true);
  await view.getByRole("button", { name: "Delete" }).click();
  await view.getByRole("button", { name: "Delete for good" }).click();
  await expect(page.getByRole("main").getByRole("tab")).toHaveCount(0);
});

test("past tabs read no transcript for their labels, and a held read leaves the terminal live", async ({ page }) => {
  test.setTimeout(120_000);
  const { s } = await setUp(page);
  await page.goto(s.signedInUrl);
  await select(page, "one");
  await expect(rows(page)).toHaveCount(20);
  for (let n = 0; n < 6; n++) await history(page).getByRole("button", { name: new RegExp(`default${n}\\b`) }).click({ modifiers: ["Control"] });
  const tab = (name: string) => page.getByRole("tab", { name, exact: true });
  await expect(tab("default5")).toHaveAttribute("aria-selected", "true");
  await tab("one").click();
  // The first six fall out of the latest 20.
  for (let n = 0; n < 6; n++) utimesSync(join(s.root, `.claude/projects/-past/default-thread-${n}.jsonl`), 1_700_000_000, 1_700_000_000);
  await page.waitForTimeout(1000);

  const reads: string[] = [];
  const held: Route[] = [];
  await page.route(/\/core\/past_sessions\//, (route) => {
    reads.push(route.request().url());
    held.push(route);
  });
  await page.reload();
  await echo(page);
  await expect(tab("default3")).toBeVisible();
  await page.waitForTimeout(2000);
  expect(reads).toEqual([]);

  await tab("default3").click();
  await expect.poll(() => reads.length).toBe(1);
  await page.waitForTimeout(1000);
  expect(reads).toHaveLength(1);
  await tab("one").click();
  await echo(page);
  await page.reload();
  await echo(page);

  // A past tab shown in the other area, its reads held, beside a live terminal.
  await tab("default4").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  await expect.poll(() => reads.length).toBeGreaterThan(1);
  await page.reload();
  await echo(page);
  await select(page, "two");
});

test("hidden areas stay hidden through reload and project switching while history is unanswered, and a past tab in one is not read", async ({ page }) => {
  test.setTimeout(120_000);
  const { s } = await setUp(page);
  await page.goto(s.signedInUrl);
  await select(page, "one");
  await expect(rows(page)).toHaveCount(20);
  await history(page).getByRole("button", { name: /default2\b/ }).click({ modifiers: ["Control"] });
  await page.getByRole("tab", { name: "default2" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  const toggle = (side: "left" | "right") => page.getByRole("button", { name: `Toggle ${side} area`, exact: true });
  const bench = page.locator(".workbench:not([hidden])");
  await expect(bench.locator('.tab-group[data-area="right"]')).toBeVisible();

  const asked: string[] = [];
  await page.route(/\/past_(sessions|names)/, (route) => void asked.push(route.request().url()));
  await toggle("right").click();
  await toggle("left").click();
  const hidden = page.getByRole("heading", { name: "Both areas are hidden" });
  await expect(hidden).toBeVisible();
  asked.length = 0;
  await page.reload();
  await expect(hidden).toBeVisible();
  await expect(history(page)).toContainText("Loading…");
  await page.waitForTimeout(1500);
  expect(asked.filter((url) => !url.includes("past_sessions/page?"))).toEqual([]);

  await feature(page, "Relay");
  for (const name of ["red", "blue", "red"]) {
    await page.locator(".project-pick", { hasText: name }).click();
    await expect(page.getByRole("tab", { name: `Paxton: ${name}` })).toBeVisible();
  }
  await toggle("left").click();
  await expect(toggle("left")).toHaveAttribute("aria-pressed", "false");
  await feature(page, "Sessions");
  await expect(hidden).toBeVisible();
  expect(asked.filter((url) => !url.includes("past_sessions/page?"))).toEqual([]);

  // The left area back: a live terminal, with the past session beside it still hidden and unread.
  await toggle("left").click();
  await echo(page);
  await expect(toggle("right")).toHaveAttribute("aria-pressed", "false");
  await page.waitForTimeout(1000);
  expect(asked.filter((url) => url.includes("/core/past_sessions/"))).toEqual([]);
  await toggle("right").click();
  await expect.poll(() => asked.filter((url) => url.includes("/core/past_sessions/default-past-2")).length).toBeGreaterThan(0);
  await echo(page);
});

test("older sessions and a search of everything are asked for, found past the latest 20, and resumed or deleted like the rest", async ({ page }) => {
  test.setTimeout(120_000);
  const { s, listings } = await setUp(page);
  await page.goto(s.signedInUrl);
  await expect(rows(page)).toHaveCount(20);
  await page.waitForTimeout(1500);
  expect(listings.filter((url) => url.includes("/default/"))).toEqual(["/core/projects/default/past_sessions/page?limit=20"]);
  await expect(history(page)).not.toContainText("agentop past-session list");

  await history(page).getByRole("button", { name: "Older sessions" }).click();
  await expect(rows(page)).toHaveCount(23);
  await expect(rows(page).last()).toHaveText("default22");
  await expect(history(page).getByRole("button", { name: "Older sessions" })).toHaveCount(0);

  await history(page).getByRole("searchbox", { name: "Search all past sessions" }).fill("default22");
  await history(page).getByRole("button", { name: "Search", exact: true }).click();
  await expect(history(page)).toContainText("Searching all past sessions for “default22”");
  await expect(rows(page)).toHaveText(["default22"]);
  await history(page).getByRole("searchbox", { name: "Search all past sessions" }).fill("%[(*");
  await history(page).getByRole("button", { name: "Search", exact: true }).click();
  await expect(history(page)).toContainText("No past session matches");
  await history(page).getByRole("button", { name: "Show the latest again" }).click();
  await expect(rows(page)).toHaveCount(23);

  await history(page).getByRole("button", { name: /default22\b/ }).click();
  const view = page.getByRole("region", { name: "Past session default22" });
  await view.getByRole("button", { name: "Delete" }).click();
  await view.getByRole("button", { name: "Delete for good" }).click();
  await expect(rows(page)).toHaveCount(22);
  await expect(history(page).getByRole("button", { name: /default22\b/ })).toHaveCount(0);
});

test("with older pages and a search unanswered, switching and typing stay quick, and leaving cancels them", async ({ page }) => {
  test.setTimeout(120_000);
  const { s, listings } = await setUp(page);
  await page.goto(s.signedInUrl);
  await expect(rows(page)).toHaveCount(20);
  const held: Route[] = [];
  await page.route(/past_sessions\/page\?.*(cursor|q)=/, (route) => void held.push(route));
  await history(page).getByRole("button", { name: "Older sessions" }).click();
  await history(page).getByRole("searchbox", { name: "Search all past sessions" }).fill("default");
  await history(page).getByRole("button", { name: "Search", exact: true }).click();
  await expect.poll(() => held.length).toBe(2);
  await expect(history(page)).toContainText("Searching…");

  listings.length = 0;
  await useEverything(page);
  await expect(history(page)).not.toContainText("Searching all past sessions for");
  // Only ever the visible project's latest 20; nothing else came of the switching.
  for (const url of listings) expect(url).toMatch(/^\/core\/projects\/(default|red|blue)\/past_sessions\/page\?limit=20$/);
  expect(listings.length).toBeLessThanOrEqual(6);
  await expect(rows(page)).toHaveCount(20);
  await expect(history(page).getByRole("button", { name: "Older sessions" })).toBeEnabled();
});

test("an older service without pages keeps today's list, and offers no older or search controls", async ({ page }) => {
  const { s, listings } = await setUp(page);
  await page.route("**/past_sessions/page?*", (route) => route.fulfill({ status: 404, json: { detail: "Not Found" } }));
  await page.goto(s.signedInUrl);
  await expect(rows(page)).toHaveCount(20);
  await expect(history(page)).toContainText("agentop past-session list --project default");
  await expect(history(page).getByRole("button", { name: "Older sessions" })).toHaveCount(0);
  await expect(history(page).getByRole("searchbox", { name: "Search all past sessions" })).toHaveCount(0);
  await useEverything(page);
  expect(listings.filter((url) => url.includes("/page?")).length).toBe(1);
});
