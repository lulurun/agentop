import { expect, test, type Page } from "@playwright/test";
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

test.use({ actionTimeout: 15_000 });

const services: Service[] = [];
test.beforeEach(({ page }) => page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom")));
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });

async function serve(name: string, plugins: Record<string, boolean> = { input: false }, change?: (s: Service) => void) {
  const s = new Service(name);
  services.push(s);
  change?.(s);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify(Object.fromEntries(Object.entries(plugins).map(([id, enabled]) => [id, { enabled }]))));
  return s.start();
}

async function visit(page: Page, s: Service) {
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
}

/** What the page sends into terminals: only typed bytes are binary frames. */
function watchTyping(page: Page) {
  const sent: string[] = [];
  page.on("websocket", (socket) => {
    if (!socket.url().includes("/terminal")) return;
    socket.on("framesent", ({ payload }) => { if (typeof payload !== "string") sent.push(payload.toString("latin1")); });
  });
  return sent;
}

const palette = (page: Page) => page.getByRole("dialog", { name: "Command palette" });
const field = (page: Page) => palette(page).getByRole("combobox");
const chosen = (page: Page) => palette(page).locator("[aria-selected=true]");
const terminal = (page: Page) => page.locator(".tab-pane:not([hidden]) .xterm-helper-textarea").first();
const screen = (page: Page) => page.locator(".tab-pane:not([hidden]) [data-testid=terminal] .xterm-rows").first();
const session = (s: Service, name: string) => s.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((n) => n.startsWith(name));

async function connect(page: Page, s: Service) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(s.connectInfo);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(page.locator(".switcher-current")).toContainText(s.name);
}

test("its key opens it from a terminal and sends nothing there, whatever is typed, and gives the terminal back", async ({ page }) => {
  const s = await serve("keys", { input: false }, (service) => service.recordingAgents());
  const sent = watchTyping(page);
  await visit(page, s);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "agent" });
  await terminal(page).focus();
  await page.waitForTimeout(500);
  sent.length = 0;

  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("agent");
  await expect(field(page)).toHaveValue("agent");
  for (const key of ["ArrowDown", "End", "Home", "Control+C", "Tab", "Shift+Tab", "Escape"]) await page.keyboard.press(key);
  await expect(palette(page)).toHaveCount(0);
  await expect(terminal(page)).toBeFocused();

  // Held down as it closes, a key types nowhere until it is let go; so does the Enter which chose something.
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.down("Escape");
  await page.keyboard.down("Escape");
  await page.keyboard.down("Escape");
  await page.keyboard.up("Escape");
  await expect(terminal(page)).toBeFocused();
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("agent");
  await page.keyboard.down("Enter");
  await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(palette(page)).toHaveCount(0);
  await expect(terminal(page)).toBeFocused();
  await page.waitForTimeout(300);
  expect(sent).toEqual([]);
  expect(readdirSync(s.root).filter((f) => /^terminal-.*jsonl$/.test(f)).map((f) => readFileSync(join(s.root, f), "utf8")).join("")).toBe("");

  // Its neighbours are the terminal's as before.
  await page.keyboard.press("Control+O");
  await page.keyboard.type("x");
  await expect.poll(() => sent.join("")).toBe("\x0fx");
});

test("the button opens it with the terminal's focus kept for later, and a half-written prompt keeps its selection", async ({ page }) => {
  const s = await serve("bar", { input: true });
  await visit(page, s);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "agent" });
  const prompt = page.getByLabel("Prompt for agent");
  await prompt.fill("half a prompt");
  await prompt.evaluate((e: HTMLTextAreaElement) => e.setSelectionRange(2, 6, "backward"));
  await page.getByRole("button", { name: "Command palette" }).click();
  await expect(field(page)).toBeFocused();
  await page.keyboard.type("words for the palette");
  await palette(page).getByRole("button", { name: "Close" }).click();
  await expect(prompt).toBeFocused();
  await expect(prompt).toHaveValue("half a prompt");
  expect(await prompt.evaluate((e: HTMLTextAreaElement) => [e.selectionStart, e.selectionEnd, e.selectionDirection])).toEqual([2, 6, "backward"]);
});

test("a stop asks as its button does: Enter twice stops nothing, and the answer does", async ({ page }, info) => {
  const s = await serve("stops");
  await visit(page, s);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "agent" });
  await terminal(page).focus();
  const stops: string[] = [];
  page.on("request", (r) => { if (r.method() === "POST" && /\/stop$/.test(r.url())) stops.push(r.url()); });
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("stop agent");
  await expect(chosen(page)).toContainText("Stop agent");
  await page.keyboard.press("Enter");
  await expect(palette(page)).toContainText("Stop agent? Anything typed in its input is cleared");
  await expect(palette(page).getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.screenshot({ path: info.outputPath("ask.png") });
  await page.keyboard.press("Enter");
  await expect(field(page)).toBeFocused();
  await expect(chosen(page)).toContainText("Stop agent");
  expect(stops).toEqual([]);
  expect(session(s, "agent")).toBeTruthy();

  await page.keyboard.press("Enter");
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await expect(palette(page)).toHaveCount(0);
  await expect.poll(() => stops.length).toBe(1);
});

test("same names on two services are told apart, and choosing one lands on it, ready to type", async ({ page }, info) => {
  test.setTimeout(90_000);
  const [here, there] = await Promise.all([serve("here"), serve("there")]);
  await visit(page, here);
  await startSessionFromForm(page, { cwd: join(here.root, "project"), name: "twin" });
  await connect(page, there);
  await startSessionFromForm(page, { cwd: join(there.root, "project"), name: "twin" });
  const history: string[] = [];
  page.on("request", (r) => { if (/past_|history/.test(r.url())) history.push(r.url()); });
  await page.waitForTimeout(1500);
  history.length = 0;

  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("twin");
  const rows = palette(page).getByRole("option", { name: /^twin / });
  await expect(rows).toHaveCount(2);
  await expect(rows.filter({ hasText: "on here" })).toHaveCount(1);
  await expect(rows.filter({ hasText: "on there" })).toHaveCount(1);
  await page.screenshot({ path: info.outputPath("two-services.png") });
  await page.waitForTimeout(500);
  expect(history).toEqual([]);

  await page.keyboard.type(" on here");
  await expect(chosen(page)).toContainText("on here");
  await page.keyboard.press("Enter");
  await expect(page.locator(".switcher-current")).toContainText("here");
  await expect(terminal(page)).toBeFocused({ timeout: 10_000 });
  await page.keyboard.type("typed here\n");
  await expect(screen(page)).toContainText("got: typed here");
  expect(there.tmux("capture-pane", "-p", "-t", `=${session(there, "twin")}:`)).not.toContain("typed here");

  // One that goes away stays listed, marked, with nothing to do on it.
  await there.stop();
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("twin there");
  await expect(palette(page).getByRole("option", { name: /^twin .*on there.*service (reconnecting|can't be reached)/ })).toHaveCount(1, { timeout: 30_000 });
  await expect(palette(page).getByRole("option", { name: /^(Stop|Close) .*on there/ })).toHaveCount(0);
});

test("a Relay project and its Worker open from Sessions, in their own feature", async ({ page }) => {
  test.setTimeout(150_000);
  const s = await serve("relay", { relay: true, input: false });
  const made = JSON.parse(s.cli(["relay", "create", "site", "--paxton-tool", "codex", "--fox-tool", "claude", "--json"]));
  const plan = join(s.root, "plan.json");
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: "Paint it", milestones: [{ title: "One", actions: [{ title: "Paint", goal: "Do it", acceptance: ["Done"] }] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Approved", "--json"], made.paxton_session);
  const state = () => JSON.parse(readFileSync(join(s.root, "state/projects/site/.project/relay.json"), "utf8"));
  await expect.poll(() => state().roles.fox?.ready, { timeout: 40_000 }).toBe(true);
  s.cli(["relay", "fox", "execute", "M1A1", "--brief", "Do it", "--tool", "claude", "--model", "haiku", "--json"], state().roles.fox.session);
  await expect.poll(() => state().workers.W1?.launch, { timeout: 40_000 }).toBe("started");
  await visit(page, s);

  // Its session is known, the project's feature is not: only the choice asks.
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("w1");
  await expect(chosen(page)).toContainText("Session · in site");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("tab", { name: "W1", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true })).toHaveAttribute("aria-current", /.+/);

  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("sessions");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("tab", { name: "W1", exact: true })).toBeHidden();
  await page.keyboard.press("Control+Shift+O");
  await page.keyboard.type("site");
  await expect(chosen(page)).toContainText("Relay project");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("tab", { name: "W1", exact: true })).toBeVisible();
});

test("the text an input method composes is searched, and the Enter ending it chooses nothing", async ({ page }) => {
  const s = await serve("ime");
  await visit(page, s);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "agent" });
  s.upsertRecord(session(s, "agent")!, { description: "設計レビュー" });
  await expect(page.locator(".session-row")).toContainText("設計レビュー");
  await page.keyboard.press("Control+Shift+O");
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Input.imeSetComposition", { text: "せっけい", selectionStart: 4, selectionEnd: 4 });
  await cdp.send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Process", code: "Enter", windowsVirtualKeyCode: 229 });
  await expect(palette(page)).toBeVisible();
  await cdp.send("Input.insertText", { text: "設計" });
  await expect(field(page)).toHaveValue("設計");
  await expect(chosen(page)).toContainText("agent");
  await expect(palette(page)).toBeVisible();
});

test("at phone width, in light and dark, it fits and is worked by touch", async ({ page }, info) => {
  const s = await serve("phone", { input: true, relay: true, dialogue: true });
  await page.setViewportSize({ width: 360, height: 740 });
  await visit(page, s);
  await page.getByRole("button", { name: "Command palette" }).click();
  await field(page).fill("s");
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
    const box = (await palette(page).boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(360);
    expect(box.y + box.height).toBeLessThanOrEqual(740);
    expect(await palette(page).evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await page.screenshot({ path: info.outputPath(`phone-${scheme}.png`) });
  }
  await field(page).fill("settings");
  await palette(page).getByRole("option", { name: /^Settings / }).click();
  await expect(page.getByRole("dialog", { name: "Settings" })).toBeVisible();
});

test("with 2,000 sessions each key is searched and drawn quickly", async ({ page }, info) => {
  const s = await serve("many");
  await page.routeWebSocket(/\/events/, (ws) => {
    const server = ws.connectToServer();
    server.onMessage((message) => {
      const event = JSON.parse(message.toString());
      if (event.type === "snapshot") {
        event.sessions = Array.from({ length: 2000 }, (_, i) => ({
          id: `s${i}`, display_name: `Fix the login page ${i}`, project: "default", managed: true, readonly: false, status: "running", tool: "claude",
          cwd: `/work/${i}`, description: `Number ${i}`, created_at: 1000 + i,
        }));
      }
      ws.send(JSON.stringify(event));
    });
  });
  await visit(page, s);
  await expect(page.locator(".session-row").first()).toBeVisible({ timeout: 30_000 });
  const opened = await page.evaluate(async () => {
    const start = performance.now();
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "O", code: "KeyO", ctrlKey: true, shiftKey: true, bubbles: true, cancelable: true }));
    window.dispatchEvent(new KeyboardEvent("keyup", { key: "O", code: "KeyO" }));
    document.querySelector<HTMLElement>(".palette")!.offsetHeight;
    return performance.now() - start;
  });
  await expect(palette(page).getByRole("option")).toHaveCount(100);
  // From the input event to the list laid out again.
  const took = await page.evaluate(async () => {
    const input = document.querySelector<HTMLInputElement>(".palette input")!;
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    const text = "login page 1999";
    const times: number[] = [];
    for (let i = 1; i <= text.length; i++) {
      const start = performance.now();
      set.call(input, text.slice(0, i));
      input.dispatchEvent(new Event("input", { bubbles: true }));
      // React draws after the event, in a microtask: "Search past sessions for" shows it has.
      while (!document.querySelector(".palette-list")!.textContent!.includes(`“${text.slice(0, i).trim()}”`)) await Promise.resolve();
      document.querySelector<HTMLElement>(".palette-list")!.offsetHeight;
      times.push(performance.now() - start);
      await new Promise((done) => requestAnimationFrame(done));
    }
    return times;
  });
  const sorted = [...took].sort((a, b) => a - b);
  const line = `2,000 sessions: opened in ${opened.toFixed(0)} ms; per key median ${sorted[Math.floor(sorted.length / 2)].toFixed(1)} ms, worst ${sorted.at(-1)!.toFixed(1)} ms`;
  console.info(line);
  info.annotations.push({ type: "timing", description: line });
  await expect(chosen(page)).toContainText("Fix the login page 1999");
  expect(sorted.at(-1)!).toBeLessThan(150);
});
