import { expect, test } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

const services: Service[] = [];
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });

test("a Worker at a trust question, then gone, shows in the app and is told to Fox once per change", async ({ page }, info) => {
  test.setTimeout(240_000);
  const s = new Service("relay-health");
  services.push(s);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true } }));
  await s.start();
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  const made = JSON.parse(s.cli(["relay", "create", "pilot", "--paxton-tool", "codex", "--fox-tool", "claude", "--json"]));
  const plan = join(s.root, "plan.json");
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: "Health", milestones: [{ title: "One", actions: [{ title: "Do", goal: "Do it", acceptance: ["Done"] }] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Approved", "--json"], made.paxton_session);
  const state = () => JSON.parse(readFileSync(join(s.root, "state/projects/pilot/.project/relay.json"), "utf8"));
  await expect.poll(() => state().roles.fox?.ready, { timeout: 40_000 }).toBe(true);
  const fox = state().roles.fox.session;
  const worker = JSON.parse(s.cli(["relay", "fox", "execute", "M1A1", "--brief", "Do it", "--tool", "claude", "--model", "haiku", "--json"], fox)).session;
  await expect.poll(() => state().workers.W1?.launch, { timeout: 40_000 }).toBe("started");

  // Drawn by the pane's own terminal, as Claude Code draws it.
  const tty = s.tmux("display-message", "-p", "-t", `=${worker}:`, "#{pane_tty}").trim();
  const width = Number(s.tmux("display-message", "-p", "-t", `=${worker}:`, "#{pane_width}").trim());
  writeFileSync(tty, `\x1b[2J\x1b[H${"─".repeat(width)}\r\n Trust this folder?\r\n\r\n /work/proj\r\n\r\n ❯ No, exit\r\n   Yes, I trust this folder\r\n\r\n enter to confirm · esc to cancel`);

  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true }).click();
  await page.getByRole("complementary", { name: "Left panel" }).getByRole("button", { name: "pilot", exact: true }).click();
  const health = page.getByRole("complementary", { name: "Right panel" }).getByRole("list", { name: "Health" });
  await expect(health).toContainText("W1: Waiting for permission (trust)", { timeout: 45_000 });
  await expect(health).toContainText("screen: open dialog, whether to trust the folder: Trust this folder?");
  await health.scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("relay-health.png") });
  const notices = () => state().events.filter((e: { kind: string }) => e.kind === "worker.health").map((e: { state: string }) => e.state);
  await expect.poll(notices, { timeout: 45_000 }).toEqual(["waiting_permission"]);
  expect(s.cli(["relay", "status", "--project", "pilot", "--text"])).toContain("waiting permission: it asks whether to trust the folder");
  // Two more looks tell nothing new, and the question is still there, unanswered.
  await page.waitForTimeout(22_000);
  expect(notices()).toEqual(["waiting_permission"]);
  expect(s.tmux("capture-pane", "-p", "-t", `=${worker}:`).trimEnd()).toMatch(/enter to confirm · esc to cancel$/);

  s.tmux("kill-session", "-t", `=${worker}`);
  await expect(health).toContainText("W1: Disconnected", { timeout: 45_000 });
  await expect.poll(notices, { timeout: 45_000 }).toEqual(["waiting_permission", "disconnected"]);
  expect(Object.keys(state().workers)).toEqual(["W1"]);
});
