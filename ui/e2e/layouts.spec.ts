import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";

test.use({ actionTimeout: 15_000 });
test.setTimeout(120_000);

const services: Service[] = [];
test.beforeEach(({ page }) => page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom")));
test.afterEach(async () => { await Promise.all(services.splice(0).map((s) => s.dispose())); });

async function serve(name: string, plugins: Record<string, boolean> = {}) {
  const s = new Service(name).recordingAgents();
  services.push(s);
  setPlugins(s, plugins);
  return s.start();
}
function setPlugins(s: Service, plugins: Record<string, boolean>) {
  mkdirSync(join(s.root, "state/state"), { recursive: true });
  writeFileSync(join(s.root, "state/state/plugins.json"), JSON.stringify(Object.fromEntries(Object.entries({ input: false, ...plugins }).map(([id, enabled]) => [id, { enabled }]))));
}

const start = (s: Service, name: string): string => {
  s.cli(["start", name, "--tool", "claude", "--cwd", join(s.root, "project"), "--json"]);
  return s.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((n) => n.startsWith(`${name}-`))!;
};

type Content = Record<string, unknown>;
const live = (sessionId: string): Content => ({ kind: "session", sessionId });
const file = (sessionId: string, path: string): Content => ({ kind: "file", file: { sessionId, source: "workdir", path } });
interface Side { tabs: Content[]; active?: number; open?: boolean }

/** A project's layout as another of its clients would leave it. */
function setLayout(s: Service, { left, right, split }: { left?: Side; right?: Side; split?: number }, project = "default") {
  const area = (side: Side | undefined, at: string) => (side
    ? { open: side.open ?? true, tabs: side.tabs.map((content, i) => ({ id: `${at}${i}`, content })), active: `${at}${side.active ?? 0}` }
    : { open: false, tabs: [], active: null });
  const folder = join(s.root, "state/projects", project, ".project");
  mkdirSync(folder, { recursive: true });
  writeFileSync(join(folder, "layout.json"), JSON.stringify({ version: 1, "left-panel": { open: true }, "right-panel": { open: true }, "mid-panel": { left: area(left, "l"), right: area(right, "r"), ...(split ? { split } : {}) }, focused: "left" }));
}
const layoutFile = (s: Service, project = "default") => JSON.parse(readFileSync(join(s.root, "state/projects", project, ".project/layout.json"), "utf8"));
const inFile = (s: Service, project = "default") => {
  const mid = layoutFile(s, project)["mid-panel"];
  return (["left", "right"] as const).map((side) => mid[side].tabs.map((t: { content: Content }) => t.content.sessionId ?? t.content.historyId ?? (t.content.file as Content | undefined)?.path ?? t.content.view ?? t.content.kind));
};

async function visit(page: Page, s: Service) {
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
}
/** Shown once the service lists every session: a tab of one it doesn't list closes. */
async function arrive(page: Page, s: Service, layout: Parameters<typeof setLayout>[1], sessions: number) {
  await visit(page, s);
  await expect(page.locator(".session-row")).toHaveCount(sessions, { timeout: 20_000 });
  setLayout(s, layout);
  await page.reload();
  await expect(page.locator(".link-connected").first()).toBeVisible();
}
async function connect(page: Page, s: Service) {
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(s.connectInfo);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator(".switcher-current")).toContainText(s.name);
  await expect(page.locator(".link-connected").first()).toBeVisible();
}

const area = (page: Page, side: "left" | "right") => page.locator(`.workbench:not([hidden]) .tab-group[data-area="${side}"]`);
const tabsIn = (page: Page, side: "left" | "right") => area(page, side).getByRole("tab");
const toggle = (page: Page, side: string) => page.getByRole("button", { name: `Toggle ${side} area`, exact: true });
const dialog = (page: Page) => page.locator("dialog.dialog");
const preview = (page: Page) => dialog(page).getByRole("group", { name: "What restoring would do" });
const row = (page: Page, name: string) => preview(page).getByRole("listitem").filter({ hasText: name });
const notice = (page: Page) => page.locator(".toast.restored");
const terminal = (page: Page) => page.locator(".tab-pane:not([hidden]) .xterm-helper-textarea").first();

async function choose(page: Page, text: string) {
  await page.keyboard.press("Control+Shift+O");
  const palette = page.getByRole("dialog", { name: "Command palette" });
  await palette.getByRole("combobox").fill(text);
  await expect(palette.locator("[aria-selected=true]")).toContainText(new RegExp(text, "i"));
  await page.keyboard.press("Enter");
}
async function save(page: Page, name: string) {
  await choose(page, "Save this layout");
  await dialog(page).getByLabel("Name").fill(name);
  await dialog(page).getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog(page)).toContainText(`Saved “${name}”`);
  await dialog(page).getByRole("button", { name: "Done" }).click();
  await expect(dialog(page)).toHaveCount(0);
}
async function look(page: Page, name: string) {
  await choose(page, `Restore ${name}`);
  await expect(preview(page)).toContainText("will open", { timeout: 20_000 });
}
async function confirm(page: Page, name: string) {
  await dialog(page).getByRole("button", { name: "Restore", exact: true }).click();
  await expect(notice(page)).toContainText(`Restored “${name}”`, { timeout: 20_000 });
  await expect(dialog(page)).toHaveCount(0);
}
async function undo(page: Page) {
  await notice(page).getByRole("button", { name: "Undo" }).click();
  await expect(notice(page)).toContainText("Undone", { timeout: 20_000 });
}
async function shot(page: Page, info: TestInfo, name: string) {
  const dir = process.env.AGENTOP_E2E_SHOTS;
  await page.screenshot({ path: dir ? join(dir, `${name}.png`) : info.outputPath(`${name}.png`) });
}

/** What runs and what was typed into it, by the service's own records: the same before and after, nothing was started, stopped or written to. */
function records(s: Service) {
  const sessions = JSON.parse(readFileSync(join(s.root, "state/state/sessions.json"), "utf8")).sessions as Record<string, Record<string, unknown>>;
  return {
    panes: s.tmux("list-panes", "-a", "-F", "#{session_name} #{pane_pid} #{session_created}").trim().split("\n").sort(),
    sessions: Object.entries(sessions).map(([id, r]) => [id, r.created_at ?? null, r.ended_at ?? null, r.agent_session_id ?? r.session_id ?? null]).sort(),
    typed: readdirSync(s.root).filter((f) => /^terminal-.*jsonl$/.test(f)).sort().map((f) => [f, readFileSync(join(s.root, f), "utf8")]),
  };
}
/** Requests that do something, but for saving a layout and the ticket a socket opens with. */
function watchDeeds(page: Page) {
  const deeds: string[] = [];
  page.on("request", (r) => { if (r.method() !== "GET" && !/\/(ui\/layout\/project\/|auth\/ticket$)/.test(r.url())) deeds.push(`${r.method()} ${r.url()}`); });
  page.on("websocket", (socket) => {
    if (socket.url().includes("/terminal")) socket.on("framesent", ({ payload }) => { // An escape is the terminal's own answer to what the program asks, or its focus: nobody typed it.
    if (typeof payload !== "string" && payload[0] !== 0x1b) deeds.push(`typed ${payload.toString("latin1")}`); });
  });
  return deeds;
}

test("a missing and an ended session: named in the preview, one left out and one shown ended, and Undo goes back, also after a reload", async ({ page }, info) => {
  const s = await serve("ends");
  writeFileSync(join(s.root, "project/plan.md"), "# The plan");
  writeFileSync(join(s.root, "project/gone.md"), "soon gone");
  const [stays, ends, vanishes] = ["stays", "ends", "vanishes"].map((name) => start(s, name));
  await arrive(page, s, { left: { tabs: [live(stays), live(ends), file(stays, "plan.md"), file(stays, "gone.md")], active: 1 }, right: { tabs: [live(vanishes), { kind: "status" }], active: 1 }, split: 0.3 }, 3);
  await expect(tabsIn(page, "left")).toHaveText(["stays", "ends", "plan.md", "gone.md"]);
  await save(page, "Morning");

  // A past session is one with a conversation on disk, which the stand-in agent doesn't write.
  const conversations = join(s.root, ".claude/projects/-project");
  mkdirSync(conversations, { recursive: true });
  for (const f of readdirSync(join(s.root, ".claude/sessions"))) {
    const { sessionId } = JSON.parse(readFileSync(join(s.root, ".claude/sessions", f), "utf8"));
    writeFileSync(join(conversations, `${sessionId}.jsonl`), JSON.stringify({ type: "user", uuid: "u1", timestamp: new Date().toISOString(), message: { role: "user", content: "hello" } }) + "\n");
  }
  s.cli(["stop", ends]);
  s.cli(["stop", vanishes]);
  await expect(tabsIn(page, "left")).toHaveText(["stays", "plan.md", "gone.md"], { timeout: 30_000 });
  s.cli(["past-session", "delete", vanishes]);
  rmSync(join(s.root, "project/gone.md"));
  await page.getByRole("button", { name: "Close plan.md" }).click();
  await page.getByRole("button", { name: "Close gone.md" }).click();
  await expect.poll(() => inFile(s)).toEqual([[stays], ["status"]]);
  const before = layoutFile(s);
  const was = records(s);
  const deeds = watchDeeds(page);
  await terminal(page).focus();

  await look(page, "Morning");
  await expect(row(page, "ends")).toContainText("Opens as past session");
  await expect(row(page, "vanishes")).toContainText("the service has no record of it");
  await expect(row(page, "gone.md")).toContainText("The file is gone");
  await expect(row(page, "stays").first()).toContainText("Opens");
  await expect(preview(page)).toBeFocused();
  await shot(page, info, "preview");
  // Looking changed nothing.
  expect(layoutFile(s)).toEqual(before);
  await confirm(page, "Morning");
  await expect(tabsIn(page, "left")).toHaveText(["stays", /ends/, "plan.md"]);
  await expect(tabsIn(page, "right")).toHaveText(["Status"]);
  // Shown ended, with its usual Resume, which nobody pressed.
  await expect(tabsIn(page, "left").nth(1)).toHaveAttribute("aria-selected", "true");
  await expect(area(page, "left").getByRole("button", { name: /Resume/ })).toBeVisible();
  await shot(page, info, "restored");
  await expect.poll(() => inFile(s)).toEqual([[stays, ends, "plan.md"], ["status"]]);

  await page.reload();
  await expect(tabsIn(page, "left")).toHaveCount(3);
  await expect(notice(page)).toContainText("Restored “Morning”");
  await undo(page);
  await expect(tabsIn(page, "left")).toHaveText(["stays"]);
  await expect.poll(() => layoutFile(s)).toEqual(before);
  await page.reload();
  await expect(tabsIn(page, "left")).toHaveText(["stays"]);
  await expect(notice(page)).toHaveCount(0);
  expect(records(s)).toEqual(was);
  expect(deeds).toEqual([]);
});

test("an area hidden when saved and shown now is hidden again, and the reverse, and Undo turns both back", async ({ page }) => {
  const s = await serve("areas");
  const [a, b] = ["a", "b"].map((name) => start(s, name));
  await arrive(page, s, { left: { tabs: [live(a)] }, right: { tabs: [live(b)], open: false } }, 2);
  await expect(area(page, "left")).toBeVisible();
  await expect(area(page, "right")).toBeHidden();
  await save(page, "Left only");
  await toggle(page, "right").click();
  await toggle(page, "left").click();
  await expect(area(page, "left")).toBeHidden();
  await expect(area(page, "right")).toBeVisible();
  await save(page, "Right only");

  await look(page, "Left only");
  await expect(preview(page)).toContainText("right area hidden");
  await confirm(page, "Left only");
  await expect(area(page, "left")).toBeVisible();
  await expect(area(page, "right")).toBeHidden();
  await undo(page);
  await expect(area(page, "left")).toBeHidden();
  await expect(area(page, "right")).toBeVisible();

  await toggle(page, "left").click();
  await toggle(page, "right").click();
  await look(page, "Right only");
  await confirm(page, "Right only");
  await expect(area(page, "left")).toBeHidden();
  await expect(area(page, "right")).toBeVisible();
  await page.reload();
  await expect(area(page, "right")).toBeVisible();
  await expect(area(page, "left")).toBeHidden();
});

test("saved wide and restored at phone width, it is worked by keyboard and fits, in light and dark; the wide sizes come back", async ({ page }, info) => {
  const s = await serve("phone");
  const [a, b] = ["left-one", "right-one"].map((name) => start(s, name));
  await arrive(page, s, { left: { tabs: [live(a)] }, right: { tabs: [live(b)] }, split: 0.3 }, 2);
  await expect(area(page, "right")).toBeVisible();
  await save(page, "Wide");
  setLayout(s, { left: { tabs: [live(b)] } });
  await page.setViewportSize({ width: 360, height: 740 });
  await page.reload();
  await expect(tabsIn(page, "left")).toHaveText(["right-one"]);

  await look(page, "Wide");
  for (const colorScheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
    const box = (await dialog(page).boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(360);
    expect(box.y + box.height).toBeLessThanOrEqual(740);
    expect(await dialog(page).evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
    await shot(page, info, `phone-${colorScheme}`);
  }
  // From the plan, Tab goes to Back, Look again and Restore: Enter pressed too early does nothing.
  await page.keyboard.press("Enter");
  await expect(preview(page)).toBeVisible();
  for (const name of ["Back", "Look again", "Restore"]) {
    await page.keyboard.press("Tab");
    await expect(dialog(page).getByRole("button", { name, exact: true })).toBeFocused();
  }
  await page.keyboard.press("Enter");
  await expect(notice(page)).toContainText("Restored “Wide”");
  // The side panels are overlays here: neither covers what was restored.
  await expect(page.locator(".sidebar")).toHaveCount(0);
  const box = (await notice(page).boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(360);
  await shot(page, info, "phone-restored");
  await expect.poll(() => inFile(s)).toEqual([[a], [b]]);
  expect(layoutFile(s)["mid-panel"].split).toBe(0.3);
  await page.setViewportSize({ width: 1360, height: 820 });
  await expect(page.locator(".sidebar")).toBeVisible();
  await expect(tabsIn(page, "left")).toHaveText(["left-one"]);
  await expect(tabsIn(page, "right")).toHaveText(["right-one"]);
  await undo(page);
  await expect(tabsIn(page, "left")).toHaveText(["right-one"]);
});

test("a layout from before a kind of tab and a plugin went: both are named and left out, the rest opens; unreadable ones are refused and break nothing", async ({ page }, info) => {
  const s = await serve("old", { relay: true });
  const a = start(s, "agent");
  await arrive(page, s, { left: { tabs: [live(a), { kind: "status" }] } }, 1);
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Relay", exact: true }).click();
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Sessions", exact: true }).click();
  await save(page, "Before");
  await page.evaluate(() => {
    const key = Object.keys(localStorage).find((k) => k.startsWith("agentop.snapshot."))!;
    const saved = JSON.parse(localStorage.getItem(key)!);
    const view = saved.services[0].views.find((v: { feature: string }) => v.feature === "sessions");
    view.left.tabs.unshift({ id: "x1", content: { kind: "browser", url: "https://example.test" } });
    view.left.active = "x1";
    const relay = saved.services[0].views.find((v: { feature: string }) => v.feature === "plugin:relay");
    relay.left = { open: true, active: "x2", tabs: [{ id: "x2", content: { kind: "plugin", plugin: "relay", view: "new" } }] };
    localStorage.setItem(key, JSON.stringify(saved));
    localStorage.setItem("agentop.snapshot.bad", "{");
    localStorage.setItem("agentop.snapshot.new", JSON.stringify({ ...saved, id: "new", name: "From later", version: 9 }));
    localStorage.setItem("agentop.snapshot.old", JSON.stringify({ ...saved, id: "old", name: "From earlier", version: 0 }));
    localStorage.setItem("agentop.snapshot.big", JSON.stringify({ ...saved, id: "big", name: "Big", more: "x".repeat(200_000) }));
  });
  await s.stop();
  setPlugins(s, { relay: false });
  await s.start();
  await page.reload();
  await expect(tabsIn(page, "left")).toHaveText(["agent", "Status"]);

  await choose(page, "Saved layouts");
  const list = dialog(page).getByRole("list", { name: "Saved layouts" });
  for (const words of ["damaged", "larger than any", "older form", "newer version"]) await expect(list).toContainText(words);
  await expect(list.getByRole("button", { name: /^Restore/ })).toHaveCount(1);
  await shot(page, info, "list");
  await list.getByRole("button", { name: "Restore “Before”…" }).click();
  await expect(row(page, "browser")).toContainText("no such kind of tab");
  await expect(preview(page)).toContainText("The Relay plugin is off.");
  await confirm(page, "Before");
  await expect(tabsIn(page, "left")).toHaveText(["agent", "Status"]);
  await expect(tabsIn(page, "left").first()).toHaveAttribute("aria-selected", "true");
  await undo(page);
  await expect(tabsIn(page, "left")).toHaveText(["agent", "Status"]);
});

test("two services of one name are told apart; one away at the restore is left as it is and can be restored once back, one that goes in the middle is said", async ({ page }, info) => {
  const [one, two] = await Promise.all([serve("twin"), serve("twin")]);
  const [a, b] = [start(one, "agent"), start(two, "agent")];
  await arrive(page, one, { left: { tabs: [live(a)] } }, 1);
  await connect(page, two);
  await expect(page.locator(".session-row")).toHaveCount(1, { timeout: 20_000 });
  setLayout(two, { left: { tabs: [live(b)] } });
  await page.reload();
  // Once each has been shown, this window knows both.
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitemradio").first().click();
  await expect(tabsIn(page, "left")).toHaveText(["agent"]);
  await save(page, "Both");
  await expect.poll(() => inFile(two)).toEqual([[b], []]);
  setLayout(one, { left: { tabs: [{ kind: "status" }] } });
  setLayout(two, { left: { tabs: [{ kind: "status" }] } });
  await page.reload();
  await expect(tabsIn(page, "left")).toHaveText(["Status"]);

  // Away before the preview.
  await one.stop();
  await expect.poll(() => fetch(one.url).catch(() => null)).toBeNull();
  await choose(page, "Restore Both");
  const sections = preview(page).getByRole("region");
  await expect(sections).toHaveCount(2, { timeout: 25_000 });
  const first = sections.filter({ hasText: one.url.replace("http://", "") });
  await expect(first).toContainText("Everything there stays as it is");
  await expect(first).not.toContainText(/gone|deleted|no record/);
  await expect(sections.filter({ hasText: two.url.replace("http://", "") })).toContainText("Opens");
  await shot(page, info, "away");
  await confirm(page, "Both");
  // The service shown in it is the one away, so the one shown now stays.
  await expect(tabsIn(page, "left")).toHaveText(["Status"]);
  await expect.poll(() => inFile(two)).toEqual([[b], []]);
  expect(inFile(one)).toEqual([["status"], []]);
  await undo(page);
  await expect.poll(() => inFile(two)).toEqual([["status"], []]);

  // Back, and then the other goes between the preview and the answer.
  await one.start();
  await expect(page.locator(".link-connected").first()).toBeVisible({ timeout: 40_000 });
  await choose(page, "Restore Both");
  // An agent's tab and Memory's own on each.
  await expect(preview(page)).toContainText("4 tabs will open", { timeout: 25_000 });
  await two.stop();
  await dialog(page).getByRole("button", { name: "Restore", exact: true }).click();
  await expect(preview(page)).toContainText("Things changed since you looked. Nothing was restored yet", { timeout: 30_000 });
  expect(inFile(one)).toEqual([["status"], []]);
  await confirm(page, "Both");
  await expect.poll(() => inFile(one)).toEqual([[a], []]);
  expect(inFile(two)).toEqual([["status"], []]);
  await two.start();
  await undo(page);
  await expect.poll(() => inFile(one)).toEqual([["status"], []]);
});

test("a project deleted and made again under its name is not taken for the one saved", async ({ page }) => {
  const s = await serve("again");
  const folder = join(s.root, "state/projects/debate_topic_abcde123");
  const make = (createdAt: number) => {
    mkdirSync(join(folder, ".project"), { recursive: true });
    writeFileSync(join(folder, ".project/project.json"), JSON.stringify({ owner: "dialogue", created_at: createdAt }));
    writeFileSync(join(folder, "meta.json"), JSON.stringify({ id: "abcde123", session_a: "diaabcdea-1", session_b: "diaabcdeb-1", agent_a: "claude", agent_b: "codex", max_turns: 10, start_time: "2026-11-01T00:00:00+00:00", status: "completed", scenario_name: "debate", brief_name: "topic" }));
    writeFileSync(join(folder, "brief.md"), "Decide the plan.");
    writeFileSync(join(folder, "progress.md"), "They agreed.");
  };
  make(100);
  const a = start(s, "agent");
  await arrive(page, s, { left: { tabs: [live(a)] } }, 1);
  const features = page.getByRole("navigation", { name: "Features" });
  await features.getByRole("button", { name: "Dialogues" }).click();
  await page.locator(".sidebar").getByRole("button", { name: /Decide the plan/ }).click();
  await expect(tabsIn(page, "left").first()).toBeVisible();
  await save(page, "Debate");
  await features.getByRole("button", { name: "Sessions", exact: true }).click();

  // While it is the same one, it is shown again.
  await look(page, "Debate");
  await confirm(page, "Debate");
  await expect(features.getByRole("button", { name: "Dialogues" })).toHaveAttribute("aria-current", /.+/);
  await undo(page);
  await expect(features.getByRole("button", { name: "Sessions", exact: true })).toHaveAttribute("aria-current", /.+/);

  rmSync(folder, { recursive: true });
  await look(page, "Debate");
  await expect(preview(page)).toContainText("The project debate_topic_abcde123 was closed or deleted.");
  make(200);
  const before = layoutFile(s);
  await dialog(page).getByRole("button", { name: "Restore", exact: true }).click();
  await expect(preview(page)).toContainText("Things changed since you looked");
  await expect(preview(page)).toContainText("Another project is called debate_topic_abcde123 now.");
  await confirm(page, "Debate");
  await expect(features.getByRole("button", { name: "Sessions", exact: true })).toHaveAttribute("aria-current", /.+/);
  expect(layoutFile(s)).toEqual(before);
  expect(() => readFileSync(join(folder, ".project/layout.json"))).toThrow();
});

test("a tab opened since is asked about before Undo closes it; saving over, renaming and deleting ask; nothing typed reaches the terminal", async ({ page }) => {
  const s = await serve("manage");
  const [a, b] = ["first", "second"].map((name) => start(s, name));
  await arrive(page, s, { left: { tabs: [live(a)] } }, 2);
  await expect(tabsIn(page, "left")).toHaveText(["first"]);
  await terminal(page).focus();
  const deeds = watchDeeds(page);
  const was = records(s);
  await save(page, "Work");

  await choose(page, "Save this layout");
  await dialog(page).getByLabel("Name").fill("work");
  await page.keyboard.press("Enter");
  await expect(dialog(page)).toContainText("“Work” is saved already");
  await expect(dialog(page).getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog(page)).toHaveCount(0);

  await look(page, "Work");
  await confirm(page, "Work");
  await expect(terminal(page)).toBeFocused();
  await page.locator(".session-row", { hasText: "second" }).click({ modifiers: ["Control"] });
  await expect(tabsIn(page, "left")).toHaveText(["first", "second"]);
  await notice(page).getByRole("button", { name: "Undo" }).click();
  await expect(dialog(page)).toContainText("closes a tab opened since: second");
  await dialog(page).getByRole("button", { name: "Cancel" }).click();
  await expect(tabsIn(page, "left")).toHaveText(["first", "second"]);
  await notice(page).getByRole("button", { name: "Undo" }).click();
  await dialog(page).getByRole("button", { name: "Undo and close them" }).click();
  await expect(notice(page)).toContainText("Undone");
  await expect(tabsIn(page, "left")).toHaveText(["first"]);
  expect(s.tmux("list-sessions", "-F", "#{session_name}")).toContain(b);

  await page.getByRole("button", { name: "Settings" }).click();
  await dialog(page).getByRole("button", { name: "Open…" }).click();
  await dialog(page).getByRole("button", { name: "Rename “Work”" }).click();
  await dialog(page).getByLabel("New name").fill("Play");
  await page.keyboard.press("Enter");
  await expect(dialog(page)).toContainText("Renamed to “Play”");
  await dialog(page).getByRole("button", { name: "Overwrite “Play”" }).click();
  await dialog(page).getByRole("button", { name: "Overwrite", exact: true }).click();
  await expect(dialog(page)).toContainText("Saved over “Play”");
  await dialog(page).getByRole("button", { name: "Delete “Play”" }).click();
  await expect(dialog(page).getByRole("button", { name: "Cancel" })).toBeFocused();
  await dialog(page).getByRole("button", { name: "Delete", exact: true }).click();
  await expect(dialog(page)).toContainText("None saved yet.");
  expect(records(s)).toEqual(was);
  expect(deeds).toEqual([]);
});

test("no token, draft, terminal text or conversation is in what is saved", async ({ page }) => {
  const s = await serve("secret", { input: true });
  const a = start(s, "agent");
  s.upsertRecord(a, { description: "SECRET-description" });
  await arrive(page, s, { left: { tabs: [live(a)] } }, 1);
  await expect(page.locator(".session-row")).toContainText("SECRET-description");
  await page.getByLabel("Prompt for agent").fill("SECRET-draft");
  await expect.poll(() => page.evaluate(() => JSON.stringify(localStorage))).toContain("SECRET-draft");
  await save(page, "Clean");
  await look(page, "Clean");
  await confirm(page, "Clean");
  const kept = await page.evaluate(() => Object.entries({ ...localStorage, ...sessionStorage }).filter(([k]) => k.startsWith("agentop.snapshot.") || k === "agentop.undoRestore").map(([, v]) => v as string).join("\n"));
  expect(kept).toContain(a);
  for (const secret of ["SECRET", s.token, "fake agent ready", "shift+tab", s.root]) expect(kept).not.toContain(secret);
  await expect(page.getByLabel("Prompt for agent")).toHaveValue("SECRET-draft");
});

test("20 tabs are looked at and restored with a handful of requests, and one terminal opens at a time", async ({ page }, info) => {
  const s = await serve("twenty");
  const sessions = ["a", "b", "c", "d", "e"].map((name) => start(s, name));
  const files = Array.from({ length: 15 }, (_, i) => `f${i}.md`);
  for (const name of files) writeFileSync(join(s.root, "project", name), name);
  await arrive(page, s, { left: { tabs: [...sessions.map(live), ...files.map((f) => file(sessions[0], f))], active: 0 } }, 5);
  await expect(tabsIn(page, "left")).toHaveCount(20);
  await save(page, "Twenty");
  setLayout(s, { left: { tabs: [{ kind: "status" }] } });
  await page.reload();
  await expect(tabsIn(page, "left")).toHaveText(["Status"]);
  await page.waitForTimeout(1500);

  const requests: string[] = [];
  const terminals: string[] = [];
  page.on("request", (r) => { if (r.url().includes("/api/")) requests.push(`${r.method()} ${new URL(r.url()).pathname.replace("/api/v3", "")}`); });
  page.on("websocket", (w) => { if (w.url().includes("/terminal")) terminals.push(w.url()); });
  await look(page, "Twenty");
  await expect(preview(page)).toContainText("21 tabs will open");
  // Memory's own Search tab, which is always there, is the 21st.
  const looked = [...requests];
  expect(terminals).toEqual([]);
  expect(looked.length).toBeLessThanOrEqual(6);
  requests.length = 0;
  await confirm(page, "Twenty");
  await expect(tabsIn(page, "left")).toHaveCount(20);
  await page.waitForTimeout(2000);
  const line = `20 tabs: ${looked.length} requests to look (${looked.join(", ")}), ${requests.length} to restore (${requests.join(", ")}), ${terminals.length} terminals`;
  console.info(line);
  info.annotations.push({ type: "requests", description: line });
  expect(terminals).toHaveLength(1);
  expect(requests.length).toBeLessThanOrEqual(12);
});
