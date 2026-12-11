// BASELINE_OUT=<dir> npx playwright test -c baseline/playwright.config.ts
import { expect, test, type Browser, type Locator, type Page, type Route } from "@playwright/test";
import { mkdirSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "../e2e/service";
import { expressive, outlined } from "../e2e/theme-fixtures";
import { describeSelect, Recorder } from "./snap";

const OUT = process.env.BASELINE_OUT;
if (!OUT) throw new Error("set BASELINE_OUT to the directory to write");
const fixtureName = process.env.BASELINE_THEME_FIXTURE;
const fixture = fixtureName === "expressive" ? expressive : fixtureName === "outlined" ? outlined : undefined;
if (fixtureName && !fixture) throw new Error("Unknown baseline theme fixture.");

const VIEWPORTS = [
  { width: 1360, height: 820 },
  { width: 820, height: 1000 },
  { width: 390, height: 844 },
];
const SCHEMES = ["dark", "light"] as const;

function seed(s: Service) {
  const state = join(s.root, "state/state");
  mkdirSync(state, { recursive: true });
  writeFileSync(join(state, "plugins.json"), JSON.stringify(Object.fromEntries(["input", "relay", "memory", "dialogue"].map((id) => [id, { enabled: true }]))));

  const project = join(s.root, "project");
  writeFileSync(join(project, "README.md"), "# Notes\n\nA fake agent is ready. The agent waits.\n\n- one agent\n- two\n");
  writeFileSync(join(project, "tool.py"), "def agent(name: str) -> str:\n    # fake\n    return f\"agent {name}\"\n");

  const sessions: Record<string, unknown> = {};
  const now = Date.now() / 1000;
  for (const [id, name, tool, agent, ago, description] of [
    ["fix-login-1", "fix-login", "claude", "aaa", 7200, "Login bug"],
    ["docs-2", "docs", "codex", "bbb", 3600, undefined],
  ] as const) {
    sessions[id] = { managed: true, tool, agent_session_id: agent, display_name: name, description, cwd: project, created_at: now - ago - 600, ended_at: now - ago };
    const folder = join(s.root, tool === "claude" ? ".claude/projects/-project" : ".codex/sessions/2026/11/15");
    mkdirSync(folder, { recursive: true });
    const file = join(folder, tool === "claude" ? `${agent}.jsonl` : `rollout-2026-11-15-${agent}.jsonl`);
    const lines = [
      { type: "user", uuid: "u1", timestamp: "2026-11-15T10:00:00Z", message: { role: "user", content: "why does the agent login fail?" } },
      { type: "assistant", uuid: "a1", timestamp: "2026-11-15T10:00:09Z", message: { role: "assistant", content: [{ type: "text", text: "The agent token expired." }] } },
    ];
    writeFileSync(file, lines.map((l) => JSON.stringify(l) + "\n").join(""));
    utimesSync(file, now - ago, now - ago);
  }
  writeFileSync(join(state, "sessions.json"), JSON.stringify({ sessions }));

  const dialogue = join(s.root, "state/projects/debate_topic_abcde123");
  mkdirSync(join(dialogue, ".project"), { recursive: true });
  writeFileSync(join(dialogue, ".project/project.json"), JSON.stringify({ owner: "dialogue", created_at: 0 }));
  writeFileSync(join(dialogue, "meta.json"), JSON.stringify({ id: "abcde123", session_a: "diaabcdea-1", session_b: "diaabcdeb-1", agent_a: "claude", agent_b: "codex", max_turns: 10, start_time: "2026-11-01T00:00:00+00:00", status: "completed", scenario_name: "debate", brief_name: "topic" }));
  writeFileSync(join(dialogue, "brief.md"), "Decide the plan.");
  writeFileSync(join(dialogue, "progress.md"), "They agreed.");
  writeFileSync(join(dialogue, "scenario.toml"), 'name = "debate"\n[role_a]\nname = "Pro"\nprompt = "x"\n[role_b]\nname = "Con"\nprompt = "y"\n');
  writeFileSync(join(dialogue, "turns.jsonl"), JSON.stringify({ turn: 1, side: "a", name: "Pro", status: "complete", body: "Agreed: **tests** first.", at: "2026-11-01T00:01:00+00:00" }) + "\n");

  const relay = join(s.root, "state/projects/pilot");
  mkdirSync(join(relay, ".project"), { recursive: true });
  writeFileSync(join(relay, ".project/project.json"), JSON.stringify({ owner: "relay", settings: { paxton: { tool: "codex", model: null }, fox: { tool: "codex", model: null } } }));
  const action = { id: "M1A1", title: "New action", goal: "New result", acceptance: ["Verified"], depends_on: [], status: "done", push_backs: 0, allowance: 0 };
  writeFileSync(join(relay, ".project/relay.json"), JSON.stringify({ schema_version: 2, roles: {}, plans: { P2: { id: "P2", direction: "New record direction", milestones: [{ id: "M1", title: "New milestone", actions: [action] }] } }, current_plan: "P2", queued_plan: null, run_state: "complete", workers: {}, questions: {}, messages: {}, events: [], fox_usage: {} }));
  for (const n of [1, 2]) {
    mkdirSync(join(relay, `track/${n}`), { recursive: true });
    writeFileSync(join(relay, `track/${n}/DIRECTION.md`), `# P${n}\n\n## Direction\n\n${n === 1 ? "Historical direction" : "New record direction"}\n`);
    writeFileSync(join(relay, `track/${n}/PLAN.md`), n === 1 ? "# Historical plan\n" : "# P2 plan\n\n## M1: New milestone\n\n### M1A1: New action [done]\n");
  }
}

async function prepare(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    // A second saved service nothing answers on, so the selector shows two rows and an unreachable state.
    const saved = JSON.parse(localStorage.getItem("agentop.connections") ?? "[]");
    if (saved.length && !saved.some((c: { id: string }) => c.id === "dead")) {
      saved.push({ id: "dead", label: "127.0.0.1:1", alias: "offline-box", url: "http://127.0.0.1:1", token: "" });
      localStorage.setItem("agentop.connections", JSON.stringify(saved));
    }
  });
  page.on("dialog", (dialog) => void dialog.accept());
}

const connected = (page: Page) => expect(page.locator(".link-connected").first()).toBeVisible({ timeout: 30_000 });

/** Show or hide a side panel; below 900px they are overlays that start closed. */
async function side(page: Page, which: "left" | "right", open: boolean) {
  const button = page.getByRole("button", { name: `Toggle ${which} panel`, exact: true });
  if (!(await button.isEnabled())) return;
  if (((await button.getAttribute("aria-pressed")) === "true") !== open) {
    // Under an overlay's scrim only the keyboard reaches the header reliably.
    await page.keyboard.press(which === "left" ? "Control+Shift+Digit1" : "Control+Shift+Digit0");
  }
}
async function sides(page: Page, left: boolean, right: boolean) {
  // Below 900px one overlay covers the other, so close before opening.
  if (!right) await side(page, "right", false);
  if (!left) await side(page, "left", false);
  if (left) await side(page, "left", true);
  if (right) await side(page, "right", true);
}

async function feature(page: Page, label: string) {
  await sides(page, false, false);
  const compact = page.getByRole("combobox", { name: "Feature" });
  if (await compact.isVisible()) await choose(page, compact, label);
  else {
    const button = page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: label, exact: true });
    if ((await button.getAttribute("aria-current")) !== "page") await button.click();
  }
}

const pane = (page: Page) => page.locator(".workbench:not([hidden]) .tab-pane:not([hidden])").first();

async function openSession(page: Page, name: string) {
  await sides(page, true, false);
  await page.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button", { name: new RegExp(`^.*${name}`) }).first().click();
  await sides(page, false, false);
}

/** Open a Select and click the option with this visible name. */
async function choose(page: Page, select: Locator, name: string) {
  const trigger = select.and(page.getByRole("combobox"));
  await trigger.click();
  await page.getByRole("listbox").getByRole("option", { name, exact: true }).click();
}

/** Closed, focused and disabled images of one Select, what its list offers, and the open list. */
async function selection(page: Page, rec: Recorder, name: string, select: Locator) {
  const trigger = select.and(page.getByRole("combobox"));
  await trigger.scrollIntoViewIfNeeded();
  await trigger.evaluate((el: HTMLElement) => el.blur());
  await rec.snap(page, `sel-${name}-closed`, { clip: trigger });
  // The list is read once open, so the closed image is taken before anything touches the page.
  if (await trigger.isEnabled()) await trigger.click();
  const options = await describeSelect(trigger);
  rec.entries.find((e) => e.name === `sel-${name}-closed`)!.options = options;
  await rec.snap(page, `sel-${name}-open`, { keepMouse: true, note: "the Select's own list" });
  await page.keyboard.press("Escape");
  await page.keyboard.press("Shift");
  await trigger.focus();
  await rec.snap(page, `sel-${name}-focused`, { clip: trigger });
  const was = await trigger.evaluate((el: HTMLButtonElement) => {
    const before = el.disabled;
    el.blur();
    el.disabled = true;
    return before;
  });
  await rec.snap(page, `sel-${name}-disabled`, { clip: trigger, note: was ? "disabled by the app" : "disabled attribute forced by the harness" });
  await trigger.evaluate((el: HTMLButtonElement, before) => { el.disabled = before; }, was);
}

async function setup(browser: Browser, s: Service) {
  const context = await browser.newContext({ viewport: VIEWPORTS[0], locale: "en-US", timezoneId: "UTC", colorScheme: "dark" });
  const page = await context.newPage();
  await prepare(page);
  await page.goto(s.signedInUrl);
  await connected(page);
  const cwd = join(s.root, "project");
  // The bar is on, so don't wait on terminal input; gamma's command fails at once.
  for (const [name, tool] of [["gamma", "antigravity"], ["beta", "codex"], ["alpha", "claude"]]) {
    await page.getByRole("button", { name: "New session", exact: true }).click();
    const form = page.getByRole("region", { name: "New session", exact: true });
    // Typing before the default folder arrives would be appended to it.
    await expect(form.getByLabel("Working directory")).not.toHaveValue("");
    await form.getByLabel("Name").fill(name);
    await form.getByLabel("Working directory").fill(cwd);
    await choose(page, form.getByLabel("Harness"), tool);
    await form.getByRole("button", { name: "Start session" }).click();
    await expect(page.getByRole("navigation", { name: "Sessions", exact: true })).toContainText(name, { timeout: 30_000 });
  }
  await expect(page.getByRole("navigation", { name: "Sessions", exact: true })).toContainText("Failed", { timeout: 30_000 });
  if (fixture) {
    const result = await page.evaluate(async (theme) => {
      const result = await window.__themeFixture.install(new TextEncoder().encode(JSON.stringify(theme)));
      if (result === "pending") await window.__themeFixture.confirm();
      return result;
    }, fixture);
    expect(result).toBe("pending");
  }
  const state = await context.storageState({ indexedDB: !!fixture });
  await context.close();
  return state;
}

async function composerScenes(page: Page, s: Service, rec: Recorder) {
  let holdCheck: Route | null = null;
  let holdPrompt: Route | null = null;
  let warn = false;
  await page.route(/\/sessions\/[^/]+\/reception$/, (route) => route.fulfill({ json: { enabled: true } }));
  await page.route(/\/sessions\/[^/]+\/check$/, (route) => { holdCheck = route; });
  await page.route(/\/sessions\/[^/]+\/prompt$/, (route) => { holdPrompt = route; });
  await page.route(/\/sessions\/[^/]+\/context$/, (route) =>
    route.fulfill({ json: { tokens: 150000, window: 200000, percent: warn ? 75 : 10, warn_above: 60, warn } }));
  await page.reload();
  await connected(page);
  await openSession(page, "alpha");
  const prompt = pane(page).getByLabel("Prompt for alpha");
  await expect(prompt).toBeVisible();
  await expect(pane(page).getByRole("button", { name: "Reception" })).toBeVisible();
  await rec.snap(page, "composer-idle-empty");
  await prompt.fill("Add a dark mode to the settings page");
  await rec.snap(page, "composer-idle-text");
  await pane(page).getByRole("button", { name: "tmux prefix, Control B" }).click();
  await rec.snap(page, "composer-prefix");
  await pane(page).getByRole("button", { name: "tmux prefix, Control B" }).click();
  await pane(page).getByRole("button", { name: "Send", exact: true }).click();
  await expect.poll(() => !!holdCheck).toBe(true);
  await rec.snap(page, "composer-checking");
  await holdCheck!.fulfill({ json: { id: "c1", verdict: "clear", reason: "The current work is the login bug.", by: "fake" } });
  await expect(pane(page).getByRole("button", { name: /Clear context/ })).toBeVisible();
  await rec.snap(page, "composer-ask");
  await pane(page).getByRole("button", { name: /Clear context/ }).click();
  await expect.poll(() => !!holdPrompt).toBe(true);
  await rec.snap(page, "composer-clearing");
  await holdPrompt!.fulfill({ status: 500, json: { detail: "The agent did not take the prompt." } });
  await expect(pane(page).locator(".input-error")).toBeVisible();
  await rec.snap(page, "composer-error");
  await prompt.fill("");
  warn = true;
  await page.reload();
  await connected(page);
  await openSession(page, "alpha");
  await expect(pane(page).locator(".context-warning")).toBeVisible();
  await rec.snap(page, "composer-context-warning");
  await pane(page).getByRole("button", { name: "Type in the terminal" }).click();
  await rec.snap(page, "composer-terminal-mode");
  await pane(page).getByRole("button", { name: "Input bar" }).click();
  warn = false;
  await page.unrouteAll({ behavior: "ignoreErrors" });

  const session = s.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((n) => n.startsWith("alpha"))!;
  s.upsertRecord(session, { human_input: "locked", human_input_notice: "For new requests, please talk to Paxton." });
  await expect(pane(page).getByLabel("Prompt for alpha")).toBeDisabled({ timeout: 15_000 });
  await rec.snap(page, "composer-locked");
  s.upsertRecord(session, { human_input: "guarded" });
  await expect(pane(page).getByRole("switch", { name: "Unlock input to alpha" })).toBeVisible({ timeout: 15_000 });
  await rec.snap(page, "composer-locked-guarded");
  await pane(page).getByRole("switch", { name: "Unlock input to alpha" }).click();
  await expect(pane(page).locator(".input-lock-notice")).toBeVisible();
  await rec.snap(page, "composer-unlocked");
  s.upsertRecord(session, { human_input: "open", human_input_notice: null });
  // Unlocking already enabled the prompt here; the notice goes only once the service says "open".
  await expect(pane(page).locator(".input-lock-notice")).toHaveCount(0, { timeout: 15_000 });
}

async function scenes(page: Page, s: Service, rec: Recorder, wide: boolean) {
  await openSession(page, "alpha");
  await expect(pane(page).locator(".xterm-rows")).toContainText("fake agent ready", { timeout: 30_000 });
  await rec.snap(page, "home");

  // A: navbar and connection selector.
  const switcher = page.locator(".switcher-current");
  await switcher.click();
  await expect(page.locator(".switcher-menu")).toBeVisible();
  await expect(page.locator(".switcher-menu .link-unreachable")).toBeVisible({ timeout: 15_000 });
  await rec.snap(page, "switcher-open");
  await page.keyboard.press("Tab");
  await rec.snap(page, "switcher-open-keyboard");
  await page.keyboard.press("Escape");
  await switcher.evaluate((el: HTMLElement) => el.blur());
  await rec.snap(page, "sel-switcher-closed", { clip: switcher });
  await page.keyboard.press("Shift");
  await switcher.focus();
  await rec.snap(page, "sel-switcher-focused", { clip: switcher });
  await switcher.evaluate((el: HTMLButtonElement) => { el.blur(); el.disabled = true; });
  await rec.snap(page, "sel-switcher-disabled", { clip: switcher, note: "disabled attribute forced by the harness" });
  await switcher.evaluate((el: HTMLButtonElement) => { el.disabled = false; });

  // C: panel1 sections and session lists.
  await sides(page, true, false);
  const sidebar = page.locator(".sidebar");
  await expect(sidebar.getByRole("navigation", { name: "Past sessions" })).toContainText("fix-login");
  await rec.snap(page, "panel1-open");
  await selection(page, rec, "history-cli", sidebar.getByRole("combobox", { name: "CLI" }));
  const folds = sidebar.locator(".fold-toggle");
  for (let i = 0; i < (await folds.count()); i++) await folds.nth(i).click();
  await rec.snap(page, "panel1-folded");
  await page.keyboard.press("Shift");
  await folds.first().focus();
  await rec.snap(page, "panel1-fold-focused");
  for (let i = 0; i < (await folds.count()); i++) await folds.nth(i).click();
  await sidebar.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button").first().click({ button: "right" });
  await sides(page, true, false);
  await expect(page.locator(".menu")).toBeVisible();
  await rec.snap(page, "menu-session-row");
  await page.keyboard.press("Escape");

  // C/G: panel4.
  await openSession(page, "alpha");
  await sides(page, false, true);
  const details = page.locator(".details");
  await expect(details.getByRole("button", { name: /^Files/ })).toBeVisible();
  await expect(details.locator(".file-row").first()).toBeVisible();
  await rec.snap(page, "panel4-open");
  const stop = details.getByRole("button", { name: "Stop session" });
  await stop.scrollIntoViewIfNeeded();
  await rec.snap(page, "panel4-bottom-actions");
  await stop.click();
  await details.getByRole("button", { name: "Stop alpha" }).scrollIntoViewIfNeeded();
  await rec.snap(page, "panel4-stop-confirm");
  await details.getByRole("button", { name: "Cancel" }).click();
  const detailFolds = details.locator(".fold-toggle");
  for (let i = 0; i < (await detailFolds.count()); i++) await detailFolds.nth(i).click();
  await rec.snap(page, "panel4-folded");
  for (let i = 0; i < (await detailFolds.count()); i++) await detailFolds.nth(i).click();

  // D: file buffer, tabs, terminal search.
  await details.getByRole("button", { name: /tool\.py/ }).click();
  await sides(page, false, false);
  const file = page.locator(".workbench:not([hidden]) .tab-pane[data-file-buffer]:not([hidden])");
  await expect(file.locator(".viewer-bar")).toBeVisible();
  await expect(file.locator(".viewer-text")).toContainText("agent");
  await rec.snap(page, "file-toolbar");
  await file.locator("[data-search-scope]").first().focus();
  await page.keyboard.press("Control+Shift+Slash");
  await file.getByRole("textbox", { name: /Search/ }).fill("agent");
  await expect(file.locator(".pane-search [role=status]")).toContainText("of");
  await rec.snap(page, "file-search");
  await page.keyboard.press("Escape");

  // Past session buffer, which also selects a past row.
  await sides(page, true, false);
  await page.getByRole("navigation", { name: "Past sessions" }).getByRole("button", { name: /fix-login/ }).click({ modifiers: ["Control"] });
  await sides(page, true, false);
  await rec.snap(page, "panel1-past-selected");
  await sides(page, false, true);
  await rec.snap(page, "panel4-past-session");
  await sides(page, false, false);
  await rec.snap(page, "past-session-buffer");

  // Status: opened from the selector.
  await switcher.click();
  await page.getByRole("menuitem", { name: "box status", exact: true }).click();
  const status = page.getByRole("region", { name: "Status", exact: true });
  await expect(status.getByRole("region", { name: "Signed in" })).toBeVisible();
  await expect(status.getByRole("region", { name: "Default models" }).getByRole("combobox").first()).toBeVisible();
  await expect(status.getByRole("region", { name: "Plugins" })).toBeVisible();
  await rec.snap(page, "status-top");
  await status.getByRole("region", { name: "Signed in" }).scrollIntoViewIfNeeded();
  await rec.snap(page, "status-clients");
  await status.getByRole("region", { name: "Plugins" }).locator(".plugin-entry").last().scrollIntoViewIfNeeded();
  await rec.snap(page, "status-plugins");
  const models = status.getByRole("region", { name: "Default models" }).getByRole("combobox");
  for (let i = 0; i < (await models.count()); i++) await selection(page, rec, `default-model-${i}`, models.nth(i));

  // The tab strip with several tabs.
  await status.evaluate((el) => el.scrollTo(0, 0));
  await rec.snap(page, "tabs-strip");
  const inactive = page.locator(".workbench:not([hidden]) .tab:not([data-active])").last();
  await inactive.hover();
  await rec.snap(page, "tabs-hover-inactive", { keepMouse: true });
  await page.keyboard.press("Shift");
  await inactive.locator(".tab-close").focus();
  await rec.snap(page, "tabs-close-focused");
  await inactive.locator(".tab-label").click({ button: "right" });
  await expect(page.locator(".menu")).toBeVisible();
  await rec.snap(page, "menu-tab");
  await page.keyboard.press("Escape");

  // B: two areas.
  await page.getByRole("tab", { name: "Status" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  await rec.snap(page, "areas-split");
  if (wide) {
    await sides(page, true, true);
    await rec.snap(page, "four-panels");
  }
  await page.getByRole("tab", { name: "Status" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the left area" }).click();

  // New session page.
  await sides(page, true, false);
  await page.getByRole("button", { name: "New session", exact: true }).click();
  await sides(page, false, false);
  const form = page.getByRole("region", { name: "New session", exact: true });
  await expect(form.getByLabel("Model")).toBeEnabled();
  await rec.snap(page, "new-session");
  await selection(page, rec, "new-session-harness", form.getByLabel("Harness"));
  await selection(page, rec, "new-session-model", form.getByLabel("Model"));
  await form.getByRole("button", { name: "Cancel" }).click();

  // Terminal search.
  await openSession(page, "alpha");
  await pane(page).getByRole("button", { name: "Search", exact: true }).click();
  await pane(page).getByRole("textbox", { name: "Search terminal" }).fill("fake");
  await expect(pane(page).locator(".pane-search [role=status]")).toContainText("of");
  await rec.snap(page, "terminal-search");
  await page.keyboard.press("Escape");

  // F: modals.
  await switcher.click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const connect = page.getByRole("dialog", { name: "Connect to a service" });
  await rec.snap(page, "modal-new-connection");
  await connect.getByLabel("Address").fill("http://build-box:9775");
  await rec.snap(page, "modal-new-connection-warning");
  await connect.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Settings" });
  await expect(settings.locator("dl.settings-version > div")).toHaveCount(2);
  await rec.snap(page, "modal-settings");
  await selection(page, rec, "settings-theme", settings.getByRole("combobox").nth(0));
  await selection(page, rec, "settings-theme-picker", settings.getByRole("combobox").nth(1));
  await selection(page, rec, "settings-renderer", settings.getByRole("combobox").nth(2));
  await settings.getByRole("button", { name: "Close" }).click();

  // The compact feature select, only below 600px.
  const compact = page.getByRole("combobox", { name: "Feature" });
  if (await compact.isVisible()) await selection(page, rec, "feature-compact", compact);

  // Memory.
  await feature(page, "Memory");
  const cli = page.locator(".memory-filters").getByRole("combobox", { name: "CLI" });
  await expect(cli).toBeVisible();
  // The sweep that indexes transcripts runs every 5 minutes, so this is the empty state.
  await expect(page.locator(".memory-search")).toContainText("No conversations recorded yet");
  await rec.snap(page, "memory");
  await selection(page, rec, "memory-cli", cli);
  await selection(page, rec, "memory-since", page.getByRole("combobox", { name: "Since" }));

  // Dialogues: info rows and the wizard.
  await feature(page, "Dialogues");
  await sides(page, true, false);
  await page.locator(".dialogue-row").first().click();
  await sides(page, false, true);
  await expect(page.locator(".dialogue-info .detail-row").first()).toBeVisible();
  await rec.snap(page, "panel4-dialogue-info");
  await sides(page, true, false);
  await page.getByRole("button", { name: "New dialogue", exact: true }).click();
  await sides(page, false, false);
  const wizard = page.getByRole("region", { name: "New dialogue" });
  const scenario = wizard.getByLabel("Scenario");
  await expect(scenario).toBeEnabled();
  await selection(page, rec, "dialogue-scenario", scenario);
  await scenario.click();
  await page.getByRole("listbox").getByRole("option").nth(1).click();
  await rec.snap(page, "dialogue-wizard");
  const agents = wizard.locator(".dialogue-agents").getByRole("combobox");
  await selection(page, rec, "dialogue-agent-a", agents.nth(0));
  await selection(page, rec, "dialogue-agent-b", agents.nth(1));

  // Relay: new project and the progress viewer.
  await feature(page, "Relay");
  await sides(page, true, false);
  await rec.snap(page, "relay-panel1");
  await page.locator(".sidebar").getByRole("button", { name: "New project", exact: true }).click();
  await sides(page, false, false);
  const creator = page.getByRole("region", { name: "New project", exact: true });
  await expect(creator.getByLabel("Paxton model")).toBeEnabled();
  await rec.snap(page, "relay-new-project");
  for (const label of ["Paxton tool", "Paxton model", "Fox tool", "Fox model"]) {
    await selection(page, rec, `relay-${label.toLowerCase().replace(" ", "-")}`, creator.getByLabel(label));
  }
  await sides(page, true, false);
  await page.locator(".sidebar").getByRole("button", { name: "pilot", exact: true }).click();
  await sides(page, false, false);
  await expect(page.getByText("New record direction", { exact: true })).toBeAttached();
  // Below 900px one area shows; the viewer opens in the other one.
  if (!wide) await page.keyboard.press("Control+Shift+Digit9");
  await expect(page.getByText("New record direction", { exact: true })).toBeVisible();
  await rec.snap(page, "relay-progress");
  await selection(page, rec, "relay-direction", page.getByRole("combobox", { name: "Direction" }));

  await feature(page, "Sessions");
  await composerScenes(page, s, rec);
}

for (const [v, viewport] of VIEWPORTS.entries()) {
  for (const [c, scheme] of SCHEMES.entries()) {
    const name = `${scheme}-${viewport.width}x${viewport.height}`;
    if (fixture && viewport.width !== 390) continue;
    test(name, async ({ browser }) => {
      // A fixed port and name: both show on screen.
      const s = new Service("box", 19300 + v * 2 + c + (fixtureName === "expressive" ? 10 : fixtureName === "outlined" ? 20 : 0));
      seed(s);
      // tmux's status line holds the host's name and today's date.
      s.tmux("set-option", "-g", "status", "off");
      try {
        await s.start();
        const storageState = await setup(browser, s);
        const rec = new Recorder(join(OUT, name));
        const options = { viewport, colorScheme: scheme, locale: "en-US", timezoneId: "UTC", storageState, actionTimeout: 20_000 };

        const context = await browser.newContext(options);
        const page = await context.newPage();
        await prepare(page);
        await page.goto(s.signedInUrl);
        await connected(page);
        if (fixture) await expect(page.locator("html")).toHaveAttribute("data-hook-selection", fixture.shared.hooks["selection-style"]);
        await scenes(page, s, rec, viewport.width >= 900);
        await context.close();

        // The tab strip again as a touch device draws it, with no hover.
        const touch = await browser.newContext({ ...options, hasTouch: true, isMobile: true });
        const phone = await touch.newPage();
        await prepare(phone);
        await phone.goto(s.signedInUrl);
        await connected(phone);
        if (fixture) await expect(phone.locator("html")).toHaveAttribute("data-hook-selection", fixture.shared.hooks["selection-style"]);
        const media = await phone.evaluate(() => ({ hoverNone: matchMedia("(hover: none)").matches, coarse: matchMedia("(pointer: coarse)").matches }));
        expect(media).toEqual({ hoverNone: true, coarse: true });
        await openSession(phone, "alpha");
        await feature(phone, "Sessions");
        await phone.locator(".switcher-current").click();
        await phone.getByRole("menuitem", { name: "box status", exact: true }).click();
        await phone.getByRole("tab", { name: /alpha/ }).first().click().catch(() => undefined);
        await expect(pane(phone).locator(".input-lock-composer, .input-lock-notice")).toHaveCount(0, { timeout: 15_000 });
        await expect(pane(phone).getByLabel("Prompt for alpha")).toBeEnabled({ timeout: 15_000 });
        await rec.snap(phone, "touch-tabs-inactive", { note: "hover:none and pointer:coarse" });
        const hit = await phone.evaluate(() =>
          [...document.querySelectorAll<HTMLElement>(".workbench:not([hidden]) .tab-close")].map((close) => {
            const r = close.getBoundingClientRect();
            const at = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            return { label: close.getAttribute("aria-label"), activeTab: !!close.closest(".tab[data-active]"), opacity: getComputedStyle(close).opacity, hitTestable: at === close, rect: [r.width, r.height] };
          }));
        await rec.snap(phone, "touch-composer");
        // Reproduce: a tap where the invisible close of an inactive tab is.
        const victim = hit.find((h) => !h.activeTab && h.hitTestable);
        let tapClosed: boolean | null = null;
        if (victim) {
          const close = phone.locator(`.workbench:not([hidden]) .tab-close[aria-label="${victim.label}"]`);
          const box = (await close.boundingBox())!;
          await phone.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
          await phone.waitForTimeout(300);
          tapClosed = (await close.count()) === 0;
        }
        await touch.close();
        rec.finish({ name, viewport, scheme, browser: browser.version(), tabClose: { hit, tapped: victim?.label ?? null, tapClosed } });
      } finally {
        await s.dispose();
      }
    });
  }
}
