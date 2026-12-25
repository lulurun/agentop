import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";
import { optionsOf } from "./select";

const services: Service[] = [];

async function service(name: string, port?: number) {
  const created = await new Service(name, port).start();
  services.push(created);
  return created;
}

test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

test.beforeEach(async ({ page }) => {
  // Text can only be read from the DOM renderer. WebGL has its own test.
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    // These type in the terminal, as a device that chose it over the Input bar does.
    localStorage.setItem("agentop.input.mode", "terminal");
  });
  page.on("dialog", (dialog) => void dialog.accept());
});

const terminalText = (page: Page) => page.getByTestId("terminal").locator(".xterm-rows");

async function startSession(page: Page, s: Service, name: string, tool = "claude", cwd = join(s.root, "project")) {
  await startSessionFromForm(page, { cwd, name, tool });
}

const row = (page: Page, name: string) => page.getByRole("navigation", { name: "Sessions" }).getByRole("button", { name });

test("first visit without a token explains what to do", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(`${s.url}/`);
  // Before signing in, the app knows only the address: /health doesn't say the name.
  const host = new URL(s.url).host;
  await expect(page.getByRole("heading", { name: `Enter the token for ${host}` })).toBeVisible();
  await page.getByLabel("Token").fill("wrong");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("heading", { name: `${host} rejected the token` })).toBeVisible();
  await page.getByLabel("Token").fill(s.token);
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
});

test("the token leaves the address bar", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  expect(page.url()).not.toContain("token");
});

const savedConnections = (page: Page) =>
  page.evaluate(() => JSON.parse(localStorage.getItem("agentop.connections") ?? "[]") as Record<string, unknown>[]);

test("the browser keeps its own expiring token, never the service token", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  const [home] = await savedConnections(page);
  expect(JSON.stringify(home)).not.toContain(s.token);
  expect(home.token).toBeTruthy();
  expect(home.clientId).toBeTruthy();
  expect(Number(home.expiresAt) - Date.now()).toBeGreaterThan(11 * 3600_000);
});

test("an old token is renewed when the app comes back on screen", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  const [before] = await savedConnections(page);
  // Make it look two hours old, then bring the page back to the front.
  await page.evaluate(() => {
    const saved = JSON.parse(localStorage.getItem("agentop.connections")!);
    saved[0].issuedAt -= 2 * 3600_000;
    localStorage.setItem("agentop.connections", JSON.stringify(saved));
  });
  await page.reload();
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await expect.poll(async () => (await savedConnections(page))[0].token).not.toBe(before.token);
  const [after] = await savedConnections(page);
  expect(after.clientId).toBe(before.clientId);
});

test("a service restart after a renewal keeps the app signed in with the new token", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  const [before] = await savedConnections(page);
  // Age the token, let the app take that in as if another tab wrote it, and bring it back on screen.
  await page.evaluate(() => {
    const saved = JSON.parse(localStorage.getItem("agentop.connections")!);
    saved[0].issuedAt -= 2 * 3600_000;
    localStorage.setItem("agentop.connections", JSON.stringify(saved));
    window.dispatchEvent(new StorageEvent("storage", { key: "agentop.connections" }));
  });
  await expect.poll(async () => (await savedConnections(page))[0].issuedAt).toBeLessThan(before.issuedAt);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect.poll(async () => (await savedConnections(page))[0].token).not.toBe(before.token);
  const [after] = await savedConnections(page);
  // The old token still works for its grace, so only what the app sends shows it moved on.
  const sent: string[] = [];
  page.on("request", (request) => {
    const auth = request.headers()["authorization"];
    if (auth) sent.push(auth);
  });
  await s.stop();
  await expect(page.getByText("Reconnecting…")).toBeVisible();
  await s.start();
  await expect(page.getByText("Reconnecting…")).toBeHidden({ timeout: 20_000 });
  await expect(row(page, "demo")).toBeVisible();
  expect((await savedConnections(page))[0].token).toBe(after.token);
  expect(sent).toContain(`Bearer ${after.token}`);
  expect(sent).not.toContain(`Bearer ${before.token}`);
});

test("an expired sign-in asks for the service token again", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await page.evaluate(() => {
    const saved = JSON.parse(localStorage.getItem("agentop.connections")!);
    saved[0].expiresAt = Date.now() - 1000;
    localStorage.setItem("agentop.connections", JSON.stringify(saved));
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Signed out of alpha" })).toBeVisible();
  await page.getByLabel("Token").fill(s.token);
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
});

test("signing out from the service dialog revokes this browser", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  const [before] = await savedConnections(page);
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "alpha status" }).click();
  const section = page.getByRole("region", { name: "Signed in" });
  await expect(section).toContainText("(this app)");
  await section.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Enter the token for alpha" })).toBeVisible();
  const response = await page.request.get(`${s.url}/api/v3/core/projects/default/sessions`, { headers: { Authorization: `Bearer ${before.token}` } });
  expect(response.status()).toBe(401);
});

test("form to working terminal, with no refresh", async ({ page }) => {
  const errors: string[] = [];
  // The app asks whether the session has a memory folder; 404 is the answer "no".
  page.on("console", (m) => m.type() === "error" && !m.location().url.includes("source=memory") && errors.push(`${m.text()} ${m.location().url}`));
  page.on("pageerror", (e) => errors.push(e.message));
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(row(page, "demo")).toBeVisible();
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await page.getByTestId("terminal").click();
  await page.keyboard.type("hello agent\n");
  await expect(terminalText(page)).toContainText("got: hello agent");
  expect(errors).toEqual([]);
});

test("reopening the page returns to the same session and screen", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await page.reload();
  await expect(terminalText(page)).toContainText("fake agent ready");
  await expect(row(page, "demo")).toHaveAttribute("aria-current", "true");
});

test("a service restart reconnects the terminal by itself", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await s.stop();
  await expect(page.getByText("Reconnecting…")).toBeVisible();
  await s.start();
  await expect(page.getByText("Reconnecting…")).toBeHidden({ timeout: 20_000 });
  await page.getByTestId("terminal").click();
  await page.keyboard.type("after restart\n");
  await expect(terminalText(page)).toContainText("got: after restart");
});

test("Ctrl+B reaches tmux", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await page.getByTestId("terminal").click();
  await page.keyboard.press("Control+b");
  await page.keyboard.press("d");
  await expect(page.getByText("Detached from tmux")).toBeVisible();
  await page.getByRole("button", { name: "Attach again" }).click();
  await expect(terminalText(page)).toContainText("fake agent ready");
});

test("a terminal is measured with its own font, however late that font arrives", async ({ page }) => {
  const s = await service("alpha");
  let held = 0;
  await page.route(/jetbrains-mono.*\.woff2?$/, async (route) => {
    held += 1;
    await new Promise((done) => setTimeout(done, 1500));
    await route.continue();
  });
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  /** How far the drawn screen is wider than the box it was fitted to. */
  const overflow = () => page.evaluate(() => {
    const screen = document.querySelector(".xterm-screen")!.getBoundingClientRect();
    return Math.round(screen.right - document.querySelector(".terminal-root")!.getBoundingClientRect().right);
  });
  const session = s.tmux("list-sessions", "-F", "#S").split("\n").find((n) => n.startsWith("demo-"))!;
  const width = () => Number(s.tmux("display", "-p", "-t", `=${session}:`, "#{window_width}").trim());
  await page.evaluate(() => document.fonts.ready);
  expect(held).toBeGreaterThan(0);
  const before = width();
  // A refit: columns counted with one font's cell and drawn with another's run past the box.
  await page.keyboard.press("Control+Shift+Digit0");
  await expect.poll(width).toBeGreaterThan(before + 20);
  await expect.poll(overflow).toBeLessThanOrEqual(0);
});

test("a font request that never answers holds no terminal back, and the font still counts when it comes", async ({ page }) => {
  const s = await service("alpha");
  const held: (() => void)[] = [];
  await page.route(/jetbrains-mono.*\.woff2?$/, async (route) => {
    await new Promise<void>((done) => held.push(done));
    await route.continue();
  });
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await page.locator("[data-testid=terminal]").click();
  await page.keyboard.type("hello");
  await page.keyboard.press("Enter");
  await expect(terminalText(page)).toContainText("got: hello");
  expect(held.length).toBeGreaterThan(0);
  const cells = () => page.evaluate(() => {
    const screen = document.querySelector(".xterm-screen")!.getBoundingClientRect();
    const box = document.querySelector(".terminal-root")!.getBoundingClientRect();
    return Math.round(box.right - screen.right);
  });
  held.splice(0).forEach((release) => release());
  await expect.poll(() => page.evaluate(() => document.fonts.check('13px "JetBrains Mono"'))).toBe(true);
  // Fitted again with the font's own cell: neither past its box nor well short of it.
  await expect.poll(cells).toBeGreaterThanOrEqual(0);
  await expect.poll(cells).toBeLessThan(40);
});

test("collapsing a column refits the terminal", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  const session = s.tmux("list-sessions", "-F", "#S").split("\n").find((n) => n.startsWith("demo-"))!;
  const width = () => Number(s.tmux("display", "-p", "-t", `=${session}:`, "#{window_width}").trim());
  const before = width();
  await page.keyboard.press("Control+Shift+Digit0");
  await expect.poll(width).toBeGreaterThan(before + 20);
  await page.keyboard.press("Control+Shift+Digit1");
  await expect.poll(width).toBeGreaterThan(before + 50);
  await page.keyboard.press("Control+Shift+Digit0");
  await expect.poll(width).toBeLessThan(before + 50);
});

test("only the agent tools installed on the service can be picked", async ({ page }) => {
  const created = new Service("alpha");
  services.push(created);
  rmSync(join(created.root, "bin", "codex"));
  const s = await created.start();
  await page.goto(s.signedInUrl);
  await page.getByRole("button", { name: "New session", exact: true }).click();
  const harness = page.getByRole("region", { name: "New session", exact: true }).getByLabel("Harness");
  expect(await optionsOf(harness)).toEqual(["claude=claude", "antigravity=antigravity"]);
});

test("the service installs its skills for claude as it starts", async () => {
  const s = await service("alpha");
  const skill = readFileSync(join(s.root, ".claude/skills/recall/SKILL.md"), "utf8");
  expect(skill).toContain("recall");
});

test("a failed start shows why, and what can be done", async ({ page }) => {
  const s = await service("alpha");
  // The service finds agy, but the shell's own startup file sets a PATH without it.
  writeFileSync(join(s.root, ".profile"), "PATH=/usr/bin:/bin\n");
  await page.goto(s.signedInUrl);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "broken", tool: "antigravity", wait: false });
  await expect(page.getByRole("region", { name: "New session", exact: true }).getByRole("alert")).toContainText("agy is not installed", { timeout: 15_000 });
  await row(page, "broken").click();
  await expect(terminalText(page)).toContainText(/agy: (command )?not found/);
  await page.getByRole("button", { name: "Dismiss" }).click();
  await expect(row(page, "broken")).toBeHidden();
});

test("an agent that exits closes its session", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await page.getByTestId("terminal").click();
  await page.keyboard.press("Control+d");
  await expect(row(page, "demo")).toBeHidden({ timeout: 10_000 });
  await expect(page.getByTestId("terminal")).toHaveCount(0);
  expect(s.tmux("list-sessions", "-F", "#{session_name}").trim()).toBe("keeper");
  await expect.poll(() => page.evaluate(() => {
    const host = window.agentop.getHosts().find((host) => host.connected)!;
    return window.agentop.getSession(host.id, "demo");
  })).toBeUndefined();
});

test("stop ends the session and leaves the rest of the app working", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  const details = page.locator(".details");
  const actions = details.getByRole("region", { name: "Actions" });
  await expect(details.locator(":scope > .panel-section").last()).toHaveAttribute("aria-label", "Actions");
  await actions.getByRole("button", { name: "Stop session" }).click();
  await expect(page.getByText("Anything typed in its input is cleared")).toBeVisible();
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(row(page, "demo")).toBeVisible();

  await actions.getByRole("button", { name: "Stop session" }).click();
  await page.getByRole("button", { name: "Stop demo" }).click();
  await expect(row(page, "demo")).toBeHidden({ timeout: 15_000 });
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
});

async function addService(page: Page, other: Service) {
  await page.getByRole("button", { name: /Switch service|alpha|beta/ }).first().click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(other.connectInfo);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await expect(dialog.getByText("Found an agentop service")).toBeVisible();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
}

test("add a second service and switch between them", async ({ page }) => {
  const alpha = await service("alpha");
  const beta = await service("beta");
  await page.goto(alpha.signedInUrl);
  await startSession(page, alpha, "on-alpha");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await page.getByTestId("terminal").click();
  await page.keyboard.type("to alpha\n");
  await expect(terminalText(page)).toContainText("got: to alpha");
  const url = page.url();

  await addService(page, beta);
  await expect(page.locator(".switcher-current")).toContainText("beta");
  expect(page.url()).toBe(url);
  await startSession(page, beta, "on-beta");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await expect(terminalText(page)).not.toContainText("got: to alpha");
  await page.getByTestId("terminal").click();
  await page.keyboard.type("to beta\n");
  await expect(terminalText(page)).toContainText("got: to beta");

  await expect.poll(() => page.evaluate(() => {
    const sdk = window.agentop;
    return {
      version: sdk.apiVersion,
      hosts: sdk.getHosts().filter((host) => host.connected).map((host) => host.name),
      alpha: sdk.getSessions("alpha").items.map((item) => item.name),
      beta: sdk.getSessions("beta").items.map((item) => item.name),
    };
  })).toEqual({ version: 1, hosts: ["alpha", "beta"], alpha: ["on-alpha"], beta: ["on-beta"] });

  // Back to the first: same session, still running, and no reload.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /^alpha/ }).click();
  await expect(page.locator(".switcher-current")).toContainText("alpha");
  await expect(row(page, "on-alpha")).toHaveAttribute("aria-current", "true");
  await expect(terminalText(page)).toContainText("got: to alpha");
  await expect(terminalText(page)).not.toContainText("got: to beta");

  // And on to the second again, restoring its selection.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /beta/ }).click();
  await expect(terminalText(page)).toContainText("got: to beta");
  expect(alpha.tmux("list-sessions", "-F", "#S")).toContain("on-alpha-");
});

test("a service can be renamed in its status tab, and forgotten", async ({ page }) => {
  const alpha = await service("alpha");
  const beta = await service("beta");
  await page.goto(alpha.signedInUrl);
  await addService(page, beta);
  await expect(page.locator(".switcher-current")).toContainText("beta");

  // Status on another service's row switches to it, then opens its Status tab.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "alpha status" }).click();
  await expect(page.locator(".switcher-current")).toContainText("alpha");
  const status = page.getByRole("region", { name: "Status" });
  await status.getByLabel("Name").fill("my pc");
  await expect(page.locator(".switcher-current")).toContainText("my pc");
  await page.getByRole("button", { name: "Close Status" }).click();
  await expect(status).toHaveCount(0);

  // The name is kept in this browser.
  await page.reload();
  await expect(page.locator(".switcher-current")).toContainText("my pc");

  // Forgetting the other one leaves only this one.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "beta status" }).click();
  await expect(page.locator(".switcher-current")).toContainText("beta");
  await page.getByRole("region", { name: "Status" }).getByRole("button", { name: "Forget" }).click();
  await expect(page.locator(".switcher-current")).toContainText("my pc");
  await page.locator(".switcher-current").click();
  await expect(page.getByRole("menuitemradio")).toHaveCount(1);
  await expect(page.getByRole("menuitem", { name: "my pc status" })).toBeVisible();
});

test("stopping the selected service leaves the app able to switch", async ({ page }) => {
  const alpha = await service("alpha");
  const beta = await service("beta");
  await page.goto(alpha.signedInUrl);
  await addService(page, beta);
  await expect(page.locator(".switcher-current")).toContainText("beta");
  await beta.stop();
  await page.reload();
  await expect(page.getByRole("heading", { name: /Can't reach beta/ })).toBeVisible();
  await page.getByRole("button", { name: "Switch service" }).click();
  await page.getByRole("menuitemradio", { name: /^alpha/ }).click();
  await expect(page.locator(".switcher-current")).toContainText("alpha");
});

test("a different service at a saved address asks to sign in again", async ({ page }) => {
  const alpha = await service("alpha");
  const beta = await service("beta");
  await page.goto(alpha.signedInUrl);
  await addService(page, beta);
  await expect(page.locator(".switcher-current")).toContainText("beta");
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /^alpha/ }).click();
  await expect(page.locator(".switcher-current")).toContainText("alpha");

  const port = beta.port;
  await beta.stop();
  const other = await service("other", port);

  // A host runs one service, so whatever answers is the one wanted. It doesn't know beta's token.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /beta/ }).click();
  await expect(page.getByRole("heading", { name: "Signed out of beta" })).toBeVisible();
  await page.getByLabel("Token").fill(other.token);
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
});

test("a path typed before the default directory loads is kept", async ({ page }) => {
  const s = await service("alpha");
  await page.route("**/api/v3/ui/dirs?path=~*", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 500));
    await route.continue();
  });
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
  await expect(page.locator(".details").getByRole("button", { name: join(s.root, "project") })).toBeVisible();
});

test("the right panel shows details, changes, and files, and follows the selection", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  execFileSync("git", ["-C", project, "init", "-q", "-b", "trunk"]);
  mkdirSync(join(project, "src"));
  writeFileSync(join(project, "src", "inner.txt"), "x");
  writeFileSync(join(project, "notes.txt"), "x");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });

  const details = page.locator(".details");
  const changes = details.getByRole("region", { name: "Changes" });
  await expect(changes.getByText("trunk")).toBeVisible();
  await expect(changes.getByRole("button", { name: /notes\.txt/ })).toBeVisible();
  await expect(changes.getByRole("button", { name: /src\/inner\.txt/ })).toBeVisible();
  const files = details.getByRole("region", { name: "Files" });
  await expect(files.getByRole("button", { name: "notes.txt" })).toBeVisible();

  await expect(files.getByRole("button", { name: "inner.txt" })).toBeHidden();
  await files.getByRole("button", { name: "src" }).click();
  await expect(files.getByRole("button", { name: "inner.txt" })).toBeVisible();

  await page.keyboard.press("Control+Shift+Digit0");
  await expect(details).toBeHidden();
  await page.keyboard.press("Control+Shift+Digit0");
  await expect(details).toBeVisible();
});

test("switching sessions shows one Files section, for the selected session's directory", async ({ page }) => {
  const s = await service("alpha");
  const first = join(s.root, "project");
  const second = join(s.root, "other");
  mkdirSync(second);
  writeFileSync(join(first, "first-only.txt"), "x");
  writeFileSync(join(second, "second-only.txt"), "x");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "one", "claude", first);
  await startSession(page, s, "two", "claude", second);

  const details = page.locator(".details");
  for (const [name, mine, theirs] of [
    ["one", "first-only.txt", "second-only.txt"],
    ["two", "second-only.txt", "first-only.txt"],
    ["one", "first-only.txt", "second-only.txt"],
    ["two", "second-only.txt", "first-only.txt"],
  ]) {
    await row(page, name).click();
    await expect(details.getByRole("button", { name: mine })).toBeVisible();
    await expect(details.getByRole("button", { name: theirs })).toHaveCount(0);
    await expect(details.getByRole("heading", { name: "Files" })).toHaveCount(1);
    await expect(details.getByRole("button", { name: "Stop session" })).toHaveCount(1);
  }
});

test("Files reloads the list it shows, keeping open folders open", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  mkdirSync(join(project, "src"));
  writeFileSync(join(project, "src", "inner.txt"), "x");
  await page.goto(s.signedInUrl);
  // Files shows from the session's directory, so it needn't wait for the agent.
  await startSessionFromForm(page, { cwd: project, name: "one", wait: false });

  const files = page.locator(".details").getByRole("region", { name: "Files" });
  await files.getByRole("button", { name: "src" }).click();
  await expect(files.getByRole("button", { name: "inner.txt" })).toBeVisible();
  writeFileSync(join(project, "added.txt"), "x");
  writeFileSync(join(project, "src", "added-inner.txt"), "x");
  await expect(files.getByRole("button", { name: "added.txt", exact: true })).toHaveCount(0);

  const requests: string[] = [];
  page.on("request", (request) => requests.push(new URL(request.url()).pathname));
  await files.getByRole("button", { name: "Reload files" }).click();
  await expect(files.getByRole("button", { name: "added.txt", exact: true })).toBeVisible();
  await expect(files.getByRole("button", { name: "added-inner.txt" })).toBeVisible();
  expect(requests).toContain("/api/v3/plugin/files/list");
  // The title still folds the section; Reload is beside it, not inside it.
  await expect(files.getByRole("button", { name: /^Files/ })).toHaveAttribute("aria-expanded", "true");
});

test("Active sessions counts only the shown project's sessions", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  const [connection] = await savedConnections(page);
  const auth = { Authorization: `Bearer ${connection.token}` };
  expect((await page.request.post(`${s.url}/api/v3/core/projects`, { headers: auth, data: { name: "elsewhere" } })).ok()).toBe(true);
  for (const name of ["away-1", "away-2"]) {
    const started = await page.request.post(`${s.url}/api/v3/core/projects/elsewhere/sessions`, {
      headers: auth,
      data: { tool: "claude", work_dir: join(s.root, "project"), name },
    });
    expect(started.ok()).toBe(true);
  }
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "here", wait: false });
  const active = page.getByRole("region", { name: "Active sessions" });
  await expect(active.getByRole("button", { name: /^here/ })).toBeVisible();
  await expect(active.locator(".session-count")).toHaveText("1/20");
});

test("the WebGL renderer draws the terminal", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "auto"));
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo", wait: false });
  await expect(page.getByTestId("terminal").locator("canvas").first()).toBeVisible({ timeout: 15_000 });
  await expect(page.getByTestId("terminal").locator(".xterm-rows")).toHaveCount(0);
});

test("the layout fits a phone, with panels as overlays", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.locator(".placard")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await expect(page.locator(".sidebar")).toBeHidden();
  await page.getByRole("button", { name: "Toggle left panel" }).click();
  await expect(page.locator(".sidebar")).toBeVisible();
});

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true });

  test("a swipe down on the terminal scrolls tmux back, not the page", async ({ page }) => {
    const s = await service("alpha");
    await page.goto(s.signedInUrl);
    await startSession(page, s, "demo");
    await expect(terminalText(page)).toContainText("fake agent ready", { timeout: 15_000 });
    const inMode = () => /^demo\S* 1$/m.test(s.tmux("list-panes", "-a", "-F", "#{session_name} #{pane_in_mode}"));
    expect(inMode()).toBe(false);

    const box = (await page.getByTestId("terminal").boundingBox())!;
    const x = box.x + box.width / 2;
    const cdp = await page.context().newCDPSession(page);
    const touch = (type: string, y?: number) =>
      cdp.send("Input.dispatchTouchEvent", { type, touchPoints: y === undefined ? [] : [{ x, y }] });
    await touch("touchStart", box.y + 40);
    for (let y = box.y + 60; y < box.y + 300; y += 20) await touch("touchMove", y);
    await touch("touchEnd");

    await expect.poll(inMode).toBe(true);
    expect(await page.evaluate(() => getComputedStyle(document.body).overscrollBehaviorY)).toBe("none");
  });
});

test("dragging over the terminal copies the text from tmux", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await startSession(page, s, "demo");
  // The row, not the text: tmux leaves out the cell under the pointer, so the drag has to end past the last letter.
  const line = terminalText(page).locator("> div", { hasText: "fake agent ready" });
  await expect(line).toBeVisible({ timeout: 15_000 });
  await page.evaluate(() => navigator.clipboard.writeText("before"));
  // tmux has the mouse, so this drag selects in tmux, which copies it out over OSC 52.
  const box = (await line.boundingBox())!;
  const y = box.y + box.height / 2;
  await page.mouse.move(box.x + 2, y);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2, y, { steps: 5 });
  await page.mouse.move(box.x + box.width - 2, y, { steps: 5 });
  await page.mouse.up();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toContain("fake agent ready");
});

test("a service with a newer API than the app offers a reload, and still connects", async ({ page }) => {
  const s = await service("alpha");
  await page.route("**/api/v3/conn/info", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), api_version: 99 } });
  });
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reload for the new version" })).toBeVisible();
});

test("a service of the app's own API version shows no reload", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reload for the new version" })).toHaveCount(0);
});

test("a service that now serves another app shows a reload notice, and doesn't reload by itself", async ({ page }) => {
  const s = await service("alpha");
  const newer = (state: { version: object }) => ({ ...state, version: { ...state.version, ui_build: "index-newer.js" } });
  await page.route("**/api/v3/ops/update", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: newer(await response.json()) });
  });
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  const notice = page.getByRole("button", { name: "New version: reload" });
  await expect(notice).toBeVisible();
  await page.evaluate(() => ((window as unknown as { stayed: boolean }).stayed = true));
  await page.waitForTimeout(1500);
  expect(await page.evaluate(() => (window as unknown as { stayed?: boolean }).stayed)).toBe(true);
  await notice.click();
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { stayed?: boolean }).stayed)).toBeUndefined();
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

async function versionIs(page: Page, version: object) {
  await page.route("**/api/v3/ops/update", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), version } });
  });
}

test("a newer release than the service runs shows, and opens the service's Status", async ({ page }) => {
  const s = await service("alpha");
  await versionIs(page, { update_from: "release", current: "1.0.0", latest: "99.0.0", ui_build: null, checked_at: 0, check_error: null });
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "agentop 99.0.0 is out" }).click();
  await expect(page.getByRole("tab", { name: "Status" })).toBeVisible();
});

test("new commits on main show too, and open the service's Status", async ({ page }) => {
  const s = await service("alpha");
  await versionIs(page, { update_from: "main", current: "a012345678", latest: "b012345678", ui_build: null, checked_at: 0, check_error: null });
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "New commits on main" }).click();
  await expect(page.getByRole("tab", { name: "Status" })).toBeVisible();
});

test("nothing newer than the service shows nothing", async ({ page }) => {
  const s = await service("alpha");
  await versionIs(page, { update_from: "release", current: "1.0.0", latest: "1.0.0", ui_build: null, checked_at: 0, check_error: null });
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /is out$|New commits|reload/ })).toHaveCount(0);
});

test("a service serving this very app shows no reload notice", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  await expect(page.getByRole("button", { name: "New session", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "New version: reload" })).toHaveCount(0);
});
