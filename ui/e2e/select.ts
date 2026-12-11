import { expect, type Locator } from "@playwright/test";

/** getByLabel also finds the open list, which carries the same name: keep the trigger only. */
const combo = (trigger: Locator) => trigger.and(trigger.page().getByRole("combobox"));
const option = (trigger: Locator, value: string) => trigger.page().locator(`[role="listbox"] [role="option"][data-value=${JSON.stringify(value)}]`);

/** Open a Select, click the option with this value, and check that it closed and now shows it. */
export async function pick(from: Locator, value: string) {
  const trigger = combo(from);
  await trigger.click();
  await expect(trigger).toHaveAttribute("aria-expanded", "true");
  await option(trigger, value).click();
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
  await expect(trigger).toHaveAttribute("data-value", value);
}

/** The same by the option's visible name, for a caller that knows labels rather than values. */
export async function pickLabel(from: Locator, label: string) {
  const trigger = combo(from);
  await trigger.click();
  await trigger.page().getByRole("listbox").getByRole("option", { name: label, exact: true }).click();
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
}

/** Open a Select and read its options as "value=label", then close it with Escape. */
export async function optionsOf(from: Locator): Promise<string[]> {
  const trigger = combo(from);
  await trigger.click();
  const rows = trigger.page().getByRole("listbox").getByRole("option");
  await expect(rows.first()).toBeVisible();
  const read = await rows.evaluateAll((all) => all.map((o) => `${(o as HTMLElement).dataset.value}=${o.textContent}`));
  await trigger.press("Escape");
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
  return read;
}

/** The Select shows this value (and, when given, this visible label). */
export async function expectValue(from: Locator, value: string, label?: string) {
  const trigger = combo(from);
  await expect(trigger).toHaveAttribute("data-value", value);
  if (label !== undefined) await expect(trigger).toHaveText(label);
}
