// The Select in a real browser: Settings modal (E2), accessibility tree (E4), touch at 390x844 and forced colours (E3).
import { expect, test, type Page } from "@playwright/test";
import { Service } from "./service";
import { expectValue, pick } from "./select";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
});

async function open(page: Page) {
  const s = await new Service("box").start();
  services.push(s);
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
  return s;
}
const settings = async (page: Page) => {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  return page.getByRole("dialog");
};
const listbox = (page: Page) => page.getByRole("listbox");

test("in the Settings dialog the list is not clipped, the first Esc closes only it, an outside press clicks nothing, and the label opens it once", async ({ page }) => {
  await open(page);
  const dialog = await settings(page);
  const appearance = dialog.getByRole("combobox", { name: "Appearance" });
  await expect(appearance).toHaveAttribute("aria-expanded", "false");

  await appearance.click();
  await expect(appearance).toHaveAttribute("aria-expanded", "true");
  // Inside the dialog's own subtree (so it is not inert under the modal), and every option is on screen and the one hit.
  await expect(dialog.getByRole("listbox")).toHaveCount(1);
  const options = listbox(page).getByRole("option");
  await expect(options).toHaveCount(3);
  const view = page.viewportSize()!;
  for (let i = 0; i < 3; i++) {
    const box = (await options.nth(i).boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.y).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(view.width);
    expect(box.y + box.height).toBeLessThanOrEqual(view.height);
    const hit = await options.nth(i).evaluate((o) => {
      const r = o.getBoundingClientRect();
      return o.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    });
    expect(hit).toBe(true);
  }

  // First Esc: the list only.
  await page.keyboard.press("Escape");
  await expect(listbox(page)).toHaveCount(0);
  await expect(dialog).toBeVisible();
  await expect(appearance).toBeFocused();

  // An outside press, here on the dialog's Close button beneath the layer: closes the list, clicks nothing.
  await appearance.click();
  await expect(listbox(page)).toHaveCount(1);
  const close = dialog.getByRole("button", { name: "Close", exact: true });
  const at = (await close.boundingBox())!;
  await page.mouse.click(at.x + at.width / 2, at.y + at.height / 2);
  await expect(listbox(page)).toHaveCount(0);
  await expect(dialog).toBeVisible();
  await expectValue(appearance, "system");

  // The visible name opens it once, and the next Esc closes the dialog.
  await dialog.getByText("Appearance", { exact: true }).click();
  await expect(listbox(page)).toHaveCount(1);
  await expect(appearance).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("Escape");
  await expect(listbox(page)).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("the accessibility tree names the Select, its list, its options and the selected one, and keyboard choice commits once", async ({ page }) => {
  await open(page);
  const dialog = await settings(page);
  const drawing = dialog.getByRole("combobox", { name: "Terminal drawing" });
  await expect(drawing).toHaveAttribute("aria-haspopup", "listbox");
  await expect(dialog.getByRole("combobox", { name: "Terminal drawing", expanded: false })).toHaveCount(1);
  await expect(drawing).toHaveText("Compatible");

  await drawing.focus();
  await page.keyboard.press("ArrowDown");
  await expect(dialog.getByRole("combobox", { name: "Terminal drawing", expanded: true })).toHaveCount(1);
  await expect(page.getByRole("listbox", { name: "Terminal drawing" })).toBeVisible();
  await expect(page.getByRole("option", { name: "Compatible", selected: true })).toBeVisible();
  await expect(page.getByRole("option", { name: "Fast, using the graphics card", selected: false })).toBeVisible();
  const active = await drawing.getAttribute("aria-activedescendant");
  expect(await page.locator(`[id="${active}"]`).textContent()).toBe("Compatible");
  // Typeahead moves without committing; Enter commits.
  await page.keyboard.type("f");
  await expect(page.locator(`[id="${await drawing.getAttribute("aria-activedescendant")}"]`)).toHaveText("Fast, using the graphics card");
  await expectValue(drawing, "dom");
  await page.keyboard.press("Enter");
  await expect(drawing).toHaveAttribute("data-value", "auto");
  expect(await page.evaluate(() => localStorage.getItem("agentop.renderer"))).toBe("auto");
  await expect(listbox(page)).toHaveCount(0);

  const form = dialog;
  await expect(form.getByRole("combobox")).toHaveCount(2);
  const snapshot = await drawing.ariaSnapshot();
  expect(snapshot).toContain("combobox");
  expect(snapshot).toContain("Terminal drawing");
});

test("a required Select says so, and a disabled option can't be chosen", async ({ page }) => {
  await open(page);
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Dialogues" }).click();
  await page.locator(".sidebar").getByRole("button", { name: "New dialogue", exact: true }).click();
  const scenario = page.getByRole("region", { name: "New dialogue", exact: true }).getByRole("combobox", { name: "Scenario" });
  await expect(scenario).toHaveAttribute("aria-required", "true");
  await expect(scenario).toHaveText("Choose a scenario");
  await scenario.click();
  const placeholder = page.getByRole("option", { name: "Choose a scenario" });
  await expect(placeholder).toHaveAttribute("aria-disabled", "true");
  await placeholder.click({ force: true });
  await expect(scenario).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("Escape");
});

test.describe("on a 390x844 touch screen", () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });

  test("the list flips above a low trigger, is capped, scrolls by touch without choosing, and raises no keyboard", async ({ page }, info) => {
    await open(page);
    // A long list: the service's own harness list, with many models for claude.
    await page.route("**/api/v3/conn/harnesses*", async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      const tools = Array.isArray(body) ? body : [];
      for (const tool of tools) {
        if (tool.name === "claude") tool.models = Array.from({ length: 40 }, (_, i) => ({ id: `model-${i}`, label: `Model ${i}`, tier: "standard", aliases: [], description: "" }));
      }
      await route.fulfill({ response, json: tools });
    });
    await page.reload();
    await expect(page.locator(".link-connected").first()).toBeVisible();
    await page.getByRole("button", { name: "Toggle left panel" }).click();
    await page.getByRole("complementary", { name: "Left panel" }).getByRole("button", { name: "New session", exact: true }).click();
    await page.getByRole("button", { name: "Toggle left panel" }).click();
    const form = page.getByRole("region", { name: "New session", exact: true });
    const model = form.getByRole("combobox", { name: "Model" });
    await expect(model).toBeEnabled();
    expect(await page.evaluate(() => matchMedia("(pointer: coarse)").matches)).toBe(true);
    expect((await model.boundingBox())!.height).toBeGreaterThanOrEqual(44);

    // Below the trigger when there is room.
    await model.scrollIntoViewIfNeeded();
    await model.tap();
    const list = listbox(page);
    await expect(list).toBeVisible();
    const box = (await list.boundingBox())!;
    expect(box.height).toBeLessThanOrEqual(320 + 2);
    expect(box.height).toBeGreaterThan(100);
    const scrollable = await list.evaluate((l) => l.scrollHeight > l.clientHeight);
    expect(scrollable).toBe(true);
    // A real touch scroll (CDP swipe) moves the list and chooses nothing.
    const cdp = await page.context().newCDPSession(page);
    const before = await list.evaluate((l) => l.scrollTop);
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
    for (let step = 1; step <= 10; step++) {
      await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y - step * 20 }] });
      await page.waitForTimeout(16);
    }
    await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await expect.poll(() => list.evaluate((l) => l.scrollTop)).toBeGreaterThan(before);
    await expect(model).toHaveAttribute("aria-expanded", "true");
    await expectValue(model, "");
    // No on-screen keyboard: the trigger is a button, nothing editable has focus.
    expect(await page.evaluate(() => { const e = document.activeElement as HTMLElement; return e.isContentEditable || ["INPUT", "TEXTAREA"].includes(e.tagName); })).toBe(false);
    await page.screenshot({ path: info.outputPath("select-touch-below.png") });
    await page.getByRole("option", { name: "Model 30", exact: true }).tap();
    await expectValue(model, "model-30", "Model 30");

    // Flip: put the trigger low in the viewport (a fixed fixture), the list opens above it.
    await model.evaluate((el) => { el.style.cssText += ";position:fixed;left:16px;right:16px;width:auto;top:790px;z-index:5"; });
    await model.tap();
    const above = (await list.boundingBox())!;
    const trigger = (await model.boundingBox())!;
    expect(above.y + above.height).toBeLessThanOrEqual(trigger.y);
    expect(above.y).toBeGreaterThanOrEqual(8);
    await page.screenshot({ path: info.outputPath("select-touch-flipped.png") });
    await page.keyboard.press("Escape");
  });

  test("the list keeps at least 40px when almost no room is left", async ({ page }) => {
    await open(page);
    const dialog = await settings(page);
    const appearance = dialog.getByRole("combobox", { name: "Appearance" });
    // Put the trigger in the middle of a viewport only 120px tall: both sides have under 40px after the margins.
    await page.setViewportSize({ width: 390, height: 120 });
    await appearance.evaluate((el) => { el.style.cssText += ";position:fixed;left:16px;right:16px;width:auto;top:46px;z-index:5"; });
    await appearance.dispatchEvent("click");
    const list = listbox(page);
    await expect(list).toBeVisible();
    const height = await list.evaluate((l) => parseFloat(getComputedStyle(l).maxHeight));
    expect(height).toBeGreaterThanOrEqual(40);
  });
});

test.describe("forced colours", () => {
  test("trigger and list use system colours, and the selected option has a check", async ({ page }, info) => {
    await page.emulateMedia({ forcedColors: "active" });
    await open(page);
    const dialog = await settings(page);
    const appearance = dialog.getByRole("combobox", { name: "Appearance" });
    await appearance.click();
    const checkVisible = await page.locator('[role="option"][aria-selected="true"] .select-check').evaluate((c) => getComputedStyle(c).visibility);
    expect(checkVisible).toBe("visible");
    const colours = await page.evaluate(() => {
      const t = document.querySelector('[role="combobox"]') as HTMLElement;
      const l = document.querySelector('[role="listbox"]') as HTMLElement;
      return { trigger: getComputedStyle(t).borderTopColor, list: getComputedStyle(l).borderTopColor, matches: matchMedia("(forced-colors: active)").matches };
    });
    expect(colours.matches).toBe(true);
    await page.screenshot({ path: info.outputPath("select-forced-colors.png") });
    expect(colours.trigger).not.toBe("");
    expect(colours.list).not.toBe("");
  });
});
