import { expect, test, type Page } from "@playwright/test";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const viewport = { width: 1440, height: 900 };
test.use({ viewport, colorScheme: "dark" });

let service: Service;
const panels = [".header", ".sidebar", ".main", ".details"] as const;
const html = (page: Page) => page.locator("html");

function floatingTheme() {
  const guide = readFileSync(new URL("../../docs/0_10_01_ui-themes.md", import.meta.url), "utf8");
  const example = [...guide.matchAll(/^```json theme-valid\n([\s\S]*?)^```$/gm)].find(([, body]) => body.includes('"floating-bloom"'));
  if (!example) throw new Error("Floating bloom example is missing from the theme guide.");
  const theme = JSON.parse(example[1]);
  // A light canvas too, so both schemes show the gaps over a gradient.
  theme.canvas.light = {
    base: "#eaeef4",
    blooms: [{ kind: "radial", color: "#aaccfe", opacity: 100, x: 44, y: 16, width: 54, height: 62, fade: 100 }],
  };
  return theme;
}

test.beforeEach(async ({ page }) => {
  service = new Service("theme panels");
  await service.start();
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
  await page.goto(service.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
});

test.afterEach(async () => { await service.dispose(); });

async function install(page: Page, theme: object) {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByLabel("Theme file").setInputFiles({
    name: "panels.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(theme)),
  });
  const review = page.getByRole("dialog", { name: "Keep this theme?" });
  await expect(review).toBeVisible();
  await review.getByRole("button", { name: "Confirm" }).click();
  await expect(review).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(settings).toHaveCount(0);
}

async function pixel(page: Page, x: number, y: number) {
  const png = await page.screenshot({ clip: { x, y, width: 1, height: 1 }, scale: "css" });
  return page.evaluate(async (data) => {
    const image = new Image();
    image.src = "data:image/png;base64," + data;
    await image.decode();
    const context = new OffscreenCanvas(1, 1).getContext("2d")!;
    context.drawImage(image, 0, 0);
    return [...context.getImageData(0, 0, 1, 1).data].slice(0, 3);
  }, png.toString("base64"));
}

/** The bare canvas at these points: the same screenshot pixels with the app hidden. */
async function canvasAt(page: Page, points: [number, number][]) {
  await page.locator(".app").evaluate((app: HTMLElement) => { app.style.visibility = "hidden"; });
  const result = [];
  for (const [x, y] of points) result.push(await pixel(page, x, y));
  await page.locator(".app").evaluate((app: HTMLElement) => { app.style.visibility = ""; });
  return result;
}

const distance = (a: number[], b: number[]) => Math.max(...a.map((value, i) => Math.abs(value - b[i])));
const token = (page: Page, name: string) => html(page).evaluate((root, name) => {
  const hex = getComputedStyle(root).getPropertyValue(name).trim();
  return [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16));
}, name);
const boxes = (page: Page) => Promise.all(panels.map(async (selector) => {
  const locator = page.locator(selector);
  return await locator.count() ? locator.boundingBox() : null;
}));
const shots = (info: { outputPath(name: string): string }, name: string) => {
  const dir = process.env.AGENTOP_E2E_PANEL_SHOTS;
  return dir ? join(dir, name) : info.outputPath(name);
};

/**
 * The first fit after boot can use stale xterm cell metrics and refit again later, with or without a theme
 * (reproduced on e5c401a with a plain window resize). One window resize first settles them.
 */
async function settle(page: Page, count: () => number) {
  await page.setViewportSize({ width: viewport.width - 48, height: viewport.height - 36 });
  await page.waitForTimeout(1500);
  await page.setViewportSize(viewport);
  let last = -1;
  await expect.poll(async () => {
    const now = count();
    const stable = now === last;
    last = now;
    await page.waitForTimeout(400);
    return stable;
  }, { timeout: 15_000 }).toBe(true);
}

function layoutFile() {
  const path = join(service.root, "state", "projects", "default", ".project", "layout.json");
  return existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : null;
}

test("floats rounded panels over the canvas, with gaps, splitters and a single terminal refit", async ({ page }, info) => {
  const resizes: { cols: number; rows: number }[] = [];
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload !== "string") return;
      const message = JSON.parse(payload);
      if (message.type === "resize") resizes.push(message);
    });
  });
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "floating" });
  await expect(page.locator("[data-testid=terminal]").first()).toBeVisible();
  await expect.poll(() => resizes.length).toBeGreaterThan(0);
  await settle(page, () => resizes.length);
  const square = await boxes(page);
  const before = resizes.length;
  const squareSize = resizes.at(-1)!;

  await install(page, floatingTheme());
  await expect(html(page)).toHaveAttribute("data-theme-panels", "");
  await expect.poll(() => resizes.length).toBe(before + 1);
  await page.waitForTimeout(500);
  expect(resizes).toHaveLength(before + 1);
  const floatingSize = resizes.at(-1)!;
  expect(floatingSize.cols).toBeLessThan(squareSize.cols);
  expect(floatingSize.rows).toBeLessThan(squareSize.rows);

  const [header, sidebar, main, details] = (await boxes(page)).map((box) => box!);
  expect(header).toEqual({ x: 12, y: 12, width: 1416, height: 44 });
  expect(sidebar).toEqual({ x: 12, y: 68, width: 256, height: 900 - 68 - 12 });
  expect(main.x).toBe(12 + 256 + 12);
  expect(details).toEqual({ x: 1440 - 12 - 312, y: 68, width: 312, height: 900 - 68 - 12 });
  expect(main.x + main.width).toBe(details.x - 12);
  for (const selector of panels) await expect(page.locator(selector)).toHaveCSS("border-radius", "20px");
  for (const [cell, box] of [["header", header], ["left", sidebar], ["right", details]] as const) {
    const glass = page.locator(`.theme-glass [data-cell="${cell}"]`);
    expect(await glass.boundingBox()).toEqual(box);
    await expect(glass).toHaveCSS("border-radius", "20px");
  }

  // The gaps and rounded corners show the canvas; a panel's straight edge shows its fill.
  const gapPoints: [number, number][] = [[634, 62], [274, 150], [1110, 150], [6, 400], [sidebar.x + 2, sidebar.y + 2]];
  const bare = await canvasAt(page, gapPoints);
  const surface = await token(page, "--surface");
  for (const [i, [x, y]] of gapPoints.entries()) {
    const shown = await pixel(page, x, y);
    expect(distance(shown, bare[i]), `gap pixel ${x},${y}`).toBeLessThanOrEqual(24);
    if (i < 3) expect(distance(shown, surface), `gap pixel ${x},${y} is not a panel`).toBeGreaterThan(i < 2 ? 30 : 12);
  }
  expect(distance(await pixel(page, sidebar.x + 1, sidebar.y + 40), surface)).toBeLessThanOrEqual(3);

  // The terminal stays clear of the clipped corners.
  const host = (await page.locator(".terminal-host").first().boundingBox())!;
  const clip = 0.293 * 20;
  expect(host.x + host.width).toBeLessThanOrEqual(main.x + main.width - clip);
  expect(host.y + host.height).toBeLessThanOrEqual(main.y + main.height - clip);

  await page.screenshot({ path: shots(info, "panels-dark-wide.png") });
  await page.emulateMedia({ colorScheme: "light" });
  await expect(page.locator(".sidebar")).toHaveCSS("box-shadow", /rgba\(15, 23, 42, 0\.08\)/);
  expect(await boxes(page)).toEqual([header, sidebar, main, details]);
  await page.waitForTimeout(300);
  expect(resizes).toHaveLength(before + 1);
  await page.screenshot({ path: shots(info, "panels-light-wide.png") });
  await page.emulateMedia({ colorScheme: "dark" });

  // The splitter fills the gap, centred in it, and a drag moves the edge by exactly the pointer's travel.
  const leftEdge = page.getByRole("separator", { name: "Resize the left panel" });
  const edge = (await leftEdge.boundingBox())!;
  expect(edge).toEqual({ x: 12 + 256, y: 68, width: 12, height: 900 - 68 - 12 });
  await page.mouse.move(edge.x + edge.width / 2, edge.y + edge.height / 2);
  await page.mouse.down();
  await page.mouse.move(edge.x + edge.width / 2 + 40, edge.y + edge.height / 2, { steps: 8 });
  await page.mouse.up();
  await expect.poll(async () => (await page.locator(".sidebar").boundingBox())!.width).toBe(296);
  await expect.poll(() => layoutFile()?.["left-panel"]?.width).toBe(296);
  expect((await leftEdge.boundingBox())!.x).toBe(12 + 296);
  await leftEdge.focus();
  await page.keyboard.press("ArrowLeft");
  await expect(leftEdge).toHaveAttribute("aria-valuenow", "280");
  const rightEdge = page.getByRole("separator", { name: "Resize the right panel" });
  const right = (await rightEdge.boundingBox())!;
  expect(right.x).toBe(1440 - 12 - 312 - 12);
  await page.mouse.move(right.x + 6, right.y + 100);
  await page.mouse.down();
  await page.mouse.move(right.x + 6 - 30, right.y + 100, { steps: 8 });
  await page.mouse.up();
  await expect.poll(async () => (await page.locator(".details").boundingBox())!.width).toBe(342);

  // Below 900px, the standard narrow layout.
  await page.setViewportSize({ width: 899, height: 900 });
  await expect(page.locator(".app")).toHaveCSS("padding-top", "0px");
  await expect(page.locator(".header")).toHaveCSS("border-radius", "0px");
  await expect(page.locator(".splitter-left, .splitter-right")).toHaveCount(0);
  const narrow = await boxes(page);
  expect(narrow[0]).toEqual({ x: 0, y: 0, width: 899, height: 44 });
  await page.screenshot({ path: shots(info, "panels-dark-narrow.png") });
  await page.emulateMedia({ colorScheme: "light" });
  await page.screenshot({ path: shots(info, "panels-light-narrow.png") });
  await page.emulateMedia({ colorScheme: "dark" });
  const narrowResizes = resizes.length;

  await page.keyboard.press("Control+Alt+Shift+KeyR");
  await expect(html(page)).not.toHaveAttribute("data-theme-panels");
  expect(await boxes(page)).toEqual(narrow);
  await page.setViewportSize(viewport);
  await page.waitForTimeout(300);
  expect(resizes.length).toBeGreaterThan(narrowResizes);
  expect(square[0]).toEqual({ x: 0, y: 0, width: 1440, height: 44 });
});

test("removing the theme refits the terminal once and restores the square layout", async ({ page }) => {
  const resizes: string[] = [];
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload === "string" && JSON.parse(payload).type === "resize") resizes.push(payload);
    });
  });
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "floating-reset" });
  await expect.poll(() => resizes.length).toBeGreaterThan(0);
  await settle(page, () => resizes.length);
  const square = await boxes(page);
  const first = resizes.at(-1);
  const installed = resizes.length;
  await install(page, floatingTheme());
  await expect.poll(() => resizes.length).toBe(installed + 1);
  await page.waitForTimeout(500);
  const count = resizes.length;
  expect(count).toBe(installed + 1);
  await page.keyboard.press("Control+Alt+Shift+KeyR");
  await expect(html(page)).not.toHaveAttribute("data-theme-panels");
  await expect.poll(() => resizes.length).toBe(count + 1);
  await page.waitForTimeout(500);
  expect(resizes).toHaveLength(count + 1);
  expect(resizes.at(-1)).toBe(first);
  expect(await boxes(page)).toEqual(square);
});

test("access preferences, menus and dialogs, and schema-4 files with panels", async ({ page }) => {
  const theme = floatingTheme();
  const { panels: _, ...schema4 } = { ...theme, schema: 4, id: "square-bloom" };
  await install(page, schema4);
  const baseline = await boxes(page);
  await install(page, { ...schema4, id: "square-bloom-panels", panels: theme.panels });
  await expect(html(page)).not.toHaveAttribute("data-theme-panels");
  expect(await boxes(page)).toEqual(baseline);
  await expect(page.locator(".sidebar")).toHaveCSS("border-radius", "0px");

  await install(page, theme);
  await expect(html(page)).toHaveAttribute("data-theme-panels", "");
  const floating = await boxes(page);
  expect(floating[0]).toEqual({ x: 12, y: 12, width: 1416, height: 44 });

  await page.emulateMedia({ forcedColors: "active" });
  await expect(page.locator(".app")).toHaveCSS("padding-top", "0px");
  for (const selector of panels) await expect(page.locator(selector)).toHaveCSS("border-radius", "0px");
  expect(await boxes(page)).toEqual(baseline);
  await page.emulateMedia({ forcedColors: "none", reducedMotion: "reduce" });
  await expect(page.locator(".app")).toHaveCSS("padding-top", "12px");
  expect(await boxes(page)).toEqual(floating);
  await page.emulateMedia({ reducedMotion: "no-preference" });

  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-transparency", value: "reduce" }] });
  await expect(page.locator(".theme-glass")).toHaveCSS("display", "none");
  expect(await boxes(page)).toEqual(floating);
  const surface = await token(page, "--surface");
  await expect(page.locator(".sidebar")).toHaveCSS("background-color", `rgb(${surface.join(", ")})`);
  await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-transparency", value: "no-preference" }] });
  await cdp.detach();

  // The header is not clipped, so its switcher menu opens in full below it.
  await page.locator(".switcher-current").click();
  const services = page.getByRole("menu", { name: "Services" });
  await expect(services).toBeVisible();
  const menu = (await services.boundingBox())!;
  expect(menu.y + menu.height).toBeGreaterThan(floating[0]!.y + floating[0]!.height + 20);
  for (const y of [menu.y + 2, menu.y + menu.height - 2]) {
    const hit = await page.evaluate(({ x, y }) => !!document.elementFromPoint(x, y)?.closest('[role="menu"]'), { x: menu.x + menu.width / 2, y });
    expect(hit, `menu shown at y ${y}`).toBe(true);
  }
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Settings" });
  await expect(settings).toBeVisible();
  const radius = await html(page).evaluate((root) => getComputedStyle(root).getPropertyValue("--radius-xl").trim());
  await expect(settings).toHaveCSS("border-radius", radius);
  await settings.getByRole("combobox").first().click();
  const list = page.getByRole("listbox");
  await expect(list).toBeVisible();
  const listBox = (await list.boundingBox())!;
  expect(listBox.height).toBeGreaterThan(20);
  await page.keyboard.press("Escape");
});
