import { expect, test, type Page } from "@playwright/test";
import { Service } from "./service";

let service: Service;
test.beforeEach(async () => { service = await new Service("private-host-name").start(); });
test.afterEach(async () => { await service.dispose(); });

const section = (page: Page) => page.getByRole("region", { name: "Diagnostics", exact: true });

async function openStatus(page: Page) {
  await page.goto(service.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: /status$/ }).click();
  await expect(section(page)).toBeVisible();
}

test("diagnostics are read only while shown, and copy as the text on screen with nothing private", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  let asked = 0;
  page.on("request", (r) => { if (r.url().endsWith("/conn/diagnostics")) asked += 1; });
  await openStatus(page);
  await page.waitForTimeout(1000);
  expect(asked).toBe(0);

  const toggle = section(page).getByRole("button", { name: "Show diagnostics" });
  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(section(page).getByRole("region", { name: "Service process" })).toContainText("Memory");
  await expect(section(page)).toContainText("GET /conn/info");
  await expect(section(page)).toContainText(/over the last \d+ s/, { timeout: 15_000 });
  await section(page).getByRole("button", { name: "Copy as text" }).click();
  await expect(section(page).getByRole("status")).toHaveText("Copied");
  const text = await page.evaluate(() => navigator.clipboard.readText());
  expect(text).toMatch(/Memory: \d+\.\d MB/);
  expect(text).toContain("Looking at sessions: ");
  for (const secret of [service.token, service.name, service.root, String(service.port), "127.0.0.1"]) expect(text).not.toContain(secret);

  await section(page).getByRole("button", { name: "Hide diagnostics" }).click();
  const before = asked;
  await page.waitForTimeout(6_000);
  expect(asked).toBe(before);
});

test("diagnostics fit a phone, in light and dark", async ({ page }, info) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await openStatus(page);
  await section(page).getByRole("button", { name: "Show diagnostics" }).click();
  await expect(section(page)).toContainText("GET /conn/info");
  const first = section(page).getByRole("region", { name: "Service process" });
  const shoot = async (name: string) => {
    await first.evaluate((e) => e.scrollIntoView({ block: "start" }));
    await expect(first).toBeInViewport();
    await page.screenshot({ path: info.outputPath(`${name}.png`) });
  };
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    const view = page.getByRole("region", { name: "Status", exact: true });
    expect(await view.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await shoot(`phone-${scheme}`);
    // Not under a panel.
    await section(page).getByRole("button", { name: "Copy as text" }).click({ trial: true });
  }
  await page.setViewportSize({ width: 1360, height: 820 });
  await shoot("wide");
});
