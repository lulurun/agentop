import { expect, test, type Page } from "@playwright/test";
import { join } from "node:path";
import { twoAreasOpenNew } from "./areas";
import { Service } from "./service";
import { startSessionFromForm } from "./start";
import { glassTheme } from "./theme-fixtures";

const viewport = { width: 1280, height: 800 };
test.use({ viewport, colorScheme: "dark" });

let service: Service;
const html = (page: Page) => page.locator("html");
const glass = (page: Page) => page.locator(".theme-glass");
const cell = (page: Page, panel: string) => glass(page).locator(`[data-cell="${panel}"]`);
const side = (page: Page) => page.locator(".sidebar");
const surface = (page: Page) => html(page).evaluate((root) => {
  const hex = getComputedStyle(root).getPropertyValue("--surface").trim();
  return `rgb(${[1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16)).join(", ")})`;
});

const canvasStyle = (page: Page) => page.locator("body").evaluate((body) => {
  const style = getComputedStyle(body, "::before");
  return {
    position: style.position,
    content: style.content,
    backgroundColor: style.backgroundColor,
    backgroundImage: style.backgroundImage,
    transitionDuration: style.transitionDuration,
    animationName: style.animationName,
  };
});

test.beforeEach(async ({ page }) => {
  service = new Service("theme canvas");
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
    name: "canvas.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(theme)),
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
    return [...context.getImageData(0, 0, 1, 1).data];
  }, png.toString("base64"));
}

test("paints bloom pixels under the workbench and dialogs with opaque fallbacks", async ({ page }, info) => {
  const fixture = glassTheme();
  const palettes = {
    dark: { base: "#05070b", color: "#1d4fa8", fill: "#12161f99" },
    light: { base: "#eaeef4", color: "#aaccfe", fill: "#ffffffb0" },
  };
  const schemes = ["dark", "light"] as const;
  const bloom = { kind: "radial", opacity: 100, x: 55, y: 38, width: 100, height: 100, fade: 100 };
  const canvas = Object.fromEntries(schemes.map((scheme) => {
    const { base, color, fill } = palettes[scheme];
    return [scheme, { base, blooms: [{ ...bloom, color }], glass: { ...fixture.canvas[scheme]?.glass, tabs: fill, main: fill, dialog: fill } }];
  }));
  await install(page, {
    ...fixture, schema: 4, id: "workbench-bloom-pixels", name: "Workbench bloom pixels", canvas,
    dark: { ...fixture.dark, quiet: "#c6cfe0", action: "#b0d0ff", failed: "#fb9188" },
    light: { ...fixture.light, quiet: "#3c4552", action: "#163d8b" },
  });
  await twoAreasOpenNew(page);
  const main = page.getByRole("main");
  const tabs = page.locator(".workbench:visible .tab-bar");
  const body = page.locator(".workbench:visible .tab-body");
  const settings = page.getByRole("dialog", { name: "Settings" });
  const cdp = await page.context().newCDPSession(page);
  const reducedTransparency = (value: string) => cdp.send("Emulation.setEmulatedMedia", {
    features: [{ name: "prefers-reduced-transparency", value }],
  });
  const rgb = (hex: string) => [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16));
  const point = async (selector: typeof tabs, edgeX: number, edgeY: number) => {
    const { x, y, width, height } = (await selector.boundingBox())!;
    return [Math.floor(edgeX < 0 ? x + width + edgeX : x + edgeX), Math.floor(edgeY < 0 ? y + height + edgeY : y + edgeY)] as const;
  };
  const shot = async (name: string) => {
    const dir = process.env.AGENTOP_E2E_CANVAS_SHOTS;
    await page.screenshot({ path: dir ? join(dir, name) : info.outputPath(name) });
  };

  for (const scheme of schemes) {
    await page.emulateMedia({ colorScheme: scheme });
    const { base, color, fill } = palettes[scheme];
    await expect(tabs).toHaveCSS("background-color", /^rgba\(/);
    await expect(body).toHaveCSS("background-color", /^rgba\(/);
    const samples = [
      { point: await point(tabs, -30, 16), fallback: "surface" },
      { point: await point(body, -60, -85), fallback: "term-bg" },
    ];
    await shot(`workbench-glass-${scheme}.png`);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await expect(settings).toBeVisible();
    const dialog = { point: await point(settings, 10, 48), fallback: "surface" };
    await shot(`workbench-dialog-${scheme}.png`);

    const alpha = parseInt(fill.slice(7), 16) / 255;
    const flat = rgb(base).map((channel, i) => channel * (1 - alpha) + rgb(fill)[i] * alpha);
    const checkBloom = async ({ point: [x, y] }: typeof dialog) => {
      const coverage = 1 - Math.hypot((x + .5) / viewport.width - bloom.x / 100, (y + .5) / viewport.height - bloom.y / 100);
      const expected = flat.map((value, i) => value + (rgb(color)[i] - rgb(base)[i]) * coverage * (1 - alpha));
      const shown = await pixel(page, x, y);
      expect(shown[3]).toBe(255);
      for (const [i, channel] of shown.slice(0, 3).entries()) {
        expect(Math.abs(channel - expected[i]), `${scheme} pixel at (${x}, ${y}) was ${shown}`).toBeLessThanOrEqual(2);
      }
      expect(Math.abs(shown[0] - flat[0]) + Math.abs(shown[2] - flat[2])).toBeGreaterThan(8);
    };
    await checkBloom(dialog);
    await page.keyboard.press("Escape");
    await expect(settings).toHaveCount(0);
    for (const sample of samples) await checkBloom(sample);

    const checkOpaque = async ({ point: [x, y], fallback }: typeof dialog) => {
      const token = await html(page).evaluate((root, name) => getComputedStyle(root).getPropertyValue(`--${name}`).trim(), fallback);
      expect(await pixel(page, x, y)).toEqual([...rgb(token), 255]);
    };
    await reducedTransparency("reduce");
    for (const sample of samples) await checkOpaque(sample);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await expect(settings).toBeVisible();
    await checkOpaque({ ...dialog, point: await point(settings, 10, 48) });
    await page.keyboard.press("Escape");
    await reducedTransparency("no-preference");
  }
  await cdp.detach();

  await page.emulateMedia({ forcedColors: "active" });
  await expect(tabs).toHaveCSS("background-color", /^rgb\(/);
  await expect(body).toHaveCSS("background-color", /^rgba\(\d+, \d+, \d+, 0\)$/);
  await expect(main).toHaveCSS("background-color", /^rgb\(/);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(settings).toHaveCSS("background-image", "none");
  await expect(settings).toHaveCSS("background-color", /^rgb\(/);
  await page.emulateMedia({ forcedColors: "none" });
  await expect(settings).toHaveCSS("background-image", /radial-gradient/);

  const simulatedUnsupported = await page.evaluate(() => {
    for (const sheet of document.styleSheets) {
      for (const media of sheet.cssRules) {
        if (!(media instanceof CSSMediaRule)) continue;
        for (const [index, rule] of Array.from(media.cssRules).entries()) {
          if (!(rule instanceof CSSSupportsRule) || !rule.conditionText.includes("backdrop-filter") || !rule.cssText.includes(".tab-bar")) continue;
          const styles = Array.from(rule.cssRules, (child) => child.cssText).join("");
          media.deleteRule(index);
          media.insertRule(`@supports (backdrop-filter: unsupported) {${styles}}`, index);
          return true;
        }
      }
    }
    return false;
  });
  expect(simulatedUnsupported).toBe(true);
  await expect(settings).toHaveCSS("background-image", "none");
  await expect(settings).toHaveCSS("background-color", await surface(page));
  await expect(tabs).toHaveCSS("background-color", await surface(page));
  await expect(main).toHaveCSS("background-color", /^rgb\(/);
});

test("paints the canvas and composites the translucent fill over known pixels", async ({ page }) => {
  const fixture = glassTheme();
  const dark = { base: "#000000", blooms: [], glass: { left: "#30303080" } };
  await install(page, { ...fixture, canvas: { dark } });
  await expect(cell(page, "left")).toHaveCSS("background-color", /^rgba\(48, 48, 48, 0\.5\d*\)$/);
  await expect(cell(page, "left")).toHaveCSS("backdrop-filter", "none");
  await expect(side(page)).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  expect(await canvasStyle(page)).toMatchObject({
    position: "fixed", backgroundColor: "rgb(0, 0, 0)", backgroundImage: "none",
    transitionDuration: "0s", animationName: "none",
  });
  const expectPixel = async (y: number, rgb: number, tolerance: number) => {
    const [r, g, b, alpha] = await pixel(page, 30, y);
    expect(alpha).toBe(255);
    for (const channel of [r, g, b]) {
      expect(Math.abs(channel - rgb), `pixel at (30, ${y}) was rgb(${r}, ${g}, ${b}), expected ${rgb}`).toBeLessThanOrEqual(tolerance);
    }
  };
  await expectPixel(760, 24, 1);

  const gradient = { ...dark, blooms: [{ kind: "linear", color: "#242424", opacity: 100, angle: 0, fade: 100 }] };
  await install(page, { ...fixture, id: "pixel-gradient", canvas: { dark: gradient } });
  expect((await canvasStyle(page)).backgroundImage).toContain("linear-gradient");
  await expectPixel(760, 41, 2);
  await expectPixel(360, 34, 2);
});

test("renders Glass bloom in dark and light with isolated backdrop blur", async ({ page }, info) => {
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "glass-bloom" });
  await install(page, glassTheme());
  await expect(html(page)).toHaveAttribute("data-theme-canvas", "");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await expect.poll(async () => (await canvasStyle(page)).backgroundImage)
      .toContain(scheme === "dark" ? "radial-gradient" : "linear-gradient");
    await expect.poll(async () => (await canvasStyle(page)).backgroundColor)
      .toBe(scheme === "dark" ? "rgb(7, 9, 13)" : "rgb(238, 242, 248)");
    for (const panel of ["header", "left", "right"]) {
      const layer = cell(page, panel);
      await expect(layer).toHaveCSS("background-color", /^rgba\(\d+, \d+, \d+, 0\.\d+\)$/);
      await expect(layer).toHaveCSS("backdrop-filter", "blur(16px)");
      await expect(layer).toHaveCSS("transition-duration", "0s");
      await expect(layer).toHaveCSS("animation-name", "none");
    }
    for (const selector of [".header", ".sidebar", ".details", ".main"]) {
      await expect(page.locator(selector)).toHaveCSS("backdrop-filter", "none");
    }
    const name = `glass-bloom-${scheme}.png`;
    const dir = process.env.AGENTOP_E2E_CANVAS_SHOTS;
    await page.screenshot({ path: dir ? join(dir, name) : info.outputPath(name) });
  }
});

test("keeps existing geometry and positions fixed layers in the viewport", async ({ page }) => {
  const resizes: string[] = [];
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload === "string" && JSON.parse(payload).type === "resize") resizes.push(payload);
    });
  });
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "glass-geometry" });
  await expect.poll(() => resizes.length).toBeGreaterThan(0);
  const selectors = [".header", ".sidebar", ".main", ".details", ".tab-bar", "[data-testid=terminal]"];
  for (const selector of selectors) await expect(page.locator(selector).first()).toBeVisible();
  const boxes = () => Promise.all(selectors.map((selector) => page.locator(selector).first().boundingBox()));
  const { canvas, ...opaque } = glassTheme();
  await install(page, { ...opaque, schema: 1, id: "opaque-geometry" });
  const before = await boxes();
  const resizeCount = resizes.length;
  await install(page, { ...opaque, canvas });
  expect(await boxes()).toEqual(before);
  for (const [i, panel] of ["header", "left", "right"].entries()) {
    const selector = [".header", ".sidebar", ".details"][i];
    expect(await cell(page, panel).boundingBox()).toEqual(await page.locator(selector).boundingBox());
  }

  await page.locator(".switcher-current").click();
  await expect(page.getByRole("menu", { name: "Services" })).toBeVisible();
  expect(await page.locator(".switcher-dismiss").boundingBox()).toEqual({ x: 0, y: 0, ...viewport });
  await page.keyboard.press("Escape");

  const row = page.getByRole("navigation", { name: "Sessions", exact: true }).getByRole("button", { name: /glass-geometry/ });
  const bounds = (await row.boundingBox())!;
  const x = Math.floor(bounds.x) + 12;
  const y = Math.floor(bounds.y) + 12;
  await page.mouse.click(x, y, { button: "right" });
  const menu = page.getByRole("menu");
  await expect(menu).toBeVisible();
  expect(await menu.boundingBox()).toMatchObject({ x, y });
  expect(resizes).toHaveLength(resizeCount);
});

test("uses opaque panel fills for access preferences, drawers and missing schemes", async ({ page }) => {
  const fixture = glassTheme();
  await install(page, { ...fixture, canvas: { dark: fixture.canvas.dark } });
  await expect(glass(page)).toHaveCSS("display", "grid");

  await page.emulateMedia({ forcedColors: "active" });
  await expect(glass(page)).toHaveCSS("display", "none");
  expect((await canvasStyle(page)).content).toBe("none");
  await page.emulateMedia({ forcedColors: "none" });

  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-transparency", value: "reduce" }] });
  await expect(glass(page)).toHaveCSS("display", "none");
  await expect(side(page)).toHaveCSS("background-color", await surface(page));
  expect((await canvasStyle(page)).backgroundImage).toContain("radial-gradient");
  await cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-transparency", value: "no-preference" }] });
  await expect(glass(page)).toHaveCSS("display", "grid");
  await cdp.detach();

  await page.setViewportSize({ ...viewport, width: 899 });
  const left = page.getByRole("button", { name: "Toggle left panel" });
  if (await left.getAttribute("aria-pressed") === "false") await left.click();
  await expect(glass(page)).toHaveCSS("display", "none");
  await expect(side(page)).toHaveCSS("background-color", await surface(page));
  expect((await canvasStyle(page)).content).toBe("none");
  await page.setViewportSize({ ...viewport, width: 900 });
  await expect(glass(page)).toHaveCSS("display", "grid");
  await expect(side(page)).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");

  await page.emulateMedia({ colorScheme: "light" });
  await expect(side(page)).toHaveCSS("background-color", "rgb(251, 253, 255)");
  await expect(side(page)).toHaveCSS("border-right-color", "rgb(238, 242, 248)");
  expect((await canvasStyle(page)).backgroundImage).toBe("none");
});

test("restores canvas after validation and clears it through both recovery paths", async ({ page }) => {
  await install(page, glassTheme());
  await expect(html(page)).toHaveAttribute("data-theme-canvas", "");
  const mainScript = /\/assets\/index-[^/]+\.js$/;
  let loadApp!: () => void;
  const appAllowed = new Promise<void>((resolve) => { loadApp = resolve; });
  await page.route(mainScript, async (route) => {
    await appAllowed;
    await route.continue();
  });
  try {
    await page.reload({ waitUntil: "commit" });
    await expect.poll(() => surface(page)).toBe("rgb(22, 27, 38)");
    await expect(html(page)).not.toHaveAttribute("data-theme-canvas");
    expect((await canvasStyle(page)).content).toBe("none");
  } finally {
    loadApp();
  }
  await expect(html(page)).toHaveAttribute("data-theme-canvas", "");
  await page.unroute(mainScript);

  const safe = await page.context().newPage();
  await safe.goto(service.url + "/?theme=default");
  await expect(safe.locator(".link-connected").first()).toBeVisible();
  await expect(html(safe)).not.toHaveAttribute("data-theme-canvas");
  await expect(glass(safe)).toHaveCSS("display", "none");
  await safe.close();

  await page.keyboard.press("Control+Alt+Shift+KeyR");
  await expect(html(page)).not.toHaveAttribute("data-theme-canvas");
  await expect(glass(page)).toHaveCSS("display", "none");
});
