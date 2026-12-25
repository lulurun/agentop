import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { expectValue, pick, pickLabel } from "./select";

const services: Service[] = [];
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
});
async function feature(page: Page, label: string) {
  const compact = page.getByRole("combobox", { name: "Feature" });
  if (await compact.isVisible()) await pickLabel(compact, label);
  else await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: label, exact: true }).click();
}
const left = (page: Page) => page.getByRole("complementary", { name: "Left panel" });
const creator = (page: Page) => page.getByRole("region", { name: "New project", exact: true });
type SessionRecord = { display_name: string; tool: string; project: string; params?: { model?: string } };
const sessions = (s: Service, name = "pilot") => Object.fromEntries(Object.entries(
  JSON.parse(readFileSync(join(s.root, "state/state/sessions.json"), "utf8")).sessions as Record<string, SessionRecord>,
).filter(([, row]) => row.project === name));

async function relayFlow(page: Page, info: TestInfo, { expectNoTrack }: { expectNoTrack: boolean }) {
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
  const enabled = await page.request.post(`${s.url}/api/v3/plugin/relay/enable`, { headers });
  expect(enabled.ok()).toBeTruthy();
  await feature(page, "Relay");
  await left(page).getByRole("button", { name: "New project", exact: true }).click();
  await expect(creator(page).getByLabel("Name", { exact: true })).toHaveValue("");
  await creator(page).getByLabel("Name", { exact: true }).fill("pilot");
  await expectValue(creator(page).getByLabel("Paxton tool"), "codex", "codex");
  await pick(creator(page).getByLabel("Paxton model"), "gpt-6.2-sol");
  await pick(creator(page).getByLabel("Fox tool"), "claude");
  await expectValue(creator(page).getByLabel("Fox model"), "", "Configured default");
  await pick(creator(page).getByLabel("Fox model"), "claude-sonnet-5-5");
  await expectValue(creator(page).getByLabel("Paxton model"), "gpt-6.2-sol");
  await page.screenshot({ path: info.outputPath("relay-creation.png") });
  const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/plugin/relay/projects"));
  await creator(page).getByRole("button", { name: "Create", exact: true }).click();
  expect((await request).postDataJSON()).toEqual({ name: "pilot", paxton: { tool: "codex", model: "gpt-6.2-sol" }, fox: { tool: "claude", model: "claude-sonnet-5-5" } });
  await expect(page.getByRole("tab", { name: "Paxton: pilot", exact: true })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("tab", { name: "Progress: pilot", exact: true })).toBeVisible();
  await expect(page.getByTestId("terminal")).toContainText("PAXTON_SKILL.md", { timeout: 45_000 });
  expect(Object.values(sessions(s)).map((r) => r.display_name)).toEqual(["Paxton"]);
  const paxton = Object.keys(sessions(s))[0];
  await expect.poll(() => page.evaluate(() => {
    const host = window.agentop.getHosts().find((host) => host.connected)!;
    return window.agentop.getSession(host.id, "Paxton", { where: "Relay", project: "pilot" })?.sessionId;
  })).toBe(paxton);
  await expect(left(page).getByRole("navigation", { name: "Sessions", exact: true })).toContainText("Paxton");
  await expect(page.getByRole("complementary", { name: "Right panel" })).toContainText("gpt-6.2-sol");
  if (expectNoTrack) await expect(page.getByText("No track yet.", { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("tab", { name: "Paxton: pilot", exact: true })).toBeVisible();
  expect(Object.keys(sessions(s))).toEqual([paxton]);
  // The fake Paxton invokes the real existing approved-plan command lifecycle.
  const plan = join(s.root, "plan.json");
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: "Browser Relay proof", milestones: [{ title: "Proof", actions: [{ title: "Record evidence", goal: "Check browser evidence", acceptance: ["PASS recorded"] }] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Owner approved browser proof", "--json"], paxton);
  await expect.poll(() => Object.entries(sessions(s)).find(([, row]) => row.display_name === "Fox")?.[0], { timeout: 30_000 }).toBeTruthy();
  const foxSession = Object.entries(sessions(s)).find(([, row]) => row.display_name === "Fox")![0];
  expect(foxSession).not.toBe(paxton);
  await expect(left(page).getByRole("navigation", { name: "Sessions", exact: true })).toContainText("Fox", { timeout: 30_000 });
  await left(page).getByRole("button", { name: /^Fox/ }).click();
  const activePane = page.locator('.workbench:not([hidden]) .tab-pane:not([hidden])');
  const assertInputLocked = async (label: string, session: string) => {
    const prompt = activePane.getByRole("textbox", { name: `Prompt for ${label}`, exact: true });
    const terminal = activePane.locator(".terminal[data-status]");
    const keyboard = activePane.getByRole("textbox", { name: "Terminal input", exact: true });
    await expect(prompt).toBeDisabled();
    await expect(activePane.getByRole("status")).toContainText("For new requests, please talk to Paxton.");
    await expect(activePane.getByRole("switch")).toHaveCount(0);
    await expect(activePane.getByRole("button", { name: "Send", exact: true })).toHaveCount(0);
    await page.keyboard.press("Control+Shift+KeyM");
    await expect(prompt).toBeDisabled();
    await expect(terminal).toHaveAttribute("data-typing", "off");
    await expect(keyboard).toHaveAttribute("readonly", "");
    await keyboard.focus();
    await page.keyboard.type("blocked terminal input");
    await page.keyboard.press("Enter");
    const pane = s.tmux("capture-pane", "-p", "-t", `=${session}:`);
    expect(pane).not.toContain("blocked terminal input");
  };
  await assertInputLocked("Fox", foxSession);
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
  await page.reload();
  await assertInputLocked("Fox", foxSession);

  const worker = JSON.parse(s.cli(["relay", "fox", "execute", "M1A1", "--brief", "Record browser proof in the assigned artifact", "--tool", "claude", "--model", "haiku", "--json"], foxSession));
  expect(worker.worker).toBe("W1");
  const showWorker = () => left(page).getByRole("button", { name: /^W1 claude/ }).click({ timeout: 30_000 });
  await showWorker();
  await assertInputLocked("W1", worker.session);
  await page.reload();
  await assertInputLocked("W1", worker.session);
  await page.screenshot({ path: info.outputPath("relay-worker-locked.png") });

  const inputOff = await page.request.post(`${s.url}/api/v3/plugin/input/disable`, { headers });
  expect(inputOff.ok()).toBeTruthy();
  await assertInputLocked("W1", worker.session);
  await left(page).getByRole("button", { name: /^Fox/ }).click();
  await assertInputLocked("Fox", foxSession);
  const inputOn = await page.request.post(`${s.url}/api/v3/plugin/input/enable`, { headers });
  expect(inputOn.ok()).toBeTruthy();
  await expect(page.getByRole("complementary", { name: "Right panel" }).getByText("claude", { exact: true }).first()).toBeVisible();
  const paxtonTab = page.getByRole("tab", { name: "Paxton: pilot", exact: true });
  await paxtonTab.click();
  const paxtonPrompt = activePane.getByRole("textbox", { name: "Prompt for Paxton", exact: true });
  await paxtonPrompt.fill("owner request to Paxton");
  await paxtonPrompt.press("Control+Enter");
  await expect(activePane.getByTestId("terminal")).toContainText("got: owner request to Paxton");
  await showWorker();
  await assertInputLocked("W1", worker.session);
  await paxtonTab.click();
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
  expect(Object.values(sessions(s)).map((r) => r.display_name).sort()).toEqual(["Fox", "Paxton", "W1"]);
  const disabled = await page.request.post(`${s.url}/api/v3/plugin/relay/disable`, { headers });
  expect(disabled.ok()).toBeTruthy();
  await expect(page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true })).toHaveCount(0);
  expect((await page.request.get(`${s.url}/api/v3/plugin/relay/projects`, { headers })).status()).toBe(404);
  await expect.poll(() => page.evaluate(() => {
    const host = window.agentop.getHosts().find((host) => host.connected)!;
    return window.agentop.getSession(host.id, "Paxton", { where: "Relay", project: "pilot" });
  })).toBeUndefined();
}

test("Relay gating, independent creation, Paxton-first browsing, progress and new-plan starts Fox", async ({ page }, info) => {
  test.setTimeout(180_000);
  await relayFlow(page, info, { expectNoTrack: true });
});

// Companion for U1 (a new project's Progress shows missing-file notices instead of "No track yet."): the original above stays
// raw at that line; this one runs the creation selects, Fox lock, Worker and the rest of the flow without that one assertion.
test("Relay flow after the new-project notice line (companion for the unresolved No track yet. regression)", async ({ page }, info) => {
  test.setTimeout(180_000);
  await relayFlow(page, info, { expectNoTrack: false });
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
  await pick(creator(page).getByLabel("Paxton tool"), "claude");
  await expectValue(creator(page).getByLabel("Fox tool"), "codex", "codex");
  await expectValue(creator(page).getByLabel("Paxton model"), "", "Configured default");
  await expectValue(creator(page).getByLabel("Fox model"), "", "Configured default");
  await page.screenshot({ path: info.outputPath("relay-phone-creation.png") });
  // Enter on a picker opens it (the old shortcut that submitted from it is gone); Escape closes it. Enter in Name submits.
  const foxModel = creator(page).getByRole("combobox", { name: "Fox model" });
  await foxModel.focus();
  await foxModel.press("Enter");
  await expect(foxModel).toHaveAttribute("aria-expanded", "true");
  await foxModel.press("Escape");
  await expect(foxModel).toHaveAttribute("aria-expanded", "false");
  await creator(page).getByLabel("Name", { exact: true }).press("Enter");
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



test("Relay Progress Viewer displays new records and read-only old history", async ({ page }, info) => {
  const s = new Service("relay-history");
  services.push(s);
  const project = join(s.root, "state/projects/history");
  mkdirSync(join(project, ".project"), { recursive: true });
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true } }));
  writeFileSync(join(project, ".project/project.json"), JSON.stringify({ owner: "relay", settings: {
    paxton: { tool: "codex", model: null }, fox: { tool: "codex", model: null },
  } }));
  const action = { id: "M1A1", title: "New action", goal: "New result", acceptance: ["Verified"], depends_on: [], status: "done", push_backs: 0, allowance: 0 };
  const state = { schema_version: 2, roles: {}, plans: { P2: { id: "P2", direction: "New record direction", milestones: [{ id: "M1", title: "New milestone", actions: [action] }] } },
    current_plan: "P2", queued_plan: null, run_state: "complete", workers: {}, questions: {}, messages: {}, events: [], fox_usage: {} };
  const record = JSON.stringify(state);
  writeFileSync(join(project, ".project/relay.json"), record);
  for (const n of [1, 2]) {
    mkdirSync(join(project, `track/${n}`), { recursive: true });
    writeFileSync(join(project, `track/${n}/DIRECTION.md`), `# P${n}\n\n## Direction\n\n${n === 1 ? "Historical direction" : "New record direction"}\n`);
    writeFileSync(join(project, `track/${n}/PLAN.md`), n === 1 ? "# Historical plan\n" : "# P2 plan\n\n## M1: New milestone\n\n### M1A1: New action [done]\n");
  }
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await feature(page, "Relay");
  await left(page).getByRole("button", { name: "history", exact: true }).click();
  await expect(page.getByText("New record direction", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("new-plan.png") });
  await pick(page.getByRole("combobox", { name: "Direction" }), "1");
  await expect(page.getByText("Historical direction", { exact: true })).toBeVisible();
  await expect(page.getByText("Historical plan", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("old-plan.png") });
  expect(JSON.parse(readFileSync(join(project, ".project/relay.json"), "utf8"))).toEqual(state);
  expect(readFileSync(join(project, "track/1/PLAN.md"), "utf8")).toBe("# Historical plan\n");
});

test("Relay Progress Viewer says why a Worker's model was chosen", async ({ page }, info) => {
  const s = new Service("relay-choice");
  services.push(s);
  const project = join(s.root, "state/projects/choice");
  mkdirSync(join(project, ".project"), { recursive: true });
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true } }));
  writeFileSync(join(project, ".project/project.json"), JSON.stringify({ owner: "relay", settings: {
    paxton: { tool: "codex", model: null }, fox: { tool: "codex", model: null },
  } }));
  const action = { id: "M1A1", title: "Action", goal: "Result", acceptance: ["Verified"], depends_on: [], status: "done", push_backs: 0, allowance: 0 };
  const past = { counted: 10, needed: 8, first_round: 9 };
  const sentence = "claude (opus) for standard work: codex set aside on past outcomes";
  const worker = { id: "W1", plan: "P1", action: "M1A1", coordinator: "fox", session: "w1", project: "choice", tool: "claude", model: "opus",
    selection: "the long line", brief: "Do it", goal: "Result", acceptance: ["Verified"], artifact: "results/w1.md", launch: "started", status: "accepted",
    opened_at: 1_700_000_000, closed_at: 1_700_000_100, rounds: [{ round: 1, sent_at: 1_700_000_000, reported_at: 1_700_000_050, summary: "Done" }],
    selection_basis: { mode: "auto", tier: "standard", chosen_tier: "standard", providers: {}, choice: { sentence, decided_by: "outcomes", considered: [
      { provider: "claude", model: "opus", outcome: "chosen", reason: null, detail: "at 12%", quota: { used_percent: 12, age_seconds: 4 }, outcomes: past },
      { provider: "codex", model: "gpt", outcome: "not-needed", reason: "weaker-outcomes", detail: "at 15%, set aside on past outcomes",
        quota: { used_percent: 15, age_seconds: 4 }, outcomes: { ...past, first_round: 2 } }] } } };
  writeFileSync(join(project, ".project/relay.json"), JSON.stringify({ schema_version: 2, roles: {},
    plans: { P1: { id: "P1", direction: "Choice", milestones: [{ id: "M1", title: "One", actions: [action] }] } },
    current_plan: "P1", queued_plan: null, run_state: "complete", workers: { W1: worker }, questions: {}, messages: {}, events: [], fox_usage: {} }));
  mkdirSync(join(project, "track/1"), { recursive: true });
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await feature(page, "Relay");
  await left(page).getByRole("button", { name: "choice", exact: true }).click();
  const row = page.locator(".progress-row", { hasText: "W1" });
  // What is above the row is still loading, and can move it between the press and the release.
  await expect(async () => {
    if (await row.getAttribute("aria-expanded") !== "true") await row.click();
    await page.waitForTimeout(300);
    await expect(row).toHaveAttribute("aria-expanded", "true", { timeout: 500 });
  }).toPass({ timeout: 15_000 });
  await expect(page.getByText(sentence, { exact: true })).toBeVisible();
  await expect(page.getByText("codex (gpt): not needed · at 15%, set aside on past outcomes · quota read 4 s before · 2 of 10 past Workers signed off first time")).toBeVisible();
  await page.locator(".progress-detail").screenshot({ path: info.outputPath("relay-choice.png") });
});

test("Relay provider preferences are set, refused, kept and read back", async ({ page }, info) => {
  const s = new Service("relay-providers");
  services.push(s);
  const meta = join(s.root, "state/projects/pilot/.project");
  mkdirSync(meta, { recursive: true });
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true } }));
  const roles = { paxton: { tool: "claude", model: null }, fox: { tool: "claude", model: null } };
  writeFileSync(join(meta, "project.json"), JSON.stringify({ owner: "relay", settings: roles }));
  const saved = () => JSON.parse(readFileSync(join(meta, "project.json"), "utf8")).settings;
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await feature(page, "Relay");
  await left(page).getByRole("button", { name: "pilot", exact: true }).click();
  const policy = page.getByRole("complementary", { name: "Right panel" }).getByRole("group", { name: "Provider preferences" });
  await expect(policy).toContainText("Relay chooses among every installed tool");
  await policy.getByRole("button", { name: "Edit provider preferences" }).click();
  await pick(policy.getByLabel("claude", { exact: true }), "excluded");
  await policy.getByRole("button", { name: "Save", exact: true }).click();
  await expect(policy.getByRole("alert")).toContainText("Paxton is set to claude");
  expect(saved()).toEqual(roles);
  await pick(policy.getByLabel("claude", { exact: true }), "preferred");
  await pick(policy.getByLabel("codex", { exact: true }), "fallback");
  await pick(policy.getByLabel("antigravity", { exact: true }), "excluded");
  await page.screenshot({ path: info.outputPath("relay-providers-edit.png") });
  await policy.getByRole("button", { name: "Save", exact: true }).click();
  await expect(policy).toContainText("antigravity: Excluded");
  const wanted = { prefer: ["claude"], fallback: ["codex"], exclude: ["antigravity"] };
  expect(saved()).toEqual({ ...roles, providers: wanted });
  expect(JSON.parse(s.cli(["relay", "providers", "--project", "pilot", "--json"]))).toMatchObject(wanted);
  // A change made elsewhere shows without a reload; a reload shows the same.
  s.cli(["relay", "providers", "--fallback", "none", "--project", "pilot", "--json"]);
  await expect(policy).toContainText("codex: No preference", { timeout: 15_000 });
  await page.reload();
  await expect(policy).toContainText("claude: Preferred");
  await page.screenshot({ path: info.outputPath("relay-providers.png") });
});
