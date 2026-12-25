import { expect, test, type Page } from "@playwright/test";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

const LAYOUT_KEYS = ["agentop.tabs", "agentop.tabs.noproject", "agentop.selected", "agentop.layout", "agentop.splits", "agentop.folded", "agentop.workspace", "agentop.scopes"];

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    localStorage.setItem("agentop.input.mode", "terminal");
    // Test-only failure injection: while this tab's name says so, the app's own style reads throw, which fails the app root.
    const real = window.getComputedStyle.bind(window);
    window.getComputedStyle = ((...args: Parameters<typeof real>) => {
      if (window.name === "e2e-break-app") throw new Error("injected app failure");
      return real(...args);
    }) as typeof real;
  });
});

/** The terminal sockets and tickets the page has made, to show a Retry opens none. */
function watchTerminals(page: Page) {
  const seen = { tickets: 0, sockets: 0, open: 0 };
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/auth/ticket") && request.postDataJSON()?.purpose === "terminal") seen.tickets++;
  });
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    seen.sockets++;
    seen.open++;
    socket.on("close", () => seen.open--);
  });
  return seen;
}

async function open(page: Page) {
  const s = await new Service("box").start();
  services.push(s);
  writeFileSync(join(s.root, "project", "notes.txt"), "alpha\nbeta\n");
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  return s;
}

const terminal = (page: Page) => page.locator(".workbench:not([hidden]) .tab-pane:not([hidden]) [data-testid=terminal]").first();

async function typeInTerminal(page: Page, text: string) {
  await terminal(page).click();
  await page.keyboard.type(text);
  await page.keyboard.press("Enter");
  await expect(terminal(page).locator(".xterm-rows")).toContainText(`got: ${text}`);
}

/** What is saved: this browser's layout keys, and the service's `layout.json` for Sessions. */
async function layoutOf(page: Page, s: Service) {
  const browser = await page.evaluate((keys) => Object.fromEntries(keys.map((key) => [key, localStorage.getItem(key)])), LAYOUT_KEYS);
  const file = join(s.root, "state/projects/default/.project/layout.json");
  // Which area has the keyboard follows the test's own clicks; the tabs and their order are what recovery must keep.
  const service = existsSync(file) ? (({ focused: _focused, ...rest }) => JSON.stringify(rest, null, 1))(JSON.parse(readFileSync(file, "utf8"))) : null;
  return { browser, service };
}

/** The layout is written a moment after a change. */
async function savedLayout(page: Page, s: Service, has = "session") {
  await expect.poll(async () => (await layoutOf(page, s)).service).toContain(has);
  return layoutOf(page, s);
}

const BAD_FILE = { text: 12345, binary: false, truncated: false, size: 5, conversation: false };

test("a broken plugin view fails alone: the terminal keeps taking input, Retry recovers, and a reload keeps the layout and session", async ({ page }) => {
  const s = await open(page);
  const seen = watchTerminals(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  await typeInTerminal(page, "one");

  await page.route(/\/plugin\/viewer\/file\?/, (route) => route.fulfill({ json: BAD_FILE }));
  await page.getByRole("region", { name: "Files", exact: true }).getByRole("button", { name: "notes.txt" }).click();
  const notice = page.locator("[data-failure]");
  await expect(notice).toBeVisible();
  await expect(notice).toHaveAttribute("role", "alert");
  await expect(notice).toContainText(/failed/);
  await expect(page.getByRole("tab", { name: "notes.txt" })).toBeVisible();

  // The healthy terminal beside it is untouched and takes keys.
  const sockets = { tickets: seen.tickets, sockets: seen.sockets, open: seen.open };
  await page.getByRole("tab", { name: /demo/ }).click();
  await typeInTerminal(page, "two");
  await page.getByRole("tab", { name: "notes.txt" }).click();

  // The cause is still there: Retry fails again, and the failure stays contained.
  const before = await savedLayout(page, s, "notes.txt");
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice).toBeVisible();
  await page.unroute(/\/plugin\/viewer\/file\?/);
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(page.locator("[data-failure]")).toHaveCount(0);
  await expect(page.locator(".viewer-text")).toContainText("alpha");
  expect(await layoutOf(page, s)).toEqual(before);
  expect({ tickets: seen.tickets, sockets: seen.sockets, open: seen.open }).toEqual(sockets);

  await page.getByRole("tab", { name: /demo/ }).click();
  await typeInTerminal(page, "three");

  await page.reload();
  await expect(page.locator(".link-connected")).toBeVisible();
  expect(await layoutOf(page, s)).toEqual(before);
  await expect(page.getByRole("tab", { name: "notes.txt" })).toBeVisible();
  await page.getByRole("tab", { name: /demo/ }).click();
  await typeInTerminal(page, "four");
  expect(s.tmux("list-sessions", "-F", "#{session_name}").trim().split("\n").filter((name) => name.startsWith("demo"))).toHaveLength(1);
});

test("a failure of the app root shows Retry and Reload, never reloads itself, keeps the saved layout, and Retry brings the session back", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const saved = await savedLayout(page, s);

  await page.evaluate(() => { window.name = "e2e-break-app"; });
  await page.reload();
  const screen = page.locator("[data-app-failure]");
  await expect(screen).toBeVisible();
  await expect(screen.getByRole("alert")).toContainText("Something went wrong");
  await expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  await expect(screen.getByRole("button", { name: "Reload" })).toBeVisible();
  await expect(screen).toContainText("injected app failure");
  await expect(screen).not.toContainText(s.token);
  expect(await layoutOf(page, s)).toEqual(saved);

  // Nothing reloads on its own, and a recurring failure just stays on the screen.
  await page.evaluate(() => { (window as unknown as { marker: number }).marker = 1; });
  await page.waitForTimeout(2500);
  await screen.getByRole("button", { name: "Retry" }).click();
  await expect(screen).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { marker?: number }).marker)).toBe(1);
  expect(await page.evaluate(() => sessionStorage.getItem("agentop.chunkReload"))).toBeNull();
  expect(await layoutOf(page, s)).toEqual(saved);

  // With the cause gone, Retry draws the app again, with the session reattached and taking input.
  await page.evaluate(() => { window.name = ""; });
  await screen.getByRole("button", { name: "Retry" }).click();
  await expect(screen).toHaveCount(0);
  await expect(page.locator(".link-connected")).toBeVisible();
  await expect(page.getByRole("tab", { name: /demo/ })).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { marker?: number }).marker)).toBe(1);
  await typeInTerminal(page, "back");
  expect(await layoutOf(page, s)).toEqual(saved);
});

test("resetting saved tabs is an explicit choice that says what it loses, keeps a copy, and leaves sign-ins alone", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const saved = await savedLayout(page, s);
  const connections = await page.evaluate(() => localStorage.getItem("agentop.connections"));
  await page.evaluate(() => { window.name = "e2e-break-app"; });
  await page.reload();
  const screen = page.locator("[data-app-failure]");
  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await expect(screen).toContainText("This clears the open tabs");
  await expect(screen).toContainText("sign-ins are not touched");
  expect(await layoutOf(page, s)).toEqual(saved);
  await screen.getByRole("button", { name: "Cancel" }).click();
  expect(await layoutOf(page, s)).toEqual(saved);

  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  await expect(screen).toContainText("A copy is kept");
  const after = await layoutOf(page, s);
  expect(after.browser["agentop.selected"]).toBeNull();
  expect(after.service).toBe(saved.service);
  expect(await page.evaluate(() => localStorage.getItem("agentop.connections"))).toBe(connections);
  const backup = JSON.parse((await page.evaluate(() => localStorage.getItem("agentop.layout.backup")))!);
  expect(backup.copies[0].keys["agentop.selected"]).toBe(saved.browser["agentop.selected"]);

  await page.evaluate(() => { window.name = ""; });
  await page.reload();
  await expect(page.locator(".link-connected")).toBeVisible();
});

test("with browser storage unavailable the failure screen stays up, explains, and does not reload in a loop", async ({ page }) => {
  await open(page);
  await page.evaluate(() => { window.name = "e2e-break-app"; });
  await page.addInitScript(() => {
    if (window.name !== "e2e-break-app") return;
    const refuse = () => { throw new DOMException("denied", "SecurityError"); };
    Storage.prototype.getItem = refuse;
    Storage.prototype.setItem = refuse;
    Storage.prototype.removeItem = refuse;
  });
  await page.reload();
  const screen = page.locator("[data-app-failure]");
  await expect(screen).toBeVisible();
  await page.evaluate(() => { (window as unknown as { marker: number }).marker = 1; });
  await page.waitForTimeout(2500);
  await screen.getByRole("button", { name: "Retry" }).click();
  await expect(screen).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { marker?: number }).marker)).toBe(1);
  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  await expect(screen).toContainText("storage is not available");
});

/** Make the store's chunk throw as it loads, as a damaged or incompatible build would. */
async function breakStoreImport(page: Page) {
  await page.route(/\/assets\/store-[^/]*\.js/, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), "cache-control": "no-store" }, body: `throw new Error("injected import failure Bearer abcdef0123456789abcdef0123456789");\n${await response.text()}` });
  });
}

test("a failure while the app loads shows the recovery screen with Reload and reset, and reset leads to a working app", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const saved = await savedLayout(page, s);
  const startup = Date.now();
  await breakStoreImport(page);
  await page.reload();
  const screen = page.locator("[data-app-failure]");
  await expect(screen).toBeVisible();
  expect(Date.now() - startup).toBeLessThan(15_000);
  await expect(screen.getByRole("alert")).toContainText("Something went wrong");
  await expect(screen).toContainText("injected import failure");
  await expect(screen).not.toContainText("abcdef0123456789");
  // A module that failed to load cannot be loaded again by this page: no Retry is offered.
  await expect(screen.getByRole("button", { name: "Retry" })).toHaveCount(0);
  await expect(screen.getByRole("button", { name: "Reload" })).toBeVisible();
  expect(await layoutOf(page, s)).toEqual(saved);
  await page.evaluate(() => { (window as unknown as { marker: number }).marker = 1; });
  await page.waitForTimeout(2000);
  expect(await page.evaluate(() => (window as unknown as { marker?: number }).marker)).toBe(1);

  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  await expect(screen).toContainText("A copy is kept");
  await expect(screen).toContainText("were cleared");
  await expect(screen).not.toContainText("untouched");
  await expect(screen.getByRole("button", { name: "Clear saved tabs" })).toHaveCount(0);
  const kept = await page.evaluate(() => localStorage.getItem("agentop.layout.backup"));

  await page.unroute(/\/assets\/store-[^/]*\.js/);
  await screen.getByRole("button", { name: "Reload" }).click();
  await expect(page.locator(".link-connected")).toBeVisible();
  await expect(page.locator("[data-app-failure]")).toHaveCount(0);
  expect(await page.evaluate(() => typeof (window as unknown as { agentop?: unknown }).agentop)).toBe("object");
  expect(await page.evaluate(() => localStorage.getItem("agentop.layout.backup"))).toBe(kept);
  // The service's own layout still has the session; the app shows it again.
  await expect(page.getByRole("tab", { name: /demo/ })).toBeVisible();
});

test("a reset that follows an app failure never writes the old layout back, and an empty reset keeps earlier copies", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  await savedLayout(page, s);
  await page.evaluate(() => { localStorage.setItem("agentop.selected", '{"c":"x"}'); window.name = "e2e-break-app"; });
  await page.reload();
  const screen = page.locator("[data-app-failure]");
  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  await expect(screen).toContainText("were cleared");
  // With the old store still in memory only Reload is honest, and nothing is written back meanwhile.
  await expect(screen.getByRole("button", { name: "Retry" })).toHaveCount(0);
  await expect(screen.getByRole("button", { name: "Clear saved tabs" })).toHaveCount(0);
  await page.waitForTimeout(2500);
  expect((await layoutOf(page, s)).browser["agentop.selected"]).toBeNull();
  const first = JSON.parse((await page.evaluate(() => localStorage.getItem("agentop.layout.backup")))!);
  expect(first.copies).toHaveLength(1);

  // Another visit, with nothing saved: the reset has nothing to copy and keeps what was copied before.
  await page.evaluate(() => { window.name = "e2e-break-app"; });
  await page.reload();
  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  await expect(screen).toContainText("nothing was cleared");
  expect(JSON.parse((await page.evaluate(() => localStorage.getItem("agentop.layout.backup")))!)).toEqual(first);

  // A later visit with new saved tabs adds a second copy beside the first.
  await page.evaluate(() => { localStorage.setItem("agentop.splits", '{"c":{"sessions":0.4}}'); window.name = "e2e-break-app"; });
  await page.reload();
  await screen.getByRole("button", { name: /reset saved tabs/ }).click();
  await screen.getByRole("button", { name: "Clear saved tabs" }).click();
  const both = JSON.parse((await page.evaluate(() => localStorage.getItem("agentop.layout.backup")))!);
  expect(both.copies).toHaveLength(2);
  expect(both.copies[1]).toEqual(first.copies[0]);
});

const BAD_VALUES = ["null", "[null]", '{"x":null}', '{"c":{"sessions":null}}', '"text"', "5", "[]"];

test("a malformed value in any saved layout key is ignored, the app still loads, and nothing is rewritten by loading", async ({ page }) => {
  test.setTimeout(180_000);
  await open(page);
  for (const key of LAYOUT_KEYS) {
    for (const value of BAD_VALUES) {
      await page.evaluate(([k, v]) => localStorage.setItem(k!, v!), [key, value]);
      const errors: string[] = [];
      const onError = (error: Error) => errors.push(error.message);
      page.on("pageerror", onError);
      await page.reload();
      await expect(page.locator(".link-connected"), `${key}=${value}`).toBeVisible();
      await page.waitForTimeout(500);
      page.off("pageerror", onError);
      expect(errors, `${key}=${value}`).toEqual([]);
      expect(await page.locator("[data-app-failure], [data-failure]").count(), `${key}=${value}`).toBe(0);
      expect(await page.evaluate((k) => localStorage.getItem(k!), key), `${key}=${value} was rewritten`).toBe(value);
      await page.evaluate((k) => localStorage.removeItem(k!), key);
    }
  }
});

test("a malformed service layout file shows the defaults, keeps the file, and does not blank the page", async ({ page }) => {
  const s = await open(page);
  const file = join(s.root, "state/projects/default/.project/layout.json");
  mkdirSync(join(s.root, "state/projects/default/.project"), { recursive: true });
  const variants = [
    "null", "[]", '"x"', "5", '{"version":1}', '{"version":1,"mid-panel":null,"left-panel":null,"right-panel":null,"focused":null}',
    '{"version":1,"mid-panel":{"left":null,"right":5},"left-panel":5,"right-panel":[]}',
    '{"version":1,"mid-panel":{"left":{"open":true,"tabs":[null,5,{"id":null,"content":null},{"id":"a","content":{"kind":"status"}}],"active":"zz"},"right":{"tabs":"x"}}}',
  ];
  for (const text of variants) {
    writeFileSync(file, text);
    await page.reload();
    await expect(page.locator(".link-connected"), text).toBeVisible();
    await page.waitForTimeout(700);
    expect(await page.locator("[data-app-failure], [data-failure]").count(), text).toBe(0);
    // The service itself moves aside a file that is not a JSON object; any object stays as written.
    if (text.startsWith("{")) expect(readFileSync(file, "utf8"), `${text} was rewritten`).toBe(text);
  }
});

test("a dialog that fails to open is a notice over the page: no pane changes size, and it is reachable from the keyboard", async ({ page }) => {
  const s = await open(page);
  await startSessionFromForm(page, { cwd: join(s.root, "project"), name: "demo" });
  const boxes = () => page.evaluate(() => [".sidebar", ".main", ".details", ".tab-group", ".xterm"].map((q) => JSON.stringify(document.querySelector(q)?.getBoundingClientRect())));
  const before = await boxes();
  await page.evaluate(() => {
    const real = HTMLDialogElement.prototype.showModal;
    (window as unknown as { fix(): void }).fix = () => { HTMLDialogElement.prototype.showModal = real; };
    HTMLDialogElement.prototype.showModal = () => { throw new Error("injected dialog failure"); };
  });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const notice = page.locator("[data-failure]");
  await expect(notice).toBeVisible();
  await expect(notice).toContainText("Settings failed to load");
  expect(await notice.evaluate((n) => getComputedStyle(n).position)).toBe("fixed");
  expect(await boxes()).toEqual(before);
  await expect(notice).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(notice.getByRole("button", { name: "Retry" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(notice.getByRole("button", { name: "Copy details" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(notice.getByRole("button", { name: "Dismiss" })).toBeFocused();
  await page.evaluate(() => (window as unknown as { fix(): void }).fix());
  await page.keyboard.press("Enter");
  await expect(notice).toHaveCount(0);
  expect(await boxes()).toEqual(before);
  // Retry brings the dialog back once the cause is gone.
  await page.evaluate(() => {
    HTMLDialogElement.prototype.showModal = () => { throw new Error("again"); };
  });
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(notice).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(notice).toHaveCount(0);
  expect(await boxes()).toEqual(before);
  await typeInTerminal(page, "still-here");
});
