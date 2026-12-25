import { expect, test, type Page } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

test.use({ actionTimeout: 15_000 });

const services: Service[] = [];
// Text can only be read from the DOM renderer.
test.beforeEach(({ page }) => page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom")));
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });

async function serve(name: string) {
  const s = new Service(name);
  services.push(s);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true }, files: { enabled: true } }));
  return s.start();
}

const state = (s: Service, project: string) => JSON.parse(readFileSync(join(s.root, `state/projects/${project}/.project/relay.json`), "utf8"));

/** A running project with one Worker at work, and one action behind it. */
async function project(s: Service, name: string, title: string) {
  const made = JSON.parse(s.cli(["relay", "create", name, "--paxton-tool", "codex", "--fox-tool", "claude", "--json"]));
  const plan = join(s.root, `${name}.json`);
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: `${title} on ${s.name}`, milestones: [{ title: "One", actions: [
    { title, goal: "Do it", acceptance: ["Done"] }, { title: "Then this", goal: "Do it", acceptance: ["Done"], depends_on: ["M1A1"] },
  ] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Approved", "--json"], made.paxton_session);
  await expect.poll(() => state(s, name).roles.fox?.ready, { timeout: 40_000 }).toBe(true);
  const fox = state(s, name).roles.fox.session;
  const worker = JSON.parse(s.cli(["relay", "fox", "execute", "M1A1", "--brief", "Do it", "--tool", "claude", "--model", "haiku", "--json"], fox)).session as string;
  await expect.poll(() => state(s, name).workers.W1?.launch, { timeout: 40_000 }).toBe("started");
  return { paxton: made.paxton_session as string, fox, worker };
}

async function connect(page: Page, s: Service) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(s.connectInfo);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await expect(dialog.getByText("Found an agentop service")).toBeVisible();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(page.locator(".switcher-current")).toContainText(s.name);
}

const left = (page: Page) => page.getByRole("complementary", { name: "Left panel" });

async function openRelay(page: Page) {
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true }).click();
}

test("same-named projects of two services stay apart, through a service going away and coming back", async ({ page }, info) => {
  test.setTimeout(240_000);
  const [here, there] = await Promise.all([serve("here"), serve("there")]);
  const [mine, other] = await Promise.all([project(here, "site", "Paint it"), project(there, "site", "Weigh it")]);
  await page.goto(here.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await connect(page, there);
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /^here/ }).click();
  await openRelay(page);
  await left(page).getByRole("button", { name: "Overview", exact: true }).click();

  const on = (s: Service) => page.getByRole("region", { name: `Service ${s.name}` });
  await expect(on(here)).toContainText("Paint it on here");
  await expect(on(there)).toContainText("Weigh it on there");
  await expect(on(here)).toContainText("P1: 0 of 2 actions accepted");
  await expect(on(here)).toContainText("Usage not measured; measured in full for 0 of 1 Workers");

  // By the keyboard: project, action, Worker, and its terminal on the other service.
  const actions = on(there).getByRole("button", { name: "Actions (2)" });
  await actions.focus();
  await page.keyboard.press("Enter");
  await expect(on(there).getByRole("list", { name: "Actions of site" })).toContainText("Waits for M1A1");
  await expect(on(here).getByRole("list", { name: "Actions of site" })).toHaveCount(0);
  await page.keyboard.press("Tab");
  await expect(on(there).getByRole("list", { name: "Actions of site" }).getByRole("button", { name: "Open W1 of M1A1 in site" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator(".switcher-current")).toContainText("there");
  await expect(page.getByRole("tab", { name: "W1", exact: true })).toHaveAttribute("aria-selected", "true");
  // Both services run a W1 of "site": what only the other one's prints shows here.
  const tty = there.tmux("display-message", "-p", "-t", `=${other.worker}:`, "#{pane_tty}").trim();
  writeFileSync(tty, "printed there\r\n");
  await expect(page.locator(".xterm-rows").first()).toContainText("printed there", { timeout: 15_000 });
  expect(here.tmux("capture-pane", "-p", "-t", `=${mine.worker}:`)).not.toContain("printed there");

  await left(page).getByRole("button", { name: "← Back to overview" }).click();
  await expect(page.locator(".switcher-current")).toContainText("here");
  await expect(on(there).getByRole("list", { name: "Actions of site" }).getByRole("button", { name: "Open W1 of M1A1 in site" })).toBeFocused();

  // One goes away: its last answer stays, dated, and the other one goes on.
  await there.stop();
  await expect(on(there)).toContainText("Cannot be reached", { timeout: 20_000 });
  await expect(on(there)).toContainText("What follows is from its last answer");
  await expect(on(there)).toContainText("Weigh it on there");
  await expect(on(there).getByRole("button", { name: "Open project site" })).toHaveAttribute("aria-disabled", "true");
  here.cli(["relay", "paxton", "pause", "--json"], mine.paxton);
  await expect(page.getByRole("region", { name: "Needs you" })).toContainText("here › site", { timeout: 20_000 });
  await expect(page.getByRole("region", { name: "Needs you" })).toContainText("there has not given a full, current answer");
  await page.screenshot({ path: info.outputPath("one-away.png"), fullPage: true });

  await there.start();
  await expect(on(there)).toContainText("Up to date", { timeout: 45_000 });
  await expect(on(there).getByRole("button", { name: "Open project site" })).not.toHaveAttribute("aria-disabled", "true");
});

test("a gone session says so or gives its report, on a phone, in light and dark, and hidden it asks nothing", async ({ page }, info) => {
  test.setTimeout(240_000);
  const s = await serve("phone");
  const { worker } = await project(s, "pocket", "Fold it");
  await page.setViewportSize({ width: 360, height: 740 });
  let asked = 0;
  page.on("request", (r) => { if (r.url().includes("/plugin/relay/overview")) asked += 1; });
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  const panel = page.getByRole("button", { name: /left panel/i }).first();
  const features = page.getByRole("combobox", { name: "Feature", exact: true });
  await features.click();
  await page.getByRole("option", { name: "Relay" }).click();
  if (!(await left(page).isVisible())) await panel.click();
  await left(page).getByRole("button", { name: "Overview", exact: true }).click();
  await expect(left(page)).toBeHidden();
  const overview = page.getByRole("region", { name: "Overview" });
  await expect(overview.getByRole("list", { name: "Open Workers of pocket" })).toContainText("W1");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    expect(await overview.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await page.screenshot({ path: info.outputPath(`phone-${scheme}.png`) });
  }

  s.tmux("kill-session", "-t", `=${worker}`);
  const open = overview.getByRole("list", { name: "Open Workers of pocket" }).getByRole("button", { name: "Open W1 of M1A1 in pocket" });
  // Ended from outside, its record may still name a conversation; either way the page leads to what there is.
  s.upsertRecord(worker, { agent_session_id: null });
  await expect(async () => {
    await open.click();
    await expect(overview.getByRole("alert")).toContainText("W1 left nothing to open", { timeout: 1000 });
  }).toPass({ timeout: 15_000 });
  const artifact = join(s.root, "state/projects/pocket", state(s, "pocket").workers.W1.artifact);
  mkdirSync(join(artifact, ".."), { recursive: true });
  writeFileSync(artifact, "# Folded twice\n");
  await open.click();
  await expect(page.getByText("Folded twice")).toBeVisible();

  const before = asked;
  await page.waitForTimeout(11_000);
  expect(asked).toBe(before);
});
