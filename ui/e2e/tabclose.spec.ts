// The × of an inactive tab: hidden by opacity, so it must not take a touch tap (E16).
import { expect, test, type Page } from "@playwright/test";
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];

test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    localStorage.setItem("agentop.input.mode", "terminal");
  });
});

async function sessions(page: Page, names: string[]) {
  const s = await new Service("box").start();
  services.push(s);
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
  for (const name of names) {
    const cwd = join(s.root, name);
    mkdirSync(cwd);
    await startSessionFromForm(page, { cwd, name });
    await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
  }
  return s;
}

const tab = (page: Page, name: string) => page.locator(".main").getByRole("tab", { name, exact: true });
const cross = (page: Page, name: string) => page.locator(".main").getByRole("button", { name: `Close ${name}`, exact: true });
const names = (page: Page) => page.locator(".main").getByRole("tab").allTextContents();

/** Whether a press at the centre of the × lands on it. */
const hittable = (page: Page, name: string) =>
  cross(page, name).evaluate((close) => {
    const r = close.getBoundingClientRect();
    return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === close;
  });

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true, isMobile: true });

  test("a tap on an inactive tab, even where its hidden × is, selects it and closes nothing", async ({ page }) => {
    test.setTimeout(120_000);
    await sessions(page, ["alpha", "beta"]);
    expect(await page.evaluate(() => ({ hover: matchMedia("(hover: none)").matches, coarse: matchMedia("(pointer: coarse)").matches }))).toEqual({ hover: true, coarse: true });
    await expect(tab(page, "beta")).toHaveAttribute("aria-selected", "true");
    await expect(cross(page, "alpha")).toHaveCSS("opacity", "0");
    await expect(cross(page, "alpha")).toHaveCSS("pointer-events", "none");
    expect(await hittable(page, "alpha")).toBe(false);
    expect(await hittable(page, "beta")).toBe(true);
    const box = (await cross(page, "alpha").boundingBox())!;
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
    // It lands on the tab's own box, not on the hidden ×: the tab is selected and nothing closes (before the fix, alpha closed).
    await expect(tab(page, "alpha")).toHaveAttribute("aria-selected", "true");
    await page.waitForTimeout(300);
    expect(await names(page)).toEqual(expect.arrayContaining(["alpha", "beta"]));
    await expect(cross(page, "alpha")).toHaveCount(1);
    // And a tap on the label of the other tab selects that one.
    await tab(page, "beta").tap();
    await expect(tab(page, "beta")).toHaveAttribute("aria-selected", "true");
    await tab(page, "alpha").tap();
    await expect(tab(page, "alpha")).toHaveAttribute("aria-selected", "true");
    // The active tab's × is visible and closes.
    expect(await hittable(page, "alpha")).toBe(true);
    await cross(page, "alpha").tap();
    await expect(tab(page, "alpha")).toHaveCount(0);
    await expect(tab(page, "beta")).toHaveCount(1);
  });
});

test("on a hovering device, hover reveals the ×, and every other way to close a tab still works", async ({ page }) => {
  test.setTimeout(240_000);
  await sessions(page, ["a1", "a2", "a3", "a4", "a5"]);
  expect(await page.evaluate(() => matchMedia("(hover: hover)").matches)).toBe(true);

  await expect(cross(page, "a1")).toHaveCSS("opacity", "0");
  expect(await hittable(page, "a1")).toBe(false);
  // Mouse: hover then click.
  await tab(page, "a1").hover();
  await expect(cross(page, "a1")).toHaveCSS("opacity", "1");
  expect(await hittable(page, "a1")).toBe(true);
  await cross(page, "a1").click();
  await expect(tab(page, "a1")).toHaveCount(0);

  // Keyboard: focus reaches the hidden ×, shows it, and Enter closes.
  await tab(page, "a2").focus();
  await page.keyboard.press("Tab");
  await expect(cross(page, "a2")).toBeFocused();
  await expect(cross(page, "a2")).toHaveCSS("opacity", "1");
  expect(await hittable(page, "a2")).toBe(true);
  await page.keyboard.press("Enter");
  await expect(tab(page, "a2")).toHaveCount(0);

  // Middle click on the label.
  await tab(page, "a3").click({ button: "middle" });
  await expect(tab(page, "a3")).toHaveCount(0);

  // Context menu Close.
  await tab(page, "a4").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Close", exact: true }).click();
  await expect(tab(page, "a4")).toHaveCount(0);

  // Ctrl+Shift+L closes the active tab.
  await expect(tab(page, "a5")).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Control+Shift+L");
  await expect(tab(page, "a5")).toHaveCount(0);
});
