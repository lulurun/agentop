import { expect, test, type Page } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { pick } from "./select";
import { Service } from "./service";

test.use({ actionTimeout: 15_000 });

let s: Service | null = null;
test.afterEach(async () => { await s?.dispose(); s = null; });

const state = (name: string) => JSON.parse(readFileSync(join(s!.root, `state/projects/${name}/.project/relay.json`), "utf8"));

/** A project whose first action was reported, sent back and signed off, with a question answered. */
async function story(name: string) {
  s = new Service(name);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true }, files: { enabled: true } }));
  await s.start();
  const made = JSON.parse(s.cli(["relay", "create", name, "--paxton-tool", "codex", "--fox-tool", "claude", "--json"]));
  const plan = join(s.root, "plan.json");
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: "Paint it", milestones: [{ title: "One", actions: [
    { title: "Paint the wall", goal: "Do it", acceptance: ["Done"] }, { title: "Then this", goal: "Do it", acceptance: ["Done"] },
  ] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Approved by the owner", "--json"], made.paxton_session);
  await expect.poll(() => state(name).roles.fox?.ready, { timeout: 40_000 }).toBe(true);
  const fox = state(name).roles.fox.session;
  const worker = JSON.parse(s.cli(["relay", "fox", "execute", "M1A1", "--brief", "Do it", "--tool", "claude", "--model", "haiku", "--json"], fox)).session as string;
  await expect.poll(() => state(name).workers.W1?.launch, { timeout: 40_000 }).toBe("started");
  const report = () => {
    const file = join(s!.root, `state/projects/${name}`, state(name).workers.W1.artifact);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, "# The wall is painted\n");
  };
  report();
  s.cli(["relay", "worker", "report", "--summary", "Painted, password=hunter2hunter2", "--json"], worker);
  s.cli(["relay", "fox", "confirm", "--question", "Which colour comes next?", "--recommend", "Blue", "--action", "M1A2", "--json"], fox);
  s.cli(["relay", "fox", "signoff", "M1A1", "--checked", "Looked at every corner", "--json"], fox);
  return { fox, worker, paxton: made.paxton_session as string };
}

const left = (page: Page) => page.getByRole("complementary", { name: "Left panel" });

test("tells one action's story with reasons, filters by keyboard, and opens its report", async ({ page }, info) => {
  test.setTimeout(180_000);
  const { fox } = await story("wall");
  const asked: string[] = [];
  page.on("request", (r) => { if (r.url().includes("/activity")) asked.push(r.url()); });
  await page.goto(s!.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true }).click();
  await left(page).getByText("wall", { exact: true }).first().click();
  await expect(left(page).getByRole("button", { name: "Activity", exact: true })).toBeVisible();
  expect(asked).toEqual([]);
  await left(page).getByRole("button", { name: "Activity", exact: true }).click();
  const list = page.getByRole("region", { name: "Activity of wall" });
  const steps = list.getByRole("list", { name: "Steps, newest first" });
  await expect(steps).toContainText("M1A1 was signed off");
  await expect(steps).toContainText("Looked at every corner");
  await expect(steps).toContainText("W1 reported");
  await expect(steps).toContainText("Approved by the owner");
  await expect(list).not.toContainText("hunter2");
  await page.screenshot({ path: info.outputPath("activity.png") });

  const about = list.getByRole("textbox", { name: "Action, Worker or question" });
  await about.focus();
  await page.keyboard.type("q1");
  await page.keyboard.press("Enter");
  await expect(list).toContainText("Only Q1: Which colour comes next?");
  await expect(steps.getByRole("heading")).toHaveCount(1);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Tab");
  await expect(list.getByRole("button", { name: "Show all" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(steps).toContainText("W1 reported");
  await pick(list.getByLabel("Show", { exact: true }), "decisions");
  await expect(steps).toContainText("signed off");
  await expect(steps).not.toContainText("W1 reported");

  // Nothing is asked for by itself; Refresh puts what is new on top.
  const before = asked.length;
  s!.cli(["relay", "fox", "confirm", "--question", "And after that?", "--recommend", "Green", "--action", "M1A2", "--json"], fox);
  await page.waitForTimeout(4_000);
  expect(asked.length).toBe(before);
  await list.getByRole("button", { name: "Refresh" }).click();
  await expect(steps.locator(".activity-step").first()).toContainText("And after that?");

  await pick(list.getByLabel("Show", { exact: true }), "main");
  await steps.getByRole("button", { name: /_round1\.md$|\.md$/ }).first().click();
  await expect(page.getByRole("tab", { name: /\.md/ })).toHaveAttribute("aria-selected", "true");
});

test("fits a phone in light and dark, and says the same after the service restarts", async ({ page }, info) => {
  test.setTimeout(180_000);
  await story("pocket");
  await page.setViewportSize({ width: 360, height: 740 });
  await page.goto(s!.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await page.getByRole("combobox", { name: "Feature", exact: true }).click();
  await page.getByRole("option", { name: "Relay" }).click();
  if (!(await left(page).isVisible())) await page.getByRole("button", { name: /left panel/i }).first().click();
  await left(page).getByText("pocket", { exact: true }).first().click();
  if (!(await left(page).isVisible())) await page.getByRole("button", { name: /left panel/i }).first().click();
  await left(page).getByRole("button", { name: "Activity", exact: true }).click();
  await expect(left(page)).toBeHidden();
  const list = page.getByRole("region", { name: "Activity of pocket" });
  await pick(list.getByLabel("Show", { exact: true }), "decisions");
  const texts = () => list.locator(".activity-step > p:first-child").allTextContents();
  await expect(list).toContainText("signed off");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    expect(await list.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await page.screenshot({ path: info.outputPath(`phone-${scheme}.png`) });
  }
  const before = await texts();
  await s!.stop();
  await s!.start();
  await expect(page.locator(".link-connected")).toBeVisible({ timeout: 45_000 });
  await list.getByRole("button", { name: "Refresh" }).click();
  await expect(list.getByRole("button", { name: "Refresh" })).toBeEnabled();
  await expect(list.getByRole("alert")).toHaveCount(0);
  expect(await texts()).toEqual(before);
});
