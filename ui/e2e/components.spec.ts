// Shared components in a real browser. Each "Stands in for" names checks that stop at an earlier,
// unrelated failure before they reach the same behaviour.
import { expect, test, type Locator, type Page } from "@playwright/test";
import { existsSync, mkdirSync, readFileSync, utimesSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";
import { expectValue, pick as choose } from "./select";

const services: Service[] = [];

test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
});

async function service(name: string, prepare: (s: Service) => void = () => {}) {
  const s = new Service(name);
  services.push(s);
  prepare(s);
  return s.start();
}

async function open(page: Page, prepare?: (s: Service) => void) {
  const s = await service("box", prepare);
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
  return s;
}

const inputBarOn = (s: Service) => {
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ input: { enabled: true } }));
};

const features = (page: Page) => page.getByRole("navigation", { name: "Features" });
const trigger = (page: Page) => page.locator(".switcher-current");
const item = (page: Page, name: string | RegExp) => page.getByRole("menu").getByRole("menuitem", { name });
const pick = (page: Page, name: RegExp) => page.getByRole("menu").getByRole("menuitemradio", { name });
const press = (page: Page, key: string) => page.keyboard.press(key);

// Stands in for the connection menu use in e2e/header.spec.ts:60 and :147 (tablet and phone),
// e2e/resize.spec.ts:40 (twoAreas) and e2e/views.spec.ts:384.
test("the connection menu takes the focus, moves by arrows, Home and End, and gives it back when closed by keyboard", async ({ page }) => {
  await open(page);
  // A second saved service, which nothing answers on.
  await page.evaluate(() => {
    const saved = JSON.parse(localStorage.getItem("agentop.connections")!);
    saved.push({ id: "dead", label: "127.0.0.1:1", alias: "offline", url: "http://127.0.0.1:1", token: "" });
    localStorage.setItem("agentop.connections", JSON.stringify(saved));
  });
  await page.reload();
  await expect(page.locator(".link-connected").first()).toBeVisible();
  const menu = page.getByRole("menu", { name: "Services" });
  const checked = pick(page, /^box/);
  const order = [checked, item(page, "box status"), pick(page, /^offline/), item(page, "offline status"), item(page, "Connect to a service")];

  await trigger(page).click();
  await expect(checked).toBeFocused();
  await expect(checked).toHaveAttribute("aria-checked", "true");
  await expect(menu.locator('[role^="menuitem"]')).toHaveCount(order.length);
  for (const [key, at] of [["ArrowDown", 1], ["ArrowDown", 2], ["ArrowDown", 3], ["ArrowDown", 4], ["ArrowDown", 0], ["ArrowUp", 4], ["Home", 0], ["End", 4], ["ArrowUp", 3]] as const) {
    await press(page, key);
    await expect(order[at], `${key} to item ${at}`).toBeFocused();
  }
  await press(page, "Escape");
  await expect(menu).toHaveCount(0);
  await expect(trigger(page)).toBeFocused();

  // Tab closes and goes on from the trigger; Shift+Tab goes back from it.
  await press(page, "Enter");
  await expect(checked).toBeFocused();
  await press(page, "Tab");
  await expect(menu).toHaveCount(0);
  await expect(features(page).getByRole("button").first()).toBeFocused();
  await trigger(page).click();
  await press(page, "Shift+Tab");
  await expect(menu).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Toggle left panel", exact: true })).toBeFocused();

  // The key opens it from anywhere, and closing it by the key lands on the trigger.
  await features(page).getByRole("button").first().focus();
  await press(page, "Control+Shift+Digit2");
  await expect(checked).toBeFocused();
  await expect(checked).toHaveCSS("outline-style", "solid");
  await press(page, "Control+Shift+Digit2");
  await expect(menu).toHaveCount(0);
  await expect(trigger(page)).toBeFocused();

  // A press outside closes it and leaves the focus alone, as does closing it by the trigger.
  await features(page).getByRole("button").first().focus();
  await press(page, "Control+Shift+Digit2");
  await expect(checked).toBeFocused();
  await page.mouse.click(700, 500);
  await expect(menu).toHaveCount(0);
  await expect(trigger(page)).not.toBeFocused();

  // Enter and Space activate, and the focus comes back to the trigger.
  await trigger(page).focus();
  await press(page, "Enter");
  await press(page, "ArrowDown");
  await press(page, "Enter");
  await expect(page.getByRole("tab", { name: "Status" })).toHaveAttribute("aria-selected", "true");
  await expect(menu).toHaveCount(0);
  await expect(trigger(page)).toBeFocused();
  await press(page, "Enter");
  await press(page, "End");
  await press(page, "Space");
  const dialog = page.getByRole("dialog", { name: "Connect to a service" });
  await expect(dialog).toBeVisible();
  await press(page, "Escape");
  // Gone from the page, not only closed: its close event also shuts the menu.
  await expect(page.locator("dialog")).toHaveCount(0);
  await expect(trigger(page)).toBeFocused();
  await press(page, "Enter");
  await expect(checked).toBeFocused();
  await press(page, "ArrowDown");
  await press(page, "ArrowDown");
  await expect(pick(page, /^offline/)).toBeFocused();
  await press(page, "Space");
  await expect(trigger(page)).toContainText("offline");

  // Opening goes to the checked item wherever it is.
  await press(page, "Control+Shift+Digit2");
  await expect(pick(page, /^offline/)).toBeFocused();
});

// Stands in for the context menu use in e2e/tabs.spec.ts:61 ("Open in the right area") and :151
// ("Move to the left area"), e2e/resize.spec.ts:40 and e2e/header.spec.ts:60 and :147 ("Move to the right area").
test("the session and tab context menus move by the same keys, keep the focus while open, and give it back", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const row = page.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button", { name: /demo/ });
  const menu = page.getByRole("menu");

  await row.click({ button: "right" });
  await expect(menu.getByRole("menuitem")).toHaveText(["Open", "Open in new tab", "Open in the right area"]);
  await expect(menu.getByRole("menuitem").nth(0)).toBeFocused();
  for (const [key, at] of [["ArrowDown", 1], ["ArrowDown", 2], ["ArrowDown", 0], ["ArrowUp", 2], ["Home", 0], ["End", 2], ["ArrowUp", 1]] as const) {
    await press(page, key);
    await expect(menu.getByRole("menuitem").nth(at), `${key} to item ${at}`).toBeFocused();
  }
  // The session changes under the open menu.
  const session = s.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((name) => name.startsWith("demo"))!;
  s.upsertRecord(session, { description: "changed meanwhile" });
  await expect(row).toHaveAttribute("title", "changed meanwhile", { timeout: 15_000 });
  await expect(menu.getByRole("menuitem").nth(1)).toBeFocused();
  await press(page, "Escape");
  await expect(menu).toHaveCount(0);
  await expect(row).toBeFocused();

  await row.click({ button: "right" });
  await press(page, "Tab");
  await expect(menu).toHaveCount(0);
  await expect(row).not.toBeFocused();
  expect(await page.evaluate(() => document.activeElement !== document.body)).toBe(true);

  await row.click({ button: "right" });
  await page.mouse.click(700, 500);
  await expect(menu).toHaveCount(0);
  await expect(row).not.toBeFocused();

  // Space activates.
  await row.click({ button: "right" });
  await press(page, "End");
  await press(page, "Space");
  const right = page.getByRole("region", { name: "Right area" });
  await expect(right.getByRole("tab", { name: "demo" })).toBeVisible();

  const tab = right.getByRole("tab", { name: "demo" });
  await tab.click({ button: "right" });
  await expect(item(page, /^Close$/)).toBeFocused();
  await press(page, "End");
  await expect(item(page, "Move to the left area")).toBeFocused();
  await press(page, "ArrowDown");
  await expect(item(page, /^Close$/)).toBeFocused();
  await press(page, "Escape");
  await expect(tab).toBeFocused();
  await tab.click({ button: "right" });
  await press(page, "ArrowDown");
  await press(page, "Enter");
  await expect(right).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Left area" }).getByRole("tab", { name: "demo" })).toBeVisible();
});

/** A past session and a finished dialogue, as their owners write them. */
function seedRecords(s: Service) {
  const now = Date.now() / 1000;
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/sessions.json"), JSON.stringify({
    sessions: { "fix-login-1": { managed: true, tool: "claude", agent_session_id: "aaa", display_name: "fix-login", description: "Login bug", cwd: join(s.root, "project"), created_at: now - 7800, ended_at: now - 7200 } },
  }));
  const folder = join(s.root, ".claude/projects/-project");
  mkdirSync(folder, { recursive: true });
  writeFileSync(join(folder, "aaa.jsonl"), "{}\n");
  utimesSync(join(folder, "aaa.jsonl"), now - 7200, now - 7200);

  const dialogue = join(s.root, "state/projects/debate_topic_abcde123");
  mkdirSync(join(dialogue, ".project"), { recursive: true });
  writeFileSync(join(dialogue, ".project/project.json"), JSON.stringify({ owner: "dialogue", created_at: 0 }));
  writeFileSync(join(dialogue, "meta.json"), JSON.stringify({ id: "abcde123", session_a: "diaabcdea-1", session_b: "diaabcdeb-1", agent_a: "claude", agent_b: "codex", max_turns: 10, start_time: "2026-11-01T00:00:00+00:00", status: "completed", scenario_name: "debate", brief_name: "topic" }));
  writeFileSync(join(dialogue, "brief.md"), "Decide the plan.");
  writeFileSync(join(dialogue, "scenario.toml"), 'name = "debate"\n[role_a]\nname = "Pro"\nprompt = "x"\n[role_b]\nname = "Con"\nprompt = "y"\n');
  writeFileSync(join(dialogue, "turns.jsonl"), JSON.stringify({ turn: 1, side: "a", name: "Pro", status: "complete", body: "Agreed.", at: "2026-11-01T00:01:00+00:00" }) + "\n");
}

/** What a key-value row computes to, apart from the widths its container gives it. */
const rowStyle = (row: Locator) =>
  row.evaluate((element) => {
    const sized = /width|height|inline-size|block-size|origin|^grid-template/;
    const of = (node: Element) => {
      const style = getComputedStyle(node);
      return Object.fromEntries([...style].filter((name) => !name.startsWith("--") && !sized.test(name)).map((name) => [name, style.getPropertyValue(name)]));
    };
    return {
      row: of(element),
      term: of(element.querySelector("dt")!),
      value: of(element.querySelector("dd")!),
      label: getComputedStyle(element).gridTemplateColumns.split(" ")[0],
    };
  });

// Stands in for the right panel's rows in e2e/views.spec.ts:101 (past session and transcript),
// and the Status facts of e2e/views.spec.ts:384, :461 and :520.
test("Status, the right panel and a past session draw one key-value row, and a dialogue keeps its wider labels", async ({ page }) => {
  const s = await open(page, seedRecords);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const details = page.locator(".details");
  const rows = (root: Locator, label: string) => root.locator(".detail-row").filter({ has: page.locator("dt", { hasText: new RegExp(`^${label}$`) }) });
  await expect(rows(details, "Tool").locator("dd")).toHaveText("claude");
  const panel = await rowStyle(rows(details, "Tool"));
  expect(panel.label).toBe("84px");
  await expect(rows(details, "Attach").locator("button.copyable")).toHaveAttribute("title", "Copy");

  await trigger(page).click();
  await item(page, "box status").click();
  const status = page.getByRole("region", { name: "Status", exact: true });
  await expect(status.locator("dl.service-facts > .detail-row > dt")).toContainText(["Address", "Connection", "Version", "Running for", "tmux"]);
  await expect(rows(status, "Address").locator("dd")).toHaveText(s.url);
  await expect(rows(status, "Connection").locator("dd")).toHaveText("This computer");
  expect(await rowStyle(rows(status, "Address"))).toEqual(panel);

  await page.getByRole("navigation", { name: "Past sessions" }).getByRole("button", { name: /fix-login/ }).click();
  await expect(rows(details, "Description").locator("dd")).toHaveText("Login bug");
  await expect(rows(details, "Session ID").locator("button.copyable")).toHaveText("aaa");
  await expect(rows(details, "Prompts").locator("dd")).toHaveText("0");
  await expect(rows(details, "Size").locator("dd")).toHaveText("3 B in 1 file");
  await expect(details).toContainText("Not recorded by claude.");
  expect(await rowStyle(rows(details, "Tool"))).toEqual(panel);

  await features(page).getByRole("button", { name: "Dialogues" }).click();
  await page.locator(".sidebar").getByRole("button", { name: /Decide the plan/ }).click();
  await expect(rows(details, "Scenario").locator("dd")).toHaveText("debate");
  const dialogue = await rowStyle(rows(details, "Scenario"));
  expect(dialogue.label).toBe("96px");
  // Only the label column and the wrapping of its names differ.
  expect(dialogue.term["overflow-wrap"]).toBe("anywhere");
  expect({ ...dialogue, label: panel.label, term: { ...dialogue.term, "overflow-wrap": panel.term["overflow-wrap"] } }).toEqual(panel);
});

// Stands in for "each section folds by its title, and stays folded after a reload" in e2e/views.spec.ts:101.
test("a section folds by its title without losing its body, badge or actions, and stays folded after a reload", async ({ page }) => {
  const s = await open(page, seedRecords);
  const past = page.getByRole("region", { name: "Past sessions" });
  const title = past.getByRole("button", { name: /^Past sessions/ });
  const rows = past.locator(".session-name");
  await expect(rows).toHaveText(["fix-login"]);
  const name = await title.textContent();
  await title.click();
  await expect(title).toHaveAttribute("aria-expanded", "false");
  await expect(rows).toBeHidden();
  await expect(rows).toHaveCount(1);
  await expect(title).toHaveText(name!);
  await page.reload();
  await expect(title).toHaveAttribute("aria-expanded", "false");
  await expect(rows).toBeHidden();
  await title.click();
  await expect(rows).toBeVisible();

  const active = page.getByRole("region", { name: "Active sessions" });
  await expect(active.getByRole("button", { name: /^Active sessions\s*0\/20$/ })).toBeVisible();
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const files = page.getByRole("region", { name: "Files", exact: true });
  const reload = files.getByRole("button", { name: "Reload files", exact: true });
  await expect(reload).toBeVisible();
  expect(await reload.evaluate((button) => button.parentElement!.closest("button"))).toBeNull();
  await files.getByRole("button", { name: "Files", exact: true }).click();
  await expect(files.locator(".section-body")).toBeHidden();
  await expect(reload).toBeVisible();
});

// Stands in for e2e/views.spec.ts:384, which stops at its retired /api/v2 request list.
test("Status default models persist on their own service and are shared with Start", async ({ page }) => {
  const box = await open(page);
  const other = await service("other");
  const settings = (s: Service) => join(s.root, "state/state/start.json");
  const saved = (s: Service) => (existsSync(settings(s)) ? JSON.parse(readFileSync(settings(s), "utf8")).default_models : null);
  const requests: { origin: string; method: string }[] = [];
  page.on("request", (request) => {
    const { origin, pathname } = new URL(request.url());
    if (pathname === "/api/v3/conn/default_models") requests.push({ origin, method: request.method() });
  });
  const defaults = page.getByRole("region", { name: "Status", exact: true }).getByRole("region", { name: "Default models" });
  const claude = defaults.getByLabel("claude default model");
  const openStatus = async (name: string) => {
    await trigger(page).click();
    await item(page, `${name} status`).click();
    await expect(defaults.getByRole("heading")).toHaveText(`Default models on ${name}`);
  };

  await openStatus("box");
  await choose(claude, "claude-opus-5-5");
  await expect.poll(() => saved(box)).toMatchObject({ claude: "claude-opus-5-5" });
  expect(saved(other)).toBeNull();

  await trigger(page).click();
  await item(page, "Connect to a service").click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(other.connectInfo);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(trigger(page)).toContainText("other");
  await expect(page.locator(".link-connected")).toBeVisible();

  const sinceSwitch = requests.length;
  await openStatus("other");
  await expectValue(claude, "");
  await choose(claude, "claude-haiku-5-5");
  await expect.poll(() => saved(other)).toMatchObject({ claude: "claude-haiku-5-5" });
  expect(saved(box)).toMatchObject({ claude: "claude-opus-5-5" });
  expect(requests.slice(sinceSwitch).map((request) => request.method)).toEqual(expect.arrayContaining(["GET", "POST"]));
  expect(requests.slice(sinceSwitch).every((request) => request.origin === other.url)).toBe(true);

  await openStatus("box");
  await expectValue(claude, "claude-opus-5-5");
  await page.reload();
  await expect(page.locator(".link-connected")).toBeVisible();
  await openStatus("box");
  await expectValue(claude, "claude-opus-5-5");

  await page.locator(".sidebar").getByRole("button", { name: "New session", exact: true }).click();
  const form = page.getByRole("region", { name: "New session", exact: true });
  await choose(form.getByLabel("Harness"), "claude");
  await expectValue(form.getByLabel("Model"), "claude-opus-5-5");
});

// Stands in for e2e/views.spec.ts:461 and :520, which mock the retired /api/v2/plugins.
test("Status lists the service's plugins and switches them, and says when there are none", async ({ page }) => {
  const plugin = (id: string, name: string, state: string, error: string | null = null, ui: string[] = []) => ({
    id, name, state, error, params: { version: "0.1.0", description: `The ${id} plugin`, ui },
  });
  let plugins = [
    plugin("attention", "Waiting for input", "disabled"),
    plugin("broken", "broken", "failed", "RuntimeError: boom"),
    plugin("future", "future", "incompatible", "Written for plugin API 2. Update this service."),
    plugin("screens", "screens", "enabled", null, ["feature"]),
  ];
  const switched: string[] = [];
  await page.route("**/api/v3/plugin/list", (route) => route.fulfill({ json: plugins }));
  await page.route(/\/api\/v3\/plugin\/[^/]+\/(enable|disable)$/, (route) => {
    const [id, action] = route.request().url().split("/").slice(-2);
    switched.push(`${action} ${id}`);
    plugins = plugins.map((p) => (p.id === id ? { ...p, state: action === "enable" ? "enabled" : "disabled", error: null } : p));
    return route.fulfill({ json: plugins.find((p) => p.id === id) });
  });
  await open(page);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(page.getByRole("dialog")).not.toContainText("Plugins");
  await page.getByRole("dialog").getByRole("button", { name: "Close" }).click();
  await trigger(page).click();
  await item(page, "box status").click();
  const section = page.getByRole("region", { name: "Status", exact: true }).getByRole("region", { name: "Plugins" });
  await expect(section.getByRole("heading")).toHaveText("Plugins on box");

  const entry = (text: string) => section.getByRole("listitem").filter({ hasText: text });
  const attention = entry("Waiting for input");
  await expect(attention).toContainText("The attention plugin");
  await attention.getByRole("switch").click();
  await expect(attention.getByRole("switch")).toBeChecked();
  expect(switched).toEqual(["enable attention"]);

  const broken = entry("RuntimeError: boom");
  await expect(broken).toContainText("Restart the service to try loading it again.");
  await expect(broken.getByRole("switch")).toBeDisabled();
  await broken.getByRole("button", { name: "Turn it off" }).click();
  await expect(entry("broken").getByRole("switch")).toBeEnabled();

  await expect(entry("future")).toContainText("Incompatible");
  await expect(entry("future").getByRole("switch")).toBeDisabled();
  await expect(entry("screens")).toContainText("Not available in this app");

  plugins = [];
  await page.reload();
  await expect(page.getByText("This service has no plugins.")).toBeVisible();
});

async function composer(page: Page) {
  const s = await open(page, inputBarOn);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const prompt = page.getByLabel("Prompt for demo");
  const screen = page.getByTestId("terminal").locator(".xterm-rows");
  await expect(screen).toContainText("fake agent ready", { timeout: 15_000 });
  await expect(page.getByRole("button", { name: "Reception" })).toHaveAttribute("aria-pressed", "true");
  const sent: { text: string; clear: boolean; check: string | null }[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/prompt")) sent.push(request.postDataJSON());
  });
  return { s, prompt, screen, sent };
}

// New: no existing check covers these.
test("the composer leaves an IME's Enter to the composition, then sends; Ctrl+Enter sends; empty is Enter", async ({ page }) => {
  const { prompt, screen, sent } = await composer(page);
  await page.getByRole("button", { name: "Reception" }).click();
  await expect(page.getByRole("button", { name: "Reception" })).toHaveAttribute("aria-pressed", "false");

  await prompt.click();
  await prompt.evaluate((box) => {
    box.addEventListener("keydown", (event) => {
      const key = event as KeyboardEvent;
      if (key.key === "Enter") (box as HTMLElement).dataset.composing = String(key.isComposing || key.keyCode === 229);
    });
  });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Input.imeSetComposition", { text: "nihon", selectionStart: 5, selectionEnd: 5 });
  await expect(prompt).toHaveValue("nihon");
  await press(page, "Enter");
  await expect(prompt).toHaveAttribute("data-composing", "true");
  await page.waitForTimeout(300);
  expect(sent).toEqual([]);
  await cdp.send("Input.insertText", { text: "日本" });
  await expect(prompt).toHaveValue(/日本/);
  await prompt.fill("日本");
  await press(page, "Enter");
  await expect(screen).toContainText("got: 日本");
  await expect(prompt).toHaveValue("");

  await prompt.fill("by control");
  await press(page, "Control+Enter");
  await expect(screen).toContainText("got: by control");

  await expect(prompt).toHaveValue("");
  await page.getByRole("button", { name: "Press Enter" }).click();
  await expect.poll(() => sent.map((s) => s.text)).toEqual(["日本", "by control", ""]);
  for (const name of [/stop/i, /abort/i, /attach/i]) await expect(page.locator(".input-bar").getByRole("button", { name })).toHaveCount(0);
});

// New: Send now, Keep editing and the busy state have no existing browser check.
test("reception can be skipped or backed out of, and the keys wait while a prompt is on its way", async ({ page }) => {
  const { prompt, screen, sent } = await composer(page);
  let answer = () => {};
  await page.route("**/plugin/input/sessions/*/check", async (route) => {
    await new Promise<void>((resolve) => (answer = resolve));
    await route.fulfill({ json: { id: "c1", verdict: "clear", reason: "New work.", by: "test" } });
  });
  const send = page.locator(".input-send");

  await prompt.fill("first prompt");
  await press(page, "Enter");
  await expect(page.getByText("Checking it against the current work…")).toBeVisible();
  await expect(prompt).not.toBeEditable();
  await expect(send).toBeDisabled();
  await page.getByRole("button", { name: "Send now" }).click();
  await expect(screen).toContainText("got: first prompt");
  answer();
  await expect(page.getByText("This looks like new work")).toHaveCount(0);

  await prompt.fill("second prompt");
  await press(page, "Enter");
  await expect(page.getByText("Checking it against the current work…")).toBeVisible();
  answer();
  await expect(page.getByRole("button", { name: "Clear context & send" })).toBeFocused();
  await page.getByRole("button", { name: "Keep editing" }).click();
  await expect(prompt).toBeFocused();
  await expect(prompt).toHaveValue("second prompt");
  expect(sent.map((s) => s.text)).toEqual(["first prompt"]);

  let deliver = () => {};
  await page.route("**/plugin/input/sessions/*/prompt", async (route) => {
    await new Promise<void>((resolve) => (deliver = resolve));
    await route.continue();
  });
  await page.getByRole("button", { name: "Reception" }).click();
  await expect(page.getByRole("button", { name: "Reception" })).toHaveAttribute("aria-pressed", "false");
  await prompt.fill("third prompt");
  await press(page, "Enter");
  await expect(send).toBeDisabled();
  await expect(page.getByRole("button", { name: "Up arrow" })).toBeDisabled();
  await press(page, "Enter");
  deliver();
  await expect(send).toBeEnabled();
  await expect(screen).toContainText("got: third prompt");
  expect(sent.map((s) => s.text)).toEqual(["first prompt", "third prompt"]);
});

// New: no existing check covers the saved-draft guard in a browser.
test("a saved draft, and then the input bar itself, keep programmatic input out of the terminal", async ({ page }) => {
  const { prompt, screen } = await composer(page);
  const type = (text: string) =>
    page.evaluate(async (text) => {
      const host = window.agentop.getHosts().find((host) => host.connected)!;
      const target = window.agentop.getSession(host.id, "demo")!;
      return window.agentop.terminal.sendText(target, text, { submit: true }).then((receipt) => receipt.status, (error: Error) => error.message);
    }, text);

  await prompt.fill("half written");
  expect(await type("from the api")).toBe("Input bar has a saved draft");
  await prompt.fill("");
  expect(await type("from the api")).toBe("Terminal input is owned by a UI plugin");
  await page.getByRole("button", { name: "Type in the terminal" }).click();
  await expect(prompt).toHaveCount(0);
  await expect.poll(() => type("from the api")).toBe("accepted");
  await expect(screen).toContainText("got: from the api");
  await expect(screen).not.toContainText("half written");
});

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true });

  // New: no existing check covers the touch composer.
  test("Enter is a new line in the composer, and the send button sends", async ({ page }) => {
    const { prompt, screen, sent } = await composer(page);
    expect(await page.evaluate(() => matchMedia("(pointer: coarse)").matches)).toBe(true);
    await page.getByRole("button", { name: "Reception" }).tap();
    await expect(prompt).toHaveAttribute("enterkeyhint", "enter");
    await prompt.tap();
    await page.keyboard.type("one");
    await press(page, "Enter");
    await page.keyboard.type("two");
    await expect(prompt).toHaveValue("one\ntwo");
    expect(sent).toEqual([]);
    await page.getByRole("button", { name: "Send", exact: true }).tap();
    await expect(screen).toContainText("got: one");
    await expect(prompt).toHaveValue("");
    expect(sent.map((s) => s.text)).toEqual(["one\ntwo"]);
  });
});
