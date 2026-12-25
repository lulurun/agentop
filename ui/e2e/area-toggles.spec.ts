import { expect, test, type Page, type Route, type TestInfo } from "@playwright/test";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { twoAreas, twoAreasOpenNew } from "./areas";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];
test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

type Side = "left" | "right";
const SIDES: Side[] = ["left", "right"];
const KEY = { left: "Control+Shift+Digit8", right: "Control+Shift+Digit9" };

const toggle = (page: Page, side: Side) => page.getByRole("button", { name: `Toggle ${side} area`, exact: true });
const bench = (page: Page) => page.locator(".workbench:not([hidden])");
const area = (page: Page, side: Side) => bench(page).locator(`.tab-group[data-area="${side}"]`);

async function shot(page: Page, info: TestInfo, name: string) {
  const dir = process.env.AGENTOP_E2E_SHOTS;
  await page.screenshot({ path: dir ? join(dir, `${name}.png`) : info.outputPath(`${name}.png`) });
}

type State = "shown" | "hidden" | "absent";

/** Each area as drawn, and its toggle's pressed, disabled, title and icon, which must say the same. */
async function expectAreas(page: Page, left: State, right: State) {
  for (const side of SIDES) {
    const state = side === "left" ? left : right;
    const button = toggle(page, side);
    await expect(button, `${side} pressed`).toHaveAttribute("aria-pressed", String(state === "shown"));
    if (state === "absent") await expect(button, `${side} disabled`).toBeDisabled();
    else await expect(button, `${side} enabled`).toBeEnabled();
    const title = state === "absent" ? `No tabs in the ${side} area` : `${state === "shown" ? "Hide" : "Show"} the ${side} area (Ctrl+Shift+${side === "left" ? 8 : 9})`;
    await expect(button).toHaveAttribute("title", title);
    const part = button.locator("svg rect").nth(1);
    if (state === "shown") await expect(part, `${side} icon filled`).toHaveAttribute("fill", "currentColor");
    else await expect(part, `${side} icon empty`).toHaveAttribute("fill", "none");
    if (state === "shown") await expect(area(page, side), `${side} drawn`).toBeVisible();
    else await expect(area(page, side), `${side} gone`).toBeHidden();
  }
}

async function open(page: Page, name: string) {
  const s = await new Service(name).start();
  services.push(s);
  await page.addInitScript(() => localStorage.setItem("agentop.renderer", "dom"));
  await page.goto(s.signedInUrl);
  await expect(page.locator(".link-connected").first()).toBeVisible();
  return s;
}

const layoutFile = (s: Service, project = "default") => {
  const path = join(s.root, "state", "projects", project, ".project", "layout.json");
  return existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : null;
};
const savedOpen = (s: Service, project = "default") => {
  const mid = layoutFile(s, project)?.["mid-panel"];
  return mid ? [mid.left.open, mid.right.open] : null;
};

test("the two area toggles work independently: one area, two, each hidden, both hidden, by click and by key", async ({ page }, info) => {
  const s = await open(page, "independent");
  await expectAreas(page, "absent", "absent");

  await twoAreasOpenNew(page);
  await expectAreas(page, "shown", "absent");
  await shot(page, info, "one-area");
  // The only area can be hidden, and comes back.
  await toggle(page, "left").click();
  await expectAreas(page, "hidden", "absent");
  await expect(page.getByRole("heading", { name: "The left area is hidden" })).toBeVisible();
  await expect.poll(() => savedOpen(s)).toEqual([false, false]);
  await page.keyboard.press(KEY.right);
  await expectAreas(page, "hidden", "absent");
  await page.keyboard.press(KEY.left);
  await expectAreas(page, "shown", "absent");

  await twoAreas(page);
  await expectAreas(page, "shown", "shown");
  await shot(page, info, "two-areas");
  for (const how of ["click", "key"] as const) {
    const press = (side: Side) => (how === "click" ? toggle(page, side).click() : page.keyboard.press(KEY[side]));
    for (const [first, second] of [["left", "right"], ["right", "left"]] as [Side, Side][]) {
      const states = (hidden: Side[]) => expectAreas(page, hidden.includes("left") ? "hidden" : "shown", hidden.includes("right") ? "hidden" : "shown");
      await press(first);
      await states([first]);
      if (how === "click") await shot(page, info, `${first}-hidden`);
      await press(second);
      await states([first, second]);
      await expect(page.getByRole("heading", { name: "Both areas are hidden" })).toBeVisible();
      await expect.poll(() => savedOpen(s)).toEqual([false, false]);
      if (how === "click" && first === "left") await shot(page, info, "both-hidden");
      // Either brings back just its own, in either order.
      await press(second);
      await states([first]);
      await press(first);
      await states([]);
      await press(first);
      await press(second);
      await press(first);
      await states([second]);
      await press(second);
      await states([]);
    }
  }
  await expect(area(page, "left").getByRole("tab")).toHaveText(["New session"]);
  await expect(area(page, "right").getByRole("tab")).toHaveText(["Status"]);

  // Both hidden survives a reload, and the placard's button brings back just one.
  await toggle(page, "left").click();
  await toggle(page, "right").click();
  await expect.poll(() => savedOpen(s)).toEqual([false, false]);
  await page.reload();
  await expectAreas(page, "hidden", "hidden");
  await page.getByRole("button", { name: /^Show the right area/ }).click();
  await expectAreas(page, "hidden", "shown");
  await expect(toggle(page, "right")).toBeFocused();
});

test("nothing acts on a hidden area, and the keyboard is never left on something gone", async ({ page }) => {
  await open(page, "unseen");
  await twoAreas(page);
  const tabs = (side: Side) => page.locator(`.workbench .tab-group[data-area="${side}"] [role=tab]`);
  const focusIn = (side: Side) => expect.poll(() => page.evaluate(() => document.activeElement?.closest(".tab-group")?.getAttribute("data-area"))).toBe(side);

  // By key from inside the area that goes: the keyboard goes to the one left, then to the toggle.
  await page.keyboard.press("Control+Shift+KeyE");
  await focusIn("right");
  await page.keyboard.press(KEY.right);
  await focusIn("left");
  await page.keyboard.press(KEY.left);
  await expect(toggle(page, "left")).toBeFocused();
  await expectAreas(page, "hidden", "hidden");

  for (const key of ["KeyL", "KeyA", "KeyS"]) await page.keyboard.press(`Control+Shift+${key}`);
  await expectAreas(page, "hidden", "hidden");
  await expect(tabs("left")).toHaveCount(1);
  await expect(tabs("right")).toHaveCount(1);

  await page.keyboard.press(KEY.right);
  await expectAreas(page, "hidden", "shown");
  // Focusing an area shows it, and only it.
  await page.keyboard.press(KEY.right);
  await page.keyboard.press("Control+Shift+KeyW");
  await expectAreas(page, "shown", "hidden");
  await focusIn("left");
  // Opening a tab shows its area and only that one.
  await toggle(page, "left").click();
  await page.getByRole("button", { name: "New session", exact: true }).click();
  await expectAreas(page, "shown", "hidden");

  // Closing the last shown tab leaves the hidden area hidden.
  await page.keyboard.press("Control+Shift+KeyL");
  await expectAreas(page, "absent", "hidden");
  await expect(page.getByRole("heading", { name: "The right area is hidden" })).toBeVisible();
  await expect(tabs("right")).toHaveCount(1);
  await page.keyboard.press(KEY.right);
  await expectAreas(page, "absent", "shown");
});

for (const [label, size] of [["tablet", { width: 760, height: 900 }], ["phone", { width: 375, height: 760 }]] as const) {
  test(`on a ${label} each toggle shows its area or hides the one drawn, and widths don't lose either`, async ({ page }, info) => {
    await page.setViewportSize(size);
    const s = await open(page, `narrow-${label}`);
    await twoAreas(page);
    // One area is drawn: the right one, active after the move.
    const drawn = async (left: boolean, right: boolean) => {
      for (const side of SIDES) {
        const on = side === "left" ? left : right;
        await expect(toggle(page, side)).toBeEnabled();
        await expect(toggle(page, side)).toHaveAttribute("aria-pressed", String(on));
        await expect(toggle(page, side).locator("svg rect").nth(1)).toHaveAttribute("fill", on ? "currentColor" : "none");
        await expect(area(page, side)).toBeVisible({ visible: on });
      }
    };
    await drawn(false, true);
    await toggle(page, "left").click();
    await drawn(true, false);
    expect((await area(page, "left").boundingBox())!.width).toBeGreaterThanOrEqual(size.width - 4);
    await shot(page, info, `${label}-left`);
    // The one drawn is hidden, and the other, not hidden itself, is what's left to draw.
    await page.keyboard.press(KEY.left);
    await drawn(false, true);
    await shot(page, info, `${label}-left-hidden`);
    await toggle(page, "right").click();
    await drawn(false, false);
    await shot(page, info, `${label}-both-hidden`);
    await expect(page.getByRole("heading", { name: "Both areas are hidden" })).toBeInViewport();
    await page.keyboard.press(KEY.left);
    await drawn(true, false);

    // Wide shows what isn't hidden; narrow again draws the active one of those.
    await page.setViewportSize({ width: 1360, height: 820 });
    await expectAreas(page, "shown", "hidden");
    await page.keyboard.press(KEY.right);
    await expectAreas(page, "shown", "shown");
    await page.setViewportSize(size);
    await drawn(true, false);
    await toggle(page, "right").click();
    await drawn(false, true);
    await page.setViewportSize({ width: 1360, height: 820 });
    await expectAreas(page, "shown", "shown");
    await expect.poll(() => savedOpen(s)).toEqual([true, true]);
  });
}

/** Terminal tickets, sockets and the resize messages sent on them. */
function watchTerminals(page: Page) {
  const seen = { tickets: 0, sockets: 0, sizes: [] as string[] };
  page.on("request", (request) => {
    if (request.url().endsWith("/auth/ticket") && request.postDataJSON()?.purpose === "terminal") seen.tickets++;
  });
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    seen.sockets++;
    socket.on("framesent", ({ payload }) => {
      if (typeof payload === "string" && payload.includes('"resize"')) seen.sizes.push(payload);
    });
  });
  return seen;
}

test("terminals, drafts, locks, file scroll and the split come back as they were", async ({ page }) => {
  test.setTimeout(90_000);
  const seen = watchTerminals(page);
  const s = await open(page, "kept");
  const cwd = join(s.root, "work");
  mkdirSync(cwd);
  writeFileSync(join(cwd, "long.txt"), Array.from({ length: 600 }, (_, i) => `line ${i}`).join("\n"));
  await startSessionFromForm(page, { cwd, name: "agent" });
  const terminal = area(page, "left").locator(".tab-pane:not([hidden]) [data-testid=terminal] .xterm-rows");
  const prompt = area(page, "left").getByRole("textbox", { name: /prompt|message/i }).first();
  await prompt.fill("unsent words");

  await page.getByRole("complementary", { name: "Right panel" }).getByText("long.txt").click();
  const scroller = area(page, "right").locator(".viewer-scroll");
  await expect(scroller).toContainText("line 599");
  await scroller.evaluate((el) => (el.scrollTop = 3000));
  const splitter = page.getByRole("separator", { name: "Resize the left and right areas" });
  await splitter.focus();
  await page.keyboard.press("Shift+ArrowRight");
  const split = await splitter.getAttribute("aria-valuenow");
  const width = (await area(page, "left").boundingBox())!.width;
  await page.waitForTimeout(1000);
  const before = { tickets: seen.tickets, sockets: seen.sockets };

  for (let round = 0; round < 3; round++) {
    await toggle(page, "left").click();
    await expectAreas(page, "hidden", "shown");
    await page.waitForTimeout(300);
    const sent = seen.sizes.length;
    // Resizing the window while it's hidden sends nothing from it.
    await page.setViewportSize({ width: 1500, height: 900 });
    await toggle(page, "right").click();
    await page.setViewportSize({ width: 1360, height: 820 });
    await page.waitForTimeout(300);
    expect(seen.sizes.length, "no size from a hidden terminal").toBe(sent);
    await toggle(page, "right").click();
    await toggle(page, "left").click();
    await expectAreas(page, "shown", "shown");
    await expect(terminal).toContainText("fake agent ready");
    await expect(prompt).toHaveValue("unsent words");
    await expect.poll(() => scroller.evaluate((el) => el.scrollTop)).toBe(3000);
    await expect(splitter).toHaveAttribute("aria-valuenow", split!);
    expect((await area(page, "left").boundingBox())!.width).toBeCloseTo(width, 0);
  }
  expect({ tickets: seen.tickets, sockets: seen.sockets }).toEqual(before);

  // Resized while hidden: it takes the new size on return.
  await toggle(page, "left").click();
  await page.setViewportSize({ width: 1700, height: 900 });
  const sent = seen.sizes.length;
  await toggle(page, "left").click();
  await expect.poll(() => seen.sizes.length).toBeGreaterThan(sent);

  // A lock holds through hiding.
  const session = s.tmux("list-sessions", "-F", "#{session_name}").trim().split("\n")[0];
  s.upsertRecord(session, { human_input: "locked", human_input_notice: "Locked here." });
  await expect(area(page, "left").getByText("Locked here.")).toBeVisible({ timeout: 20_000 });
  await toggle(page, "left").click();
  await toggle(page, "left").click();
  await expect(area(page, "left").getByText("Locked here.")).toBeVisible();
  await expect(area(page, "left").locator(".tab-pane:not([hidden]) .xterm-helper-textarea")).toHaveAttribute("readonly", "");
});

test("nothing typed or pasted reaches a hidden terminal, and typing works on return", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  // Typed into the terminal itself: with the input bar, nothing typed would reach it even when shown.
  await page.addInitScript(() => localStorage.setItem("agentop.input.mode", "terminal"));
  const sent: string[] = [];
  page.on("websocket", (socket) => {
    // Pause and resume only say whether the output is shown.
    if (/terminal/.test(socket.url())) socket.on("framesent", ({ payload }) => { if (!/^\{"type":"(pause|resume)"/.test(payload.toString())) sent.push(payload.toString()); });
  });
  const s = await open(page, "hidden-input");
  const cwd = join(s.root, "work");
  mkdirSync(cwd);
  writeFileSync(join(cwd, "beside.txt"), "beside");
  await startSessionFromForm(page, { cwd, name: "agent" });
  // A second area stays shown, so the middle panel itself is still there while the terminal's area is hidden.
  await page.getByRole("complementary", { name: "Right panel" }).getByText("beside.txt").click();
  await expect(area(page, "right")).toBeVisible();
  const terminal = area(page, "left").locator("[data-testid=terminal] .xterm-rows").first();
  const keys = area(page, "left").locator(".xterm-helper-textarea").first();
  await expect(terminal).toContainText("fake agent ready");
  await keys.focus();
  await page.keyboard.type("typed seen\n");
  await expect(terminal).toContainText("typed seen");
  // The control for the count below: what is typed into a shown terminal is seen leaving.
  expect(sent.join("")).toContain("s");
  await page.evaluate(() => navigator.clipboard.writeText("PASTED"));

  for (const hide of [() => toggle(page, "left").click(), () => page.keyboard.press(KEY.left)]) {
    await keys.focus();
    await hide();
    await expect(area(page, "left")).toBeHidden();
    await page.waitForTimeout(300);
    sent.length = 0;
    await page.keyboard.type("unseen");
    for (const key of ["Control+Shift+KeyV", "Control+KeyV"]) await page.keyboard.press(key);
    await page.waitForTimeout(500);
    expect(sent.join("")).toBe("");
    await toggle(page, "left").click();
    await expect(terminal).toBeVisible();
  }
  await expect(terminal).not.toContainText("unseen");
  await expect(terminal).not.toContainText("PASTED");
  await keys.focus();
  await page.keyboard.type("live again\n");
  await expect(terminal).toContainText("live again");
});

async function relayProjects(page: Page, s: Service, names: string[]) {
  const headers = await page.evaluate(() => ({ Authorization: `Bearer ${JSON.parse(localStorage.getItem("agentop.connections")!)[0].token}` }));
  expect((await page.request.post(`${s.url}/api/v3/plugin/relay/enable`, { headers })).ok()).toBeTruthy();
  for (const name of names) {
    const made = await page.request.post(`${s.url}/api/v3/plugin/relay/projects`, { headers, data: { name, paxton: { tool: "claude" }, fox: { tool: "claude" } } });
    expect(made.ok()).toBeTruthy();
  }
}

const feature = (page: Page, name: string) => page.getByRole("navigation", { name: "Features" }).getByRole("button", { name, exact: true }).click();

test("a Relay project keeps a hidden area hidden through late and failed layout reads and a reconnect, and shows all on entry", async ({ page }) => {
  test.setTimeout(120_000);
  const s = await open(page, "relay-areas");
  await relayProjects(page, s, ["red", "blue"]);
  await feature(page, "Relay");
  const pick = (name: string) => page.locator(".project-pick", { hasText: name }).click();
  const both = async (name: string) => {
    await expect(area(page, "left").getByRole("tab", { name: `Paxton: ${name}` })).toBeVisible();
    await expect(area(page, "right").getByRole("tab", { name: `Progress: ${name}` })).toBeVisible();
  };
  await pick("red");
  await both("red");
  await pick("blue");
  await both("blue");

  const held: Route[] = [];
  let hold = false;
  await page.route("**/ui/layout/project/red", (route) => (hold && route.request().method() === "GET" ? void held.push(route) : route.fallback()));
  for (const outcome of ["answered", "failed", "reconnected"] as const) {
    await pick("blue");
    await both("blue");
    hold = true;
    await pick("red");
    // The cached view, its file not yet read.
    await both("red");
    await expectAreas(page, "shown", "shown");
    await expect.poll(() => held.length).toBeGreaterThan(0);
    await toggle(page, "right").click();
    await expectAreas(page, "shown", "hidden");
    if (outcome === "reconnected") {
      // A reconnect reads the layout again while the entry is still waiting.
      await s.stop();
      await page.waitForTimeout(1000);
      await s.start();
    }
    hold = false;
    for (const route of held.splice(0)) await (outcome === "failed" ? route.fulfill({ status: 500, body: "no" }) : route.fallback()).catch(() => undefined);
    await expect(page.locator(".link-connected").first()).toBeVisible({ timeout: 30_000 });
    await page.waitForTimeout(outcome === "reconnected" ? 4000 : 1500);
    await expectAreas(page, "shown", "hidden");
    await expect.poll(() => savedOpen(s, "red")).toEqual([true, false]);
  }

  // A reconnect and a cached-layout refresh leave it too.
  const hideBoth = async () => {
    for (const side of SIDES) if ((await toggle(page, side).getAttribute("aria-pressed")) === "true") await toggle(page, side).click();
    await expectAreas(page, "hidden", "hidden");
    await expect.poll(() => savedOpen(s, "red")).toEqual([false, false]);
  };
  await hideBoth();
  await s.stop();
  await page.waitForTimeout(1000);
  await s.start();
  await expect(page.locator(".link-connected").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(1500);
  await expectAreas(page, "hidden", "hidden");
  expect(savedOpen(s, "red")).toEqual([false, false]);
  // Sessions and back is no entry: the project wasn't picked again.
  await feature(page, "Sessions");
  await feature(page, "Relay");
  await expectAreas(page, "hidden", "hidden");

  // Entering a project shows every area, as documented: picked again, or the page opening on it.
  await pick("blue");
  await both("blue");
  await pick("red");
  await both("red");
  await hideBoth();
  await page.reload();
  await both("red");
  await expectAreas(page, "shown", "shown");

  // Opened on while its layout can't be read, and hidden then: the reconnect that reads it doesn't show every area over it.
  await toggle(page, "right").click();
  await expect.poll(() => savedOpen(s, "red")).toEqual([true, false]);
  let fail = true;
  await page.route("**/ui/layout/project/red", (route) =>
    fail && route.request().method() === "GET" ? route.fulfill({ status: 500, body: "no" }) : route.fallback());
  await page.reload();
  await both("red");
  await toggle(page, "left").click();
  await expectAreas(page, "hidden", "shown");
  fail = false;
  await s.stop();
  await page.waitForTimeout(1000);
  await s.start();
  // The file wins over what was done on the defaults, as for any edit, and is shown as saved.
  await expectAreas(page, "shown", "hidden");
  await page.waitForTimeout(1500);
  await expectAreas(page, "shown", "hidden");
  expect(savedOpen(s, "red")).toEqual([true, false]);
});

test("on another service and back, each keeps its own areas", async ({ page }) => {
  const s = await open(page, "first");
  const second = await new Service("second").start();
  services.push(second);
  await twoAreas(page);
  await toggle(page, "left").click();
  await expect.poll(() => savedOpen(s)).toEqual([false, true]);

  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "Connect to a service" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Address").fill(`${second.url}#token=${second.token}`);
  await dialog.getByRole("button", { name: "Test connection" }).click();
  await dialog.getByRole("button", { name: "Add and connect" }).click();
  await expect(page.locator(".switcher-current")).toContainText("second");
  await expectAreas(page, "absent", "absent");
  // twoAreas() with two services listed: the second's own Status.
  await twoAreasOpenNew(page);
  await page.locator(".switcher-current").click();
  await page.getByRole("menuitem", { name: "second status" }).click();
  await page.getByRole("tab", { name: "Status" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  await toggle(page, "right").click();
  await expectAreas(page, "shown", "hidden");

  for (const [name, left, right] of [["first", "hidden", "shown"], ["second", "shown", "hidden"]] as const) {
    await page.locator(".switcher-current").click();
    await page.getByRole("menuitemradio", { name: new RegExp(`^${name}`) }).click();
    await expect(page.locator(".switcher-current")).toContainText(name);
    await expectAreas(page, left, right);
  }
});

test("with past sessions still unanswered the toggles work", async ({ page }) => {
  await page.route("**/past_sessions/page?*", () => {});
  await open(page, "held-history");
  await twoAreas(page);
  await toggle(page, "left").click();
  await toggle(page, "right").click();
  await expectAreas(page, "hidden", "hidden");
  await expect(page.getByRole("region", { name: "Past sessions" })).toContainText("Loading…");
  await toggle(page, "left").click();
  await expectAreas(page, "shown", "hidden");
});

/** The theme guide's examples, floating panels and drawn canvases among them. */
const THEMES = [...readFileSync(new URL("../../docs/0_10_01_ui-themes.md", import.meta.url), "utf8").matchAll(/^```json theme-valid\n([\s\S]*?)^```$/gm)]
  .map(([, body]) => body);

async function install(page: Page, body: string) {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByLabel("Theme file").setInputFiles({ name: "theme.json", mimeType: "application/json", buffer: Buffer.from(body) });
  const review = page.getByRole("dialog", { name: "Keep this theme?" });
  await review.getByRole("button", { name: "Confirm" }).click();
  await expect(review).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(settings).toHaveCount(0);
}

test("every theme that changes the panels hides and restores the areas, leaving the middle panel where it was", async ({ page }, info) => {
  test.setTimeout(180_000);
  await open(page, "themed");
  await twoAreas(page);
  expect(THEMES.length).toBeGreaterThan(5);
  const main = page.locator(".main");
  for (const body of THEMES) {
    const { id } = JSON.parse(body);
    await install(page, body);
    await expectAreas(page, "shown", "shown");
    const box = await main.boundingBox();
    await toggle(page, "left").click();
    await expectAreas(page, "hidden", "shown");
    expect(await main.boundingBox(), id).toEqual(box);
    const alone = (await area(page, "right").boundingBox())!;
    expect(alone.width, id).toBeGreaterThanOrEqual(box!.width - 4);
    await toggle(page, "right").click();
    await expectAreas(page, "hidden", "hidden");
    expect(await main.boundingBox(), id).toEqual(box);
    await expect(page.getByRole("button", { name: /^Show the left area/ })).toBeInViewport();
    await shot(page, info, `theme-${id}-both-hidden`);
    await toggle(page, "right").click();
    await toggle(page, "left").click();
    await expectAreas(page, "shown", "shown");
  }
});
