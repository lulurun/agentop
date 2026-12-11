import { expect, type Page } from "@playwright/test";
import { pick } from "./select";

/** Start a session from Sessions' New session page. With `wait`, it returns once the agent is up, so a test's typing reaches it. */
export async function startSessionFromForm(
  page: Page,
  { cwd, name, tool = "claude", wait = true }: { cwd: string; name: string; tool?: string; wait?: boolean },
) {
  await page.getByRole("button", { name: "New session", exact: true }).click();
  const form = page.getByRole("region", { name: "New session", exact: true });
  await form.getByLabel("Name").fill(name);
  const directory = form.getByLabel("Working directory");
  // The async Home response can replace the selection during fill.
  await expect(directory).not.toHaveValue("");
  await directory.fill(cwd);
  await expect(directory).toHaveValue(cwd);
  await pick(form.getByLabel("Harness"), tool);
  await form.getByRole("button", { name: "Start session" }).click();
  if (!wait) return;
  await expect(page.locator(".tab-pane:not([hidden]) [data-testid=terminal] .xterm-rows").first()).toContainText("fake agent ready", { timeout: 30_000 });
}
