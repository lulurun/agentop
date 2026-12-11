import { expect, type Page } from "@playwright/test";

/** One area: no tab opens by default (the pinned start buffer went in bc55477), so the New session button opens one. */
export async function twoAreasOpenNew(page: Page) {
  const create = page.getByRole("button", { name: "New session", exact: true });
  // On a narrow screen the left panel is an overlay, closed until its toggle opens it.
  const overlay = (await create.count()) === 0;
  if (overlay) await page.getByRole("button", { name: "Toggle left panel", exact: true }).click();
  await create.click();
  if (overlay && (await page.locator(".sidebar").count()) > 0) await page.getByRole("button", { name: "Toggle left panel", exact: true }).click();
  await expect(page.locator(".sidebar")).toHaveCount(overlay ? 0 : 1);
  await expect(page.getByRole("tab", { name: "New session", exact: true })).toBeVisible();
}

/** Sessions with two areas: the New session tab on the left (opened from its button, as nothing opens by default), Status on the right. */
export async function twoAreas(page: Page) {
  const newTab = page.getByRole("tab", { name: "New session", exact: true });
  if ((await newTab.count()) === 0) await twoAreasOpenNew(page);
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: /status$/ }).click();
  await page.getByRole("tab", { name: "Status" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  await expect(page.locator(".workbench[data-areas='2']")).toBeVisible();
}

