import { expect, test, type Page } from "@playwright/test";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { startProxy } from "./proxy";
import { Service } from "./service";

test.use({ actionTimeout: 15_000 });

const services: Service[] = [];
const proxies: { close(): Promise<unknown> }[] = [];
test.afterEach(async () => {
  await Promise.all(proxies.splice(0).map((p) => p.close()));
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

async function serve(name: string) {
  const s = new Service(name);
  services.push(s);
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify({ relay: { enabled: true }, files: { enabled: true } }));
  return s.start();
}

const state = (s: Service, project: string) => JSON.parse(readFileSync(join(s.root, `state/projects/${project}/.project/relay.json`), "utf8"));
const answers = (s: Service, project: string, q = "Q1") => state(s, project).questions[q].answers.map((a: { by: string; text: string }) => [a.by, a.text]);

/** A running project, and its Fox to ask questions as. */
async function project(s: Service, name: string) {
  const made = JSON.parse(s.cli(["relay", "create", name, "--paxton-tool", "codex", "--fox-tool", "claude", "--json"]));
  const plan = join(s.root, `${name}.json`);
  writeFileSync(plan, JSON.stringify({ schema_version: 1, direction: `Work on ${s.name}`, milestones: [{ title: "One", actions: [
    { title: "Paint it", goal: "Do it", acceptance: ["Done"] }] }] }));
  s.cli(["relay", "paxton", "new-plan", plan, "--approval", "Approved", "--json"], made.paxton_session);
  await expect.poll(() => state(s, name).roles.fox?.ready, { timeout: 40_000 }).toBe(true);
  return { paxton: made.paxton_session as string, fox: state(s, name).roles.fox.session as string };
}

const ask = (s: Service, fox: string, question: string, recommend: string, ...more: string[]) =>
  s.cli(["relay", "fox", "confirm", "--question", question, "--recommend", recommend, "--action", "M1A1", ...more, "--json"], fox);

async function connect(page: Page, s: Service, url = s.url) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(`${url}#token=${s.token}`);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await expect(dialog.getByText("Found an agentop service")).toBeVisible();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(page.locator(".switcher-current")).toContainText(s.name);
}

const left = (page: Page) => page.getByRole("complementary", { name: "Left panel" });

async function openOverview(page: Page) {
  const relay = page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true });
  // A reloaded or second window starts where the last one was.
  if ((await relay.getAttribute("aria-current")) !== "page") await relay.click();
  await left(page).getByRole("button", { name: /overview/i }).click();
}

const row = (page: Page, s: Service, q = "Q1", name = "site") => page.getByRole("listitem", { name: `${q} in ${s.name} › ${name}`, exact: true });

test("two services with the same project and question: a lost reply, a service gone mid-answer, and one answer each", async ({ page }, info) => {
  test.setTimeout(240_000);
  const [here, there] = await Promise.all([serve("here"), serve("there")]);
  const [mine, other] = await Promise.all([project(here, "site"), project(there, "site")]);
  ask(here, mine.fox, "Which colour here?", "Blue", "--owner-only");
  ask(there, other.fox, "Which colour there?", "Red", "--owner-only");
  // The other service is reached through a proxy which can lose the reply to an answer it let through.
  let lose = true;
  const proxy = await startProxy(there.port, { host: "127.0.0.1", dropResponse: (path, method, status) => lose && method === "POST" && path.endsWith("/answer") && status === 200 });
  proxies.push(proxy);
  await page.goto(here.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await connect(page, there, `http://127.0.0.1:${proxy.port}/agentop`);
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio", { name: /^here/ }).click();
  await openOverview(page);

  await expect(page.getByRole("heading", { name: "Needs you (2)" })).toBeVisible();
  await expect(row(page, here)).toContainText("Recommended: Blue");
  await expect(row(page, there)).toContainText("Recommended: Red");
  await row(page, here).getByRole("button", { name: "Decide Q1" }).click();
  await row(page, there).getByRole("button", { name: "Decide Q1" }).click();
  const draft = row(page, here).getByLabel("Or another answer to Q1");
  await draft.fill("Green, for here only");
  await expect(row(page, there).getByLabel("Or another answer to Q1")).toHaveValue("");

  // Recorded, but the reply is lost: the page finds out by itself, and nothing is recorded twice.
  await row(page, there).getByRole("button", { name: "Accept the recommendation" }).click();
  await row(page, there).getByRole("button", { name: "Record it" }).click();
  await expect(row(page, there)).toContainText("Your answer is recorded.", { timeout: 20_000 });
  expect(answers(there, "site")).toEqual([["owner", "Red"]]);
  expect(answers(here, "site")).toEqual([]);
  await expect(draft).toHaveValue("Green, for here only");
  await row(page, there).getByRole("button", { name: "Done" }).click();
  lose = false;

  // It stops answering while an answer is on its way, and dies before it recorded that one.
  ask(there, other.fox, "Which size there?", "Small", "--owner-only");
  await expect(row(page, there, "Q2")).toContainText("Recommended: Small", { timeout: 15_000 });
  await row(page, there, "Q2").getByRole("button", { name: "Decide Q2" }).click();
  await row(page, there, "Q2").getByLabel("Or another answer to Q2").fill("Large");
  there.process!.kill("SIGSTOP");
  await row(page, there, "Q2").getByRole("button", { name: "Send this answer" }).click();
  await expect(row(page, there, "Q2")).toContainText("Sending…");
  const died = new Promise((done) => there.process!.once("exit", done));
  there.process!.kill("SIGKILL");
  await died;
  there.process = null;
  await expect(row(page, there, "Q2")).toContainText("Whether the answer was recorded is not known yet", { timeout: 30_000 });
  await page.screenshot({ path: info.outputPath("gone-mid-answer.png"), fullPage: true });
  expect(answers(there, "site", "Q2")).toEqual([]);

  // Meanwhile the other service goes on, and a reload keeps both what was typed and what was sent.
  await page.reload();
  await expect(page.locator(".link-connected")).toBeVisible();
  await openOverview(page);
  await expect(row(page, here)).toContainText("not sent yet", { timeout: 20_000 });
  await expect(page.getByRole("region", { name: "Needs you" })).toContainText("Large");
  await row(page, here).getByRole("button", { name: /Decide Q1/ }).click();
  await expect(draft).toHaveValue("Green, for here only");
  await row(page, here).getByRole("button", { name: "Send this answer" }).click();
  await expect(row(page, here)).toContainText("Your answer is recorded.");
  expect(answers(here, "site")).toEqual([["owner", "Green, for here only"]]);

  await there.start();
  const again = row(page, there, "Q2");
  await expect(again.getByRole("button", { name: /Decide Q2/ })).toBeVisible({ timeout: 60_000 });
  await again.getByRole("button", { name: /Decide Q2/ }).click();
  await expect(again).toContainText("has not recorded it so far", { timeout: 20_000 });
  await again.getByRole("button", { name: "Send it again" }).click();
  await expect(again).toContainText("Your answer is recorded.");
  expect(answers(there, "site", "Q2")).toEqual([["owner", "Large"]]);
  expect(answers(here, "site")).toEqual([["owner", "Green, for here only"]]);
});

test("two windows, a deadline and a replacement each leave one answer, told as it is", async ({ page, context }) => {
  test.setTimeout(240_000);
  const s = await serve("solo");
  const { fox, paxton } = await project(s, "site");
  ask(s, fox, "Which colour?", "Blue", "--owner-only");
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await openOverview(page);
  const second = await context.newPage();
  await second.goto(s.url);
  await expect(second.locator(".link-connected")).toBeVisible();
  await openOverview(second);
  for (const [p, text] of [[page, "One"], [second, "Two"]] as const) {
    await row(p, s).getByRole("button", { name: "Decide Q1" }).click();
    await row(p, s).getByLabel("Or another answer to Q1").fill(text);
  }
  await Promise.all([page, second].map((p) => row(p, s).getByRole("button", { name: "Send this answer" }).dblclick({ noWaitAfter: true }).catch(() => undefined)));
  await expect(row(page, s)).toContainText(/Your answer (is recorded|was not recorded: Q1 already had one)\./);
  await expect(row(second, s)).toContainText(/Your answer (is recorded|was not recorded: Q1 already had one)\./);
  const [[by, text], ...rest] = answers(s, "site");
  expect([by, rest]).toEqual(["owner", []]);
  const [won, lost] = text === "One" ? [page, second] : [second, page];
  await expect(row(won, s)).toContainText("Your answer is recorded.");
  await expect(row(lost, s)).toContainText("Your answer was not recorded");
  await expect(row(lost, s)).toContainText(text);
  await second.close();
  await row(page, s).getByRole("button", { name: "Done" }).click();

  // Replaced while an answer to it is typed.
  ask(s, fox, "Which size?", "Small", "--owner-only");
  await row(page, s, "Q2").getByRole("button", { name: "Decide Q2" }).click({ timeout: 20_000 });
  await row(page, s, "Q2").getByLabel("Or another answer to Q2").fill("Large");
  ask(s, fox, "Which size, by now?", "Medium", "--supersedes", "Q2");
  await expect(row(page, s, "Q2")).toContainText("Your answer was not sent: Q2 no longer waits.", { timeout: 20_000 });
  await expect(row(page, s, "Q2")).toContainText("Q3 replaces it");
  await expect(row(page, s, "Q2")).toContainText("Large");
  await expect(row(page, s, "Q3")).toContainText("Only you can decide");
  expect(answers(s, "site", "Q3")).toEqual([]);

  // Withdrawn from a terminal, and looked up among the settled ones.
  s.cli(["relay", "paxton", "withdraw", "Q3", "--reason", "Not needed", "--json"], paxton);
  await expect(row(page, s, "Q3")).toHaveCount(0, { timeout: 20_000 });
  await page.getByRole("button", { name: "3 settled questions" }).click();
  const settled = page.getByRole("list", { name: "Settled questions of site" });
  await expect(settled).toContainText("Q3 (M1A1): Which size, by now?");
  await expect(settled).toContainText("Not needed");
  await expect(settled).toContainText("Answered by the owner");

  // An expert agrees, and the service's own clock runs out while another answer is typed.
  const record = join(s.root, "state/projects/site/.project/project.json");
  const saved = JSON.parse(readFileSync(record, "utf8"));
  writeFileSync(record, JSON.stringify({ ...saved, settings: { ...saved.settings, decision_timeout: 45 } }));
  ask(s, fox, "Which wall?", "North");
  const expert = JSON.parse(s.cli(["relay", "paxton", "consult", "Q4", "--recommend", "The north wall", "--tool", "claude", "--model", "haiku", "--json"], paxton));
  await expect.poll(() => state(s, "site").workers[expert.worker].launch, { timeout: 30_000 }).toBe("started");
  const report = join(s.root, "state/projects/site", expert.artifact);
  mkdirSync(join(report, ".."), { recursive: true });
  writeFileSync(report, "# North it is\n");
  s.cli(["relay", "worker", "report", "--summary", "Checked", "--likely", "90", "--json"], expert.session);
  const q4 = row(page, s, "Q4");
  await expect(q4).toContainText(`${expert.worker} (claude) agreed: 90 of 100`, { timeout: 15_000 });
  await expect(q4).toContainText("Without your answer the recommendation is taken");
  await q4.getByRole("button", { name: "Decide Q4" }).click();
  await q4.getByLabel("Or another answer to Q4").fill("South");
  await expect(q4).toContainText("Your answer was not sent: Q4 already had one.", { timeout: 60_000 });
  await expect(q4).toContainText("Relay, taking the checked recommendation at the deadline");
  await expect(q4).toContainText("South");
  expect(answers(s, "site", "Q4")).toEqual([["timeout", "The north wall"]]);
});

test("by the keyboard, on a phone, in light and dark, with an agent's text as text, and to its context and back", async ({ page }, info) => {
  test.setTimeout(240_000);
  const s = await serve("phone");
  const { fox } = await project(s, "site");
  const nasty = `<img src=x onerror="document.title='run'"> [here](javascript:alert(1)) https://evil.test/${"long".repeat(60)}`;
  ask(s, fox, nasty, "approve skipped", "--close-as", "skipped", "--owner-only");
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected")).toBeVisible();
  await openOverview(page);
  const q = row(page, s);
  await q.getByRole("button", { name: "Decide Q1" }).focus();
  await page.keyboard.press("Enter");
  await expect(q).toContainText("Only the exact answer \"approve skipped\" lets Fox close M1A1 as skipped.");
  expect(await q.locator("img, a").count()).toBe(0);
  await expect(page).not.toHaveTitle("run");

  await q.getByLabel("Or another answer to Q1").fill("Not yet");
  await q.getByRole("button", { name: "Open the plan and its reports" }).click();
  await expect(page.getByRole("tab", { name: "Progress: site" })).toHaveAttribute("aria-selected", "true");
  await left(page).getByRole("button", { name: "← Back to overview" }).click();
  await expect(q.getByRole("button", { name: "Open the plan and its reports" })).toBeFocused();
  await expect(q.getByLabel("Or another answer to Q1")).toHaveValue("Not yet");
  await q.getByRole("button", { name: "Open Paxton" }).click();
  await expect(page.getByRole("tab", { name: "Paxton: site" })).toHaveAttribute("aria-selected", "true");
  await left(page).getByRole("button", { name: "← Back to overview" }).click();

  await page.setViewportSize({ width: 360, height: 740 });
  for (const name of ["Left panel", "Right panel"]) {
    const panel = page.getByRole("complementary", { name });
    if (await panel.isVisible()) await page.getByRole("banner").getByRole("button", { name: new RegExp(name, "i") }).click();
    await expect(panel).toBeHidden();
  }
  const overview = page.getByRole("region", { name: "Overview" });
  await expect(overview).toBeVisible();
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    expect(await overview.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await q.getByRole("button", { name: "Send this answer" }).click({ trial: true });
    await page.screenshot({ path: info.outputPath(`phone-${scheme}.png`) });
  }
  await q.getByRole("button", { name: "Accept the recommendation" }).focus();
  await page.keyboard.press("Enter");
  await expect(q.getByRole("group", { name: "Accept the recommendation of Q1" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(q.getByRole("button", { name: "Record it" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(q).toContainText("Your answer is recorded.");
  await expect(q).toBeFocused();
  expect(answers(s, "site")).toEqual([["owner", "approve skipped"]]);
});
