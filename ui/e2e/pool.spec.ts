import { expect, test, type Page } from "@playwright/test";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

const MAX_TERMINALS = 8;

/** Tickets asked for, terminal sockets opened and open, and the WebGL contexts not yet lost. */
async function counting(page: Page) {
  const tickets: string[] = [];
  const sockets: { closed: boolean }[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/auth/ticket") && request.postDataJSON()?.purpose === "terminal") tickets.push(request.url());
  });
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    const entry = { closed: false };
    sockets.push(entry);
    socket.on("close", () => { entry.closed = true; });
  });
  await page.addInitScript(() => {
    localStorage.setItem("agentop.input.mode", "terminal");
    const contexts: WebGL2RenderingContext[] = [];
    const real = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, ...args: unknown[]) {
      const context = (real as (...a: unknown[]) => unknown).apply(this, args);
      if (args[0] === "webgl2" && context && !contexts.includes(context as WebGL2RenderingContext)) contexts.push(context as WebGL2RenderingContext);
      return context;
    } as typeof real;
    Object.assign(window, { __webgl: () => contexts.filter((c) => !c.isContextLost()).length });
  });
  return {
    tickets,
    total: () => sockets.length,
    open: () => sockets.filter((s) => !s.closed).length,
    webgl: () => page.evaluate(() => (window as unknown as { __webgl(): number }).__webgl()),
  };
}

const shown = (page: Page) => page.locator(".workbench:not([hidden]) .tab-pane:not([hidden])").getByTestId("terminal");
async function feature(page: Page, name: string) {
  const button = page.getByRole("navigation", { name: "Features" }).getByRole("button", { name, exact: true });
  // The one shown is disabled.
  if (await button.isEnabled()) await button.click();
}
const leftPanel = (page: Page) => page.getByRole("complementary", { name: "Left panel" });
const clients = (s: Service) => s.tmux("list-clients", "-F", "#{client_pid}").trim().split("\n").filter(Boolean).sort();

async function start(page: Page, s: Service, name: string) {
  const cwd = join(s.root, name);
  mkdirSync(cwd);
  await startSessionFromForm(page, { cwd, name });
}

async function select(page: Page, name: string) {
  await page.getByRole("navigation", { name: "Sessions" }).getByRole("button", { name }).click();
  await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
  await expect(shown(page)).toContainText("fake agent ready", { timeout: 15_000 });
}

test("sessions of several projects are gone back to with no new ticket, socket or tmux attach", async ({ page }) => {
  test.setTimeout(120_000);
  const count = await counting(page);
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
  const s = new Service("pool-box");
  services.push(s);
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  const headers = await page.evaluate(() => ({ Authorization: `Bearer ${JSON.parse(localStorage.getItem("agentop.connections")!)[0].token}` }));
  expect((await page.request.post(`${s.url}/api/v3/plugin/relay/enable`, { headers })).ok()).toBeTruthy();
  for (const name of ["red", "blue"]) {
    const created = await page.request.post(`${s.url}/api/v3/plugin/relay/projects`, { headers, data: { name, paxton: { tool: "claude" }, fox: { tool: "claude" } } });
    expect(created.ok()).toBeTruthy();
  }
  await start(page, s, "one");
  await start(page, s, "two");

  const project = async (name: string) => {
    await leftPanel(page).getByRole("button", { name, exact: true }).click();
    await expect(page.getByRole("tab", { name: `Paxton: ${name}`, exact: true })).toBeVisible();
    await expect(shown(page)).toContainText("PAXTON_SKILL.md", { timeout: 45_000 });
    await expect(shown(page)).not.toContainText(name === "red" ? "/projects/blue" : "/projects/red");
  };
  const round = async () => {
    await feature(page, "Sessions");
    await select(page, "one");
    await select(page, "two");
    await feature(page, "Relay");
    await project("red");
    await project("blue");
    await project("red");
  };
  await round();
  await feature(page, "Sessions");
  await select(page, "one");
  const first = { tickets: count.tickets.length, sockets: count.total(), clients: clients(s) };
  expect(count.open()).toBe(4);
  expect(first.clients).toHaveLength(4);
  for (let i = 0; i < 3; i++) await round();
  expect({ tickets: count.tickets.length, sockets: count.total(), clients: clients(s) }).toEqual(first);

  // The kept terminal still takes what is typed, and no other does.
  await feature(page, "Sessions");
  await select(page, "one");
  await select(page, "two");
  await page.keyboard.type("only two\n");
  await expect(shown(page)).toContainText("got: only two");
  await select(page, "one");
  await expect(shown(page)).not.toContainText("only two");
});

test("over the budget the least recently shown are let go, and closing tabs releases theirs", async ({ page }) => {
  test.setTimeout(120_000);
  const count = await counting(page);
  const s = new Service("pool-full");
  services.push(s);
  await s.start();
  await page.goto(s.signedInUrl);
  const names = Array.from({ length: MAX_TERMINALS + 2 }, (_, i) => `n${i}`);
  const live = () => expect(page.locator(".tab-pane:not([hidden]) .terminal[data-status=live]")).toBeVisible();
  for (const name of names) {
    const cwd = join(s.root, name);
    mkdirSync(cwd);
    await startSessionFromForm(page, { cwd, name, wait: false });
    await live();
  }
  await expect.poll(count.open).toBe(MAX_TERMINALS);
  await expect.poll(() => clients(s).length).toBe(MAX_TERMINALS);
  expect(await count.webgl()).toBe(1);
  for (let round = 0; round < 3; round++) {
    for (const name of names) {
      await page.getByRole("navigation", { name: "Sessions" }).getByRole("button", { name }).click();
      await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
      await live();
      expect(await count.webgl()).toBe(1);
    }
  }
  await expect.poll(count.open).toBe(MAX_TERMINALS);
  await expect.poll(() => clients(s).length).toBe(MAX_TERMINALS);
  // Over the budget each round attaches anew; far more contexts than a browser keeps have come and gone.
  expect(count.total()).toBeGreaterThan(30);

  const tabs = page.locator(".main").getByRole("tab");
  for (let left = await tabs.count(); left > 0; left--) {
    await page.keyboard.press("Control+Shift+KeyL");
    await expect(tabs).toHaveCount(left - 1);
  }
  await expect.poll(count.open).toBe(0);
  await expect.poll(() => clients(s).length).toBe(0);
  await expect.poll(count.webgl).toBe(0);
});

test("a kept terminal keeps selection and search marks to the pane that made them", async ({ page }) => {
  test.setTimeout(120_000);
  await page.addInitScript(() => {
    localStorage.setItem("agentop.input.mode", "terminal");
    localStorage.setItem("agentop.renderer", "dom");
  });
  const s = new Service("pool-search");
  services.push(s);
  await s.start();
  await page.goto(s.signedInUrl);
  for (const name of ["one", "two", "three", "four"]) await start(page, s, name);

  const pane = page.locator(".workbench:not([hidden]) .tab-pane:not([hidden])");
  const matches = pane.locator(".xterm-find-result-decoration");
  const selection = pane.locator(".xterm-selection div");
  const form = pane.getByRole("search");
  // Marks and selection are drawn, and tmux's redraws land, a little after the pane shows.
  const settle = () => page.waitForTimeout(500);
  const to = async (name: string) => {
    await select(page, name);
    await settle();
  };
  /** Three others, and the first one's pane is gone: it comes back to a new one. */
  const awayAndBack = async () => {
    for (const name of ["two", "three", "four"]) await to(name);
    await to("one");
  };
  const search = async () => {
    await pane.getByRole("button", { name: "Search", exact: true }).click();
    await form.getByLabel("Search terminal").fill("fake agent");
    await expect(form.getByRole("status")).toHaveText(/1 of \d+/);
    await expect(matches).not.toHaveCount(0);
  };
  const drag = async () => {
    const line = (await pane.locator(".xterm-rows > div", { hasText: "fake agent ready" }).first().boundingBox())!;
    await page.keyboard.down("Shift");
    await page.mouse.move(line.x + 2, line.y + line.height / 2);
    await page.mouse.down();
    await page.mouse.move(line.x + 90, line.y + line.height / 2, { steps: 5 });
    await page.mouse.up();
    await page.keyboard.up("Shift");
    await expect(selection).not.toHaveCount(0);
  };

  await to("one");
  await search();
  await to("two");
  await expect(matches).toHaveCount(0);
  await to("one");
  await expect(form.getByRole("status")).toHaveText(/1 of \d+/);
  await expect(matches).not.toHaveCount(0);

  await awayAndBack();
  await expect(form).toHaveCount(0);
  await expect(matches).toHaveCount(0);
  await expect(selection).toHaveCount(0);

  await search();
  await form.getByRole("button", { name: "Close search" }).click();
  await to("two");
  await to("one");
  await expect(matches).toHaveCount(0);

  await drag();
  await to("two");
  await expect(selection).toHaveCount(0);
  await to("one");
  await expect(selection).not.toHaveCount(0);
  await awayAndBack();
  await expect(selection).toHaveCount(0);

  await page.keyboard.type("after return\n");
  await expect(shown(page)).toContainText("got: after return");
  await to("two");
  await expect(shown(page)).not.toContainText("after return");
});
