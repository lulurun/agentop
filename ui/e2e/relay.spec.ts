import { expect, test, type Page } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

const services: Service[] = [];
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
});
async function feature(page: Page, label: string) {
  const compact = page.getByRole("combobox", { name: "Feature" });
  if (await compact.isVisible()) await compact.selectOption({ label });
  else await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: label, exact: true }).click();
}
const left = (page: Page) => page.getByRole("complementary", { name: "Left panel" });
const creator = (page: Page) => page.getByRole("region", { name: "New project", exact: true });
const sessions = (s: Service, name = "pilot") => JSON.parse(readFileSync(join(s.root, "state/projects", name, ".project/sessions.json"), "utf8")).sessions as Record<string, { display_name: string; tool: string; params?: { model?: string } }>;

test("Relay gating, independent creation, Paxton-first browsing, progress and existing Fox run start", async ({ page }, info) => {
  test.setTimeout(180_000);
  const s = await new Service("relay-box").start();
  services.push(s);
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true })).toHaveCount(0);
  const headers = await page.evaluate(() => {
    const connections = JSON.parse(localStorage.getItem("agentop.connections") ?? "[]");
    return { Authorization: `Bearer ${connections[0].token}` };
  });
  // Enable through the real plugin endpoint; the open UI receives its plugin event.
  const enabled = await page.request.patch(`${s.url}/api/v2/plugins/relay`, { headers, data: { enabled: true } });
  expect(enabled.ok()).toBeTruthy();
  await feature(page, "Relay");
  await left(page).getByRole("button", { name: "New project", exact: true }).click();
  await expect(creator(page).getByLabel("Name", { exact: true })).toHaveValue("");
  await creator(page).getByLabel("Name", { exact: true }).fill("pilot");
  await expect(creator(page).getByLabel("Paxton tool")).toHaveValue("codex");
  await creator(page).getByLabel("Paxton model").selectOption("gpt-6.2-sol");
  await creator(page).getByLabel("Fox tool").selectOption("claude");
  await expect(creator(page).getByLabel("Fox model")).toHaveValue("");
  await creator(page).getByLabel("Fox model").selectOption("claude-sonnet-5-5");
  await expect(creator(page).getByLabel("Paxton model")).toHaveValue("gpt-6.2-sol");
  await page.screenshot({ path: info.outputPath("relay-creation.png") });
  const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/plugins/relay/projects"));
  await creator(page).getByRole("button", { name: "Create", exact: true }).click();
  expect((await request).postDataJSON()).toEqual({ name: "pilot", paxton: { tool: "codex", model: "gpt-6.2-sol" }, fox: { tool: "claude", model: "claude-sonnet-5-5" } });
  await expect(page.getByRole("tab", { name: "Paxton: pilot", exact: true })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("tab", { name: "Progress: pilot", exact: true })).toBeVisible();
  await expect(page.getByTestId("terminal")).toContainText("got: You are Paxton", { timeout: 45_000 });
  expect(Object.values(sessions(s)).map((r) => r.display_name)).toEqual(["Paxton"]);
  const paxton = Object.keys(sessions(s))[0];
  await expect.poll(() => page.evaluate(() => {
    const host = window.agentop.getHosts().find((host) => host.connected)!;
    return window.agentop.getSession(host.id, "Paxton", { where: "Relay", project: "pilot" })?.sessionId;
  })).toBe(paxton);
  await expect(left(page).getByRole("navigation", { name: "Sessions", exact: true })).toContainText("Paxton");
  await expect(page.getByRole("complementary", { name: "Right panel" })).toContainText("gpt-6.2-sol");
  await expect(page.getByText("No track yet.", { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("tab", { name: "Paxton: pilot", exact: true })).toBeVisible();
  expect(Object.keys(sessions(s))).toEqual([paxton]);
  // The fake Paxton invokes the real existing approved-plan command lifecycle.
  const plan = join(s.root, "plan.json");
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: "Browser Relay proof", milestones: [{ title: "Proof", actions: [{ title: "Record evidence", goal: "Check browser evidence", acceptance: ["PASS recorded"] }] }] }));
  s.cli(["relay", "plan", "publish", "--file", plan, "--approval", "Owner approved browser proof", "--json"], paxton);
  const run = JSON.parse(s.cli(["relay", "run", "start", "--revision", "P1R1", "--json"], paxton));
  expect(run.fox_session).not.toBe(paxton);
  await expect(left(page).getByRole("navigation", { name: "Sessions", exact: true })).toContainText("Fox", { timeout: 30_000 });
  await left(page).getByRole("button", { name: /^Fox/ }).click();
  const activePane = page.locator('.workbench:not([hidden]) .tab-pane:not([hidden])');
  const foxPrompt = activePane.getByRole("textbox", { name: "Prompt for Fox", exact: true });
  const unlock = activePane.getByRole("switch", { name: "Unlock input to Fox", exact: true });
  await expect(foxPrompt).toBeDisabled();
  await expect(activePane.getByRole("status")).toContainText("For new requests, please talk to Paxton.");
  await page.keyboard.press("Control+Shift+KeyM");
  await expect(foxPrompt).toBeDisabled();
  await expect(unlock).not.toBeChecked();
  await page.setViewportSize({ width: 1100, height: 820 });
  await expect.poll(() => activePane.locator(".input-lock-overlay").evaluate((overlay) => {
    const bounds = overlay.getBoundingClientRect();
    return [...overlay.children].every((child) => {
      const rect = child.getBoundingClientRect();
      return rect.top >= bounds.top && rect.bottom <= bounds.bottom;
    });
  })).toBe(true);
  await page.setViewportSize({ width: 1360, height: 820 });
  await page.screenshot({ path: info.outputPath("relay-fox-locked.png") });
  await unlock.click();
  await expect(unlock).toBeChecked();
  await expect(foxPrompt).toBeEditable();
  await foxPrompt.fill("direct Fox input after explicit unlock");
  await foxPrompt.press("Control+Enter");
  await expect(activePane.getByTestId("terminal")).toContainText("got: direct Fox input after explicit unlock");
  await unlock.click();
  await expect(foxPrompt).toBeDisabled();
  await page.reload();
  await expect(activePane.getByRole("switch", { name: "Unlock input to Fox", exact: true })).not.toBeChecked();
  await expect(foxPrompt).toBeDisabled();
  const inputOff = await page.request.patch(`${s.url}/api/v2/plugins/input`, { headers, data: { enabled: false } });
  expect(inputOff.ok()).toBeTruthy();
  await expect(foxPrompt).toBeDisabled();
  const worker = JSON.parse(s.cli(["relay", "task", "start", "proof", "--revision", "P1R1", "--action", "M1A1", "--cwd", join(s.root, "state/projects/pilot"),
    "--artifact", "results/proof.md", "--tool", "claude", "--model", "haiku", "--selection-reason", "Browser input lock verification", "--json"], run.fox_session));
  expect(worker.id).toBe("P1_M1A1-1");
  await left(page).getByRole("button", { name: /^proof claude/ }).click();
  await expect(activePane.getByRole("textbox", { name: "Prompt for proof", exact: true })).toBeDisabled();
  await expect(activePane.getByRole("switch")).toHaveCount(0);
  await page.keyboard.press("Control+Shift+KeyM");
  await expect(activePane.getByRole("textbox", { name: "Prompt for proof", exact: true })).toBeDisabled();
  await expect(activePane.locator(".terminal[data-status]")).toHaveAttribute("data-typing", "off");
  await expect(activePane.getByRole("textbox", { name: "Terminal input", exact: true })).toHaveAttribute("readonly", "");
  await page.screenshot({ path: info.outputPath("relay-worker-locked.png") });
  const inputOn = await page.request.patch(`${s.url}/api/v2/plugins/input`, { headers, data: { enabled: true } });
  expect(inputOn.ok()).toBeTruthy();
  await expect(page.getByRole("complementary", { name: "Right panel" }).getByText("claude", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("tab", { name: "Paxton: pilot", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Paxton: pilot", exact: true }).click();
  const refresh = page.getByRole("button", { name: /Refresh/ });
  await refresh.click();
  await expect(page.getByText("Browser Relay proof", { exact: true })).toBeVisible();
  const result = join(s.root, "state/projects/pilot/results");
  mkdirSync(result, { recursive: true });
  writeFileSync(join(result, "P1_M1A1_browser.md"), "# PASS browser result\n");
  await refresh.click();
  await page.getByRole("button", { name: "P1_M1A1_browser.md", exact: true }).click();
  await expect(page.getByText("PASS browser result", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("relay-running.png") });
  expect(Object.values(sessions(s)).map((r) => r.display_name).sort()).toEqual(["Fox", "Paxton", "proof"]);
  const disabled = await page.request.patch(`${s.url}/api/v2/plugins/relay`, { headers, data: { enabled: false } });
  expect(disabled.ok()).toBeTruthy();
  await expect(page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true })).toHaveCount(0);
  expect((await page.request.get(`${s.url}/api/v2/plugins/relay/projects`, { headers })).status()).toBe(404);
  await expect.poll(() => page.evaluate(() => {
    const host = window.agentop.getHosts().find((host) => host.connected)!;
    return window.agentop.getSession(host.id, "Paxton", { where: "Relay", project: "pilot" });
  })).toBeUndefined();
});

test("Relay narrow-screen creation submits from selects and keeps independent role defaults", async ({ page }, info) => {
  test.setTimeout(90_000);
  await page.setViewportSize({ width: 430, height: 932 });
  const s = new Service("relay-phone");
  services.push(s);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ "relay": { enabled: true } }));
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await feature(page, "Relay");
  await page.getByRole("button", { name: "Toggle left panel", exact: true }).click();
  await left(page).getByRole("button", { name: "New project", exact: true }).click();
  await expect(page.locator(".sidebar")).toHaveCount(0);
  await expect(creator(page).getByLabel("Name", { exact: true })).toBeFocused();
  await creator(page).getByLabel("Name", { exact: true }).fill("phone");
  await creator(page).getByLabel("Paxton tool").selectOption("claude");
  await expect(creator(page).getByLabel("Fox tool")).toHaveValue("codex");
  await expect(creator(page).getByLabel("Paxton model")).toHaveValue("");
  await expect(creator(page).getByLabel("Fox model")).toHaveValue("");
  await page.screenshot({ path: info.outputPath("relay-phone-creation.png") });
  await creator(page).getByLabel("Fox model").press("Enter");
  await expect(page.getByRole("tab", { name: "Paxton: phone", exact: true })).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "Toggle right area", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Progress: phone", exact: true })).toBeVisible();
  expect(Object.values(sessions(s, "phone")).map((r) => r.display_name)).toEqual(["Paxton"]);
  const saved = JSON.parse(readFileSync(join(s.root, "state/projects/phone/.project/project.json"), "utf8"));
  expect(saved.settings).toEqual({ paxton: { tool: "claude", model: null }, fox: { tool: "codex", model: null } });
  await page.screenshot({ path: info.outputPath("relay-phone-created.png") });
  await page.getByRole("button", { name: "Toggle left area", exact: true }).click();
  const ids = Object.keys(sessions(s, "phone"));
  s.tmux("kill-session", "-t", `=${ids[0]}`);
  await expect(page.getByRole("heading", { name: "No Paxton is running in phone" })).toBeVisible({ timeout: 15_000 });
  await page.reload();
  await expect(page.getByRole("heading", { name: "No Paxton is running in phone" })).toBeVisible();
  expect(Object.keys(sessions(s, "phone"))).toEqual(ids);
  expect(s.tmux("list-sessions", "-F", "#S").trim()).toBe("keeper");
  await page.screenshot({ path: info.outputPath("relay-phone-no-paxton.png") });
});


