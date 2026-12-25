import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { build } from "vite";
import { keys } from "../src/theme/activation";
import { effectBase, effectTheme, expressive, fixtureRuntime, fontTheme, outlined, palette } from "./theme-fixtures";
import { Service } from "./service";
import { startSessionFromForm } from "./start";
import { optionsOf, pick } from "./select";

let testDist: string;
let service: Service;

test.beforeAll(async () => {
  testDist = mkdtempSync(join(tmpdir(), "agentop-theme-settings-dist-"));
  await build({ plugins: [fixtureRuntime()], logLevel: "error", build: { outDir: testDist } });
});
test.afterAll(() => rmSync(testDist, { recursive: true, force: true }));

test.beforeEach(async () => {
  service = new Service("theme settings");
  const state = join(service.root, "state/state");
  mkdirSync(state, { recursive: true });
  writeFileSync(join(state, "plugins.json"), JSON.stringify({ input: { enabled: true }, dialogue: { enabled: true } }));
  await service.start(testDist);
});
test.afterEach(async () => { await service.dispose(); });

const pngPixel = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
const bytes = (value: unknown) => Buffer.isBuffer(value) ? value : Buffer.from(typeof value === "string" ? value : JSON.stringify(value));
const header = { format: "agentop-theme", schema: 1 };
const state = (page: Page, name: string) => page.evaluate((key) => localStorage.getItem(key), name);
const token = (page: Page, name: string) =>
  page.locator("html").evaluate((root, key) => getComputedStyle(root).getPropertyValue(`--${key}`).trim(), name);
const review = (page: Page) => page.getByRole("dialog", { name: "Keep this theme?" });
const settings = (page: Page) => page.getByRole("dialog", { name: "Settings" });
const picker = (page: Page) => settings(page).getByRole("combobox", { name: "Theme", exact: true });
const alertIn = (page: Page) => settings(page).locator(".theme-message");
const installedIds = (page: Page) => page.evaluate(async () => (await window.__themeFixture.list()).map(({ id, confirmed }) => ({ id, confirmed })));
const installedKey = (page: Page, id: string) => page.evaluate(async (want) => {
  const found = (await window.__themeFixture.list()).find((record) => record.id === want);
  return found && `${found.id}@${found.rev}.${found.inst}`;
}, id);
const candidates = (page: Page) => page.evaluate(() => new Promise<number>((resolve, reject) => {
  const open = indexedDB.open("agentop-themes");
  open.onerror = () => reject(open.error);
  open.onsuccess = () => {
    const count = open.result.transaction("candidates").objectStore("candidates").count();
    count.onsuccess = () => { open.result.close(); resolve(count.result); };
  };
}));

async function open(page: Page, url = service.signedInUrl) {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    localStorage.setItem("agentop.fontSize", "17");
  });
  await page.goto(url);
  await expect(page.locator(".link-connected").first()).toBeVisible();
}
async function openSettings(page: Page) {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(settings(page)).toBeVisible();
}
const chooser = (page: Page) => page.locator('input[type="file"][aria-label="Theme file"]');
async function importFile(page: Page, content: unknown, name = "theme.json") {
  await chooser(page).setInputFiles({ name, mimeType: "application/json", buffer: bytes(content) });
}
async function importAndConfirm(page: Page, theme: object) {
  await importFile(page, theme);
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
  await expect.poll(() => state(page, keys.id)).toMatch(new RegExp(`^${(theme as { id: string }).id}@`));
}
const revert = async (page: Page) => {
  await review(page).getByRole("button", { name: "Revert" }).click();
  await expect(review(page)).toHaveCount(0);
};

test("schema 2 file import paints scheme-specific glow and a single isolated busy halo", async ({ page }, info) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.addInitScript(() => {
    window.__themeFixtureSent = 0;
    document.addEventListener("securitypolicyviolation", () => window.__themeFixtureSent!++);
  });
  await page.route(/\/sessions\/[^/]+\/reception$/, (route) => route.fulfill({ json: { enabled: true } }));
  let check: Route | undefined;
  await page.route("**/plugin/input/sessions/*/check", (route) => { check = route; });
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "pulse-buffer" });
  await openSettings(page);
  const appearance = settings(page).getByRole("combobox", { name: "Appearance" });
  const focus = async () => {
    await appearance.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(appearance).toBeFocused();
    await expect(appearance).toHaveCSS("outline-width", "2px");
  };
  const shot = async (name: string, target: Locator) =>
    info.attach(name, { body: await target.screenshot(), contentType: "image/png" });
  await importAndConfirm(page, effectBase);
  await focus();
  await expect(appearance).toHaveCSS("box-shadow", "none");
  await shot("focus-off", appearance);
  await importAndConfirm(page, effectTheme);
  await focus();
  await expect(appearance).toHaveCSS("box-shadow", /inset/);
  await shot("focus-on-dark", appearance);
  await appearance.press("ArrowDown");
  await expect(appearance).toHaveAttribute("aria-expanded", "true");
  await expect(appearance).toHaveCSS("box-shadow", /inset/);
  await page.keyboard.press("Escape");
  const dark = await appearance.evaluate((item) => getComputedStyle(item).boxShadow);
  await page.emulateMedia({ colorScheme: "light" });
  await expect.poll(() => appearance.evaluate((item) => getComputedStyle(item).boxShadow)).not.toBe(dark);
  await expect(appearance).toHaveCSS("box-shadow", /inset/);
  await shot("focus-on-light", appearance);
  await page.keyboard.press("Escape");

  const prompt = page.getByLabel("Prompt for pulse-buffer");
  const beginCheck = async () => {
    check = undefined;
    await prompt.fill("show the checking state");
    await prompt.press("Enter");
    await expect(page.getByText("Checking it against the current work…")).toBeVisible();
    await expect.poll(() => !!check).toBe(true);
  };
  await beginCheck();
  const dot = page.locator(".reception-pulse");
  const composer = page.locator(".composer");
  const animation = () => dot.evaluate((node) => ({
    core: getComputedStyle(node).animationName,
    transform: getComputedStyle(node).transform,
    halo: getComputedStyle(node, "::after").animationName,
    iteration: getComputedStyle(node, "::after").animationIterationCount,
    duration: getComputedStyle(node, "::after").animationDuration,
  }));
  expect(await animation()).toEqual({ core: "none", transform: "none", halo: "theme-busy-halo", iteration: "1", duration: "4.8s" });
  expect(await composer.evaluate((node) => getComputedStyle(node, "::before").content)).toBe("none");
  const frames = [];
  for (const time of [0, 1200, 2400, 3600, 4800]) {
    frames.push(await dot.evaluate((node, at) => {
      const halo = document.getAnimations().find((item) => (item as CSSAnimation).animationName === "theme-busy-halo")!;
      halo.pause();
      halo.currentTime = at;
      return { at, opacity: Number(getComputedStyle(node, "::after").opacity), dot: getComputedStyle(node).backgroundColor };
    }, time));
    if ([0, 2400, 4800].includes(time)) {
      const box = (await dot.boundingBox())!;
      await info.attach(`pulse-${time}ms`, {
        body: await page.screenshot({ clip: { x: box.x - 4, y: box.y - 4, width: box.width + 8, height: box.height + 8 } }),
        contentType: "image/png",
      });
    }
  }
  expect(frames.map(({ opacity }) => opacity)).toEqual([.25, .425, .6, .425, .25]);
  expect(new Set(frames.map(({ dot }) => dot)).size).toBe(1);
  await info.attach("pulse-frames", { body: JSON.stringify(frames), contentType: "application/json" });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect.poll(animation).toMatchObject({ core: "none", halo: "none" });
  await page.emulateMedia({ reducedMotion: "no-preference", forcedColors: "active" });
  await expect.poll(animation).toMatchObject({ core: "none", halo: "none" });
  await expect(dot).toHaveCSS("border-top-style", "solid");
  await expect(page.locator(".tab[data-active]").first()).toHaveCSS("background-image", "none");
  await check!.fulfill({ json: { id: "p1", verdict: "clear", reason: "Test" } });
  await expect(page.getByText("This looks like new work")).toBeVisible();
  await expect(dot).toHaveCount(0);
  await page.emulateMedia({ forcedColors: "none" });
  let clearing: Route | undefined;
  await page.route("**/plugin/input/sessions/*/prompt", (route) => { clearing = route; });
  await page.getByRole("button", { name: "Clear context & send" }).click();
  await expect(page.getByText("Clearing the context, then sending…")).toBeVisible();
  await expect.poll(animation).toMatchObject({ core: "none", halo: "theme-busy-halo", iteration: "1" });
  await expect.poll(() => !!clearing).toBe(true);
  await clearing!.fulfill({ status: 500, json: { detail: "Fixture held the clearing phase." } });
  await expect(dot).toHaveCount(0);
  await page.unroute("**/plugin/input/sessions/*/prompt");
  await page.emulateMedia({ forcedColors: "active" });
  await openSettings(page);
  await focus();
  await expect(appearance).toHaveCSS("box-shadow", "none");
  await appearance.press("ArrowDown");
  await expect(page.locator('[role="option"][data-active]')).toHaveCSS("forced-color-adjust", "none");
  await page.keyboard.press("Escape");
  await page.emulateMedia({ forcedColors: "none" });
  await importAndConfirm(page, {
    ...effectTheme, id: "e2e-effects-static",
    shared: { hooks: { "tab-style": "underline", motion: "none" } },
  });
  await page.keyboard.press("Escape");
  await beginCheck();
  await expect.poll(animation).toMatchObject({ core: "none", halo: "none" });
  await check!.fulfill({ json: { id: "p2", verdict: "clear", reason: "Test" } });
  expect(await page.evaluate(() => window.__themeFixtureSent)).toBe(0);
});

test("schema 2 restores after boot, exports exact bytes, and clears effects on revert, removal and fallback", async ({ page, context }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await open(page);
  await openSettings(page);
  await importAndConfirm(page, effectTheme);
  const html = page.locator("html");
  const accent = () => token(page, "theme-tab-accent");
  const original = (await state(page, keys.id))!;
  const cache = JSON.parse((await state(page, keys.cache))!);
  expect(cache.contract).toBe(2);
  expect(Object.keys(cache)).toEqual(["id", "rev", "inst", "v", "base", "contract", "fonts", "shared", "dark", "light", "hooks"]);
  await expect(html).toHaveAttribute("data-theme-busy-pulse", "");

  const second = await context.newPage();
  await second.emulateMedia({ colorScheme: "dark" });
  let release!: () => void;
  const hold = new Promise<void>((resolve) => { release = resolve; });
  await second.route("**/assets/index-*.js", async (route) => { await hold; await route.continue(); });
  await second.goto(service.url, { waitUntil: "commit" });
  try {
    await expect.poll(() => token(second, "quiet")).toBe("#a7b4c2");
    await expect(second.locator("html[data-theme-effects]")).toHaveCount(0);
    expect(await token(second, "theme-tab-accent")).toBe("");
  } finally {
    release();
  }
  await expect(second.locator("html")).toHaveAttribute("data-theme-busy-pulse", "");
  await expect.poll(accent).toContain("#7aa2ff");
  await page.emulateMedia({ colorScheme: "light" });
  await expect.poll(accent).toContain("#4f46e5");
  await pick(settings(page).getByRole("combobox", { name: "Appearance" }), "dark");
  await expect.poll(accent).toContain("#7aa2ff");

  const replacement = { ...effectTheme, effects: { dark: { glow: "soft" } } };
  await importFile(page, replacement);
  await page.getByRole("button", { name: "Apply and review" }).click();
  await expect(review(page)).toBeVisible();
  await expect.poll(accent).toBe("");
  await revert(page);
  await expect(page.locator("html[data-theme-effects]")).toHaveCount(0);
  await expect(second.locator("html[data-theme-effects]")).toHaveCount(0);
  await expect.poll(() => state(page, keys.cache)).toBeNull();
  const download = page.waitForEvent("download");
  await settings(page).getByRole("button", { name: "Export" }).click();
  expect(readFileSync((await (await download).path())!, "utf8")).toBe(JSON.stringify(effectTheme));
  await pick(picker(page), original);
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(html).toHaveAttribute("data-theme-busy-pulse", "");
  await settings(page).getByRole("button", { name: "Remove" }).click();
  await settings(page).getByRole("alert").getByRole("button", { name: "Remove", exact: true }).click();
  await expect(page.locator("html[data-theme-effects]")).toHaveCount(0);
  await expect.poll(() => state(page, keys.cache)).toBeNull();
  await second.close();
  await page.evaluate((raw) => {
    localStorage.setItem("agentop.themeId", "missing@0123456789abcdef.42");
    localStorage.setItem("agentop.themeCache", JSON.stringify({
      ...raw, id: "missing", rev: "0123456789abcdef", inst: 42, effects: { pulse: "gentle" },
    }));
  }, cache);
  await page.reload();
  await expect(page.getByText(/selected theme is missing/)).toBeVisible();
  await expect(page.locator("html[data-theme-effects]")).toHaveCount(0);
  expect(await accent()).toBe("");
  await expect.poll(() => state(page, keys.id)).toBe("default");
});

function frames(page: Page) {
  const sockets: string[] = [];
  const leases: string[] = [];
  const resizes: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/auth/ticket") && request.postDataJSON()?.purpose === "terminal") leases.push(request.url());
  });
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    sockets.push(socket.url());
    socket.on("framesent", ({ payload }) => {
      if (!Buffer.isBuffer(payload) && JSON.parse(payload).type === "resize") resizes.push(socket.url());
    });
  });
  return { sockets, leases, resizes, counts: () => [sockets.length, leases.length, resizes.length] };
}

test("A import, select, Confirm, live apply and reload persist through sign-in and a second connection without touching the terminal", async ({ page }) => {
  const sent = frames(page);
  const other = new Service("theme peer");
  try {
    await other.start();
    await open(page);
    await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "stays-connected" });
    await expect.poll(() => sent.resizes.length).toBe(1);
    const before = sent.counts();
    await openSettings(page);
    await expect(picker(page)).toHaveAttribute("data-value", "default");
    expect(await optionsOf(picker(page))).toEqual(["default=Default"]);
    await importFile(page, expressive);
    await expect(review(page)).toBeVisible();
    await expect.poll(() => token(page, "radius-md")).toBe("12px");
    expect((await state(page, keys.id)) ?? "").not.toMatch(/^e2e-expressive@/);
    await review(page).getByRole("button", { name: "Confirm" }).click();
    await expect(review(page)).toHaveCount(0);
    const key = (await state(page, keys.id))!;
    expect(key).toMatch(/^e2e-expressive@[0-9a-f]{16}\.1$/);
    await expect(picker(page)).toHaveAttribute("data-value", key);
    await expect(picker(page)).toHaveText("E2E expressive");
    expect(await picker(page).evaluate((node) => getComputedStyle(node).fontFamily)).toMatch(/^system-ui/);
    expect(sent.counts()).toEqual(before);
    await page.keyboard.press("Escape");

    await page.reload();
    await expect(page.locator(".link-connected").first()).toBeVisible();
    await expect.poll(() => token(page, "radius-md")).toBe("12px");
    await openSettings(page);
    await expect(picker(page)).toHaveText("E2E expressive");
    await page.keyboard.press("Escape");

    await page.locator(".switcher-current").click();
    await page.getByRole("menuitem", { name: "Connect to a service" }).click();
    const connection = page.getByRole("dialog");
    await connection.getByLabel("Address").fill(other.connectInfo);
    await connection.getByRole("button", { name: "Test connection" }).click();
    await expect(connection.getByText("Found an agentop service")).toBeVisible();
    await connection.getByRole("button", { name: "Add and connect" }).click();
    await expect(page.locator(".switcher-current")).toContainText("theme peer");
    expect(await token(page, "radius-md")).toBe("12px");
    await openSettings(page);
    await expect(picker(page)).toHaveText("E2E expressive");
    await page.keyboard.press("Escape");

    await page.evaluate(() => {
      localStorage.removeItem("agentop.connections");
      localStorage.removeItem("agentop.active");
      sessionStorage.clear();
    });
    await page.goto(service.url);
    await expect(page.getByRole("heading", { name: /^Enter the token for/ })).toBeVisible();
    expect(await token(page, "radius-md")).toBe("12px");
    expect(await token(page, "border-width")).toBe("2px");
  } finally {
    await other.dispose();
  }
});

test("B a theme is data: every rejection is specific, writes nothing and leaves Default", async ({ page }) => {
  await open(page);
  await openSettings(page);
  const font = (data: string) => ({ ...header, id: "bad-font", name: "Bad font", fonts: { ui: [{ weight: 400, data }] } });
  const cases: [string, unknown, RegExp][] = [
    ["malformed JSON", "{ not json", /not valid JSON/],
    ["not UTF-8", Buffer.from([0x7b, 0xff, 0xfe, 0x7d]), /UTF-8/],
    ["future schema", { ...header, schema: 6, id: "x", name: "X" }, /newer agentop/],
    ["wrong format", { format: "other", schema: 1, id: "x", name: "X" }, /Unrecognized theme format/],
    ["reserved id", { ...header, id: "default", name: "Mine" }, /Invalid theme ID/],
    ["path traversal id", { ...header, id: "../../evil", name: "Evil" }, /Invalid theme ID/],
    ["path-like id", { ...header, id: "a/b", name: "Evil" }, /Invalid theme ID/],
    ["duplicate key", `{"format":"agentop-theme","schema":1,"id":"dup","name":"A","name":"B"}`, /Duplicate JSON key: "name"/],
    ["duplicate nested key", `{"format":"agentop-theme","schema":1,"id":"dup","name":"A","shared":{"ink":"#000000","ink":"#111111"}}`, /Duplicate JSON key: "ink"/],
    ["css injection", { ...header, id: "inj", name: "Inj", shared: { text: "#ffffff;}body{display:none" } }, /Invalid theme token: text/],
    ["url() value", { ...header, id: "url", name: "Url", shared: { "shadow-card": "0px 0px 0px url(https://example.com/x)" } }, /Invalid theme token: shadow-card/],
    ["out of bounds", { ...header, id: "big", name: "Big", shared: { "radius-md": "40px" } }, /Invalid theme token: radius-md/],
    ["bad hook", { ...header, id: "hk", name: "Hk", shared: { hooks: { motion: "wild" } } }, /Invalid theme hook: motion/],
    ["hooks per scheme", { ...header, id: "hk", name: "Hk", dark: { hooks: {} } }, /hooks must be shared/],
    ["duplicate face", { ...header, id: "face", name: "Face", fonts: { ui: [{ weight: 400, data: "d09GMg==" }, { weight: 400, data: "d09GMg==" }] } }, /Duplicate theme font face: ui 400/],
    ["font not WOFF2", font("AAAAAAAA"), /ui 400 must be WOFF2/],
    ["font not base64", font("%%%"), /ui 400 is not valid base64/],
    ["font url", font("https://example.com/f.woff2"), /not valid base64/],
    ["image url", { ...header, id: "img", name: "Img", images: { backdrop: "https://example.com/b.png" } }, /Other URLs are never loaded/],
    ["image blob url", { ...header, id: "img", name: "Img", images: { backdrop: "blob:https://example.com/1" } }, /Other URLs are never loaded/],
    ["image svg", { ...header, id: "img", name: "Img", images: { backdrop: "data:image/svg+xml;base64,PHN2Zy8+" } }, /Other URLs are never loaded/],
    ["image magic mismatch", { ...header, id: "img", name: "Img", images: { backdrop: "data:image/png;base64,d09GMg==" } }, /not a valid PNG/],
    ["unknown image slot", { ...header, id: "img", name: "Img", images: { icon: "x" } }, /Unknown theme image slot: icon/],
    ["image too large", { ...header, id: "img", name: "Img", images: { backdrop: "data:image/png;base64," + btoa("\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + "\x00\x00\x10\x01".repeat(2) + "\x00".repeat(9)) } }, /4097x4097/],
  ];
  for (const [label, content, expected] of cases) {
    await importFile(page, content);
    await expect(alertIn(page), label).toHaveText(expected);
    await expect(alertIn(page)).toHaveAttribute("role", "alert");
    await expect(review(page)).toHaveCount(0);
    expect(await installedIds(page), label).toEqual([]);
    expect(await state(page, keys.pending), label).toBeNull();
    expect(await state(page, keys.cache), label).toBeNull();
    expect(await token(page, "radius-md"), label).toBe("6px");
  }
  await expect(picker(page)).toHaveAttribute("data-value", "default");
});

test("B oversized files are refused from their size, before they are read", async ({ page }) => {
  await page.addInitScript(() => {
    const count = { reads: 0 };
    (window as unknown as { __reads: typeof count }).__reads = count;
    for (const name of ["arrayBuffer", "text", "stream", "bytes"] as const) {
      const original = (Blob.prototype as unknown as Record<string, (...args: unknown[]) => unknown>)[name];
      if (!original) continue;
      (Blob.prototype as unknown as Record<string, unknown>)[name] = function (this: Blob, ...args: unknown[]) {
        count.reads++;
        return original.apply(this, args);
      };
    }
  });
  await open(page);
  await openSettings(page);
  await chooser(page).setInputFiles({ name: "huge.json", mimeType: "application/json", buffer: Buffer.alloc(6 * 1024 * 1024 + 1, 0x20) });
  await expect(alertIn(page)).toHaveText(/exceeds 6 MiB/);
  expect(await page.evaluate(() => (window as unknown as { __reads: { reads: number } }).__reads.reads)).toBe(0);
  await importFile(page, { ...palette });
  await expect(review(page)).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { __reads: { reads: number } }).__reads.reads)).toBeGreaterThan(0);
  await revert(page);
});

test("B unknown names are accepted with a warning that lists them and are never applied", async ({ page }) => {
  await open(page);
  await openSettings(page);
  await importFile(page, { ...palette, id: "warn", name: "Warn", mystery: 1, shared: { ...palette.shared, "background-image": "url(https://example.com/x.png)", hooks: { sparkle: "on" } } });
  await expect(review(page)).toBeVisible();
  await expect(alertIn(page)).toContainText("Unknown theme field: mystery");
  await expect(alertIn(page)).toContainText("Unknown theme value: shared.background-image");
  await expect(alertIn(page)).toContainText("Unknown theme value: shared.hooks.sparkle");
  expect(await page.evaluate(() => document.getElementById("agentop-theme")?.textContent ?? "")).not.toMatch(/url\(|background-image|sparkle/);
  await revert(page);
});

test("B storage that is missing or full refuses with a notice and keeps Default", async ({ browser }) => {
  const cases: [string, () => void, RegExp][] = [
    ["no IndexedDB", () => { Object.defineProperty(window, "indexedDB", { value: undefined, configurable: true }); }, /no IndexedDB/],
    ["no localStorage writes", () => {
      const set = Storage.prototype.setItem;
      Storage.prototype.setItem = function (name: string, value: string) {
        if ((window as unknown as { __armed?: boolean }).__armed) throw new DOMException("denied", "SecurityError");
        return set.call(this, name, value);
      };
    }, /refuses to save site data/],
    ["quota", () => {
      const put = IDBObjectStore.prototype.put;
      IDBObjectStore.prototype.put = function (this: IDBObjectStore, ...args: Parameters<IDBObjectStore["put"]>) {
        if ((window as unknown as { __armed?: boolean }).__armed) throw new DOMException("full", "QuotaExceededError");
        return put.apply(this, args);
      };
    }, /no room left/],
  ];
  for (const [label, install, expected] of cases) {
    const context = await browser.newContext({ viewport: { width: 1360, height: 820 } });
    const page = await context.newPage();
    try {
      await page.addInitScript(install);
      await open(page);
      await openSettings(page);
      await page.evaluate(() => { (window as unknown as { __armed: boolean }).__armed = true; });
      await importFile(page, palette);
      await expect(alertIn(page), label).toHaveText(expected);
      await expect(alertIn(page)).toContainText(/Nothing changed/);
      await expect(review(page)).toHaveCount(0);
      expect((await state(page, keys.id)) ?? "default", label).toBe("default");
      await page.evaluate(() => { (window as unknown as { __armed: boolean }).__armed = false; });
      expect(await state(page, keys.pending), label).toBeNull();
      expect(await token(page, "ansi-0"), label).toBe("");
      if (label === "quota") expect(await installedIds(page)).toEqual([]);
    } finally {
      await context.close();
    }
  }
});

test("C contrast: a partial theme that keeps legacy ratios imports; one that worsens them is refused with every failing pair", async ({ page }) => {
  await open(page);
  await openSettings(page);
  await importFile(page, { ...header, id: "calm", name: "Calm", dark: { action: "#9db2ff" } });
  await expect(review(page)).toBeVisible();
  await expect(alertIn(page)).toContainText(/pairs keep the contrast limits Default already has/);
  await revert(page);

  const failing = {
    ...header, id: "dim", name: "Dim",
    dark: { text: "#6a7280", focus: "#1c222b", "control-line": "#222a35" },
  };
  await importFile(page, failing);
  await expect(alertIn(page)).toHaveAttribute("role", "alert");
  await expect(alertIn(page)).toContainText('"Dim" is not readable enough');
  const lines = await alertIn(page).locator("li").allTextContents();
  const text = lines.filter((line) => /dark text \//.test(line));
  const nonText = lines.filter((line) => /dark (focus|control-line) \//.test(line));
  expect(text.length).toBeGreaterThan(0);
  expect(nonText.length).toBeGreaterThan(0);
  for (const line of text) expect(line).toMatch(/: \d\.\d\d < (4\.50|\d\.\d\d)$/);
  for (const line of nonText) expect(line).toMatch(/: \d\.\d\d < 3\.00$/);
  expect(lines.every((line) => /^(dark|light) .+ \/ .+: \d+\.\d\d < \d+\.\d\d$/.test(line))).toBe(true);
  expect(await installedIds(page)).toEqual([{ id: "calm", confirmed: false }]);
  expect(await state(page, keys.pending)).toBeNull();
});

test("D a pending review in one tab refuses import, removal and other themes in every tab, except Default", async ({ page, context }) => {
  await open(page);
  await openSettings(page);
  await importAndConfirm(page, outlined);
  const second = await context.newPage();
  await second.goto(service.signedInUrl);
  await expect(second.locator(".link-connected").first()).toBeVisible();
  await openSettings(second);
  await expect(picker(second)).toHaveText("E2E outline");
  const importButton = (p: Page) => settings(p).getByRole("button", { name: "Import theme…" });
  await expect(importButton(second)).toBeEnabled();

  await importFile(page, expressive);
  await expect(review(page)).toBeVisible();
  for (const other of [second]) {
    await expect(importButton(other)).toBeDisabled();
    await expect(settings(other).getByRole("button", { name: /^Remove / }).first()).toBeDisabled();
    await expect(settings(other).getByText(/waiting for confirmation/)).toBeVisible();
    await picker(other).click();
    await expect(other.getByRole("option", { name: "Default" })).not.toHaveAttribute("aria-disabled", "true");
    await expect(other.getByRole("option", { name: "E2E expressive" })).toHaveAttribute("aria-disabled", "true");
    await expect(other.getByRole("option", { name: "E2E outline" })).toHaveAttribute("aria-disabled", "true");
    await other.keyboard.press("Escape");
  }
  await expect(importButton(second)).toBeDisabled();
  await revert(page);
  await expect(importButton(second)).toBeEnabled();
  await expect(settings(second).getByRole("button", { name: /^Remove / }).first()).toBeEnabled();
  await second.close();
});

test("E remove is separate from selection; Default is never listed, removed or overwritten", async ({ page }) => {
  await open(page);
  await openSettings(page);
  await importAndConfirm(page, expressive);
  await importFile(page, outlined);
  await review(page).getByRole("button", { name: "Revert" }).click();
  await expect(review(page)).toHaveCount(0);
  const list = settings(page).getByRole("list", { name: "Installed themes" });
  await expect(list.getByRole("listitem")).toHaveCount(2);
  await expect(list.getByText("Default")).toHaveCount(0);
  expect(await installedIds(page)).toHaveLength(2);

  await list.getByRole("button", { name: "Remove E2E outline" }).click();
  const prompt = settings(page).getByRole("alert").filter({ hasText: /Remove "E2E outline"/ });
  await expect(prompt.getByRole("button", { name: "Cancel" })).toBeFocused();
  await prompt.getByRole("button", { name: "Cancel" }).click();
  await expect(list.getByRole("button", { name: "Remove E2E outline" })).toBeFocused();
  expect(await installedIds(page)).toHaveLength(2);
  await list.getByRole("button", { name: "Remove E2E outline" }).click();
  await prompt.getByRole("button", { name: "Remove" }).click();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  expect((await installedIds(page)).map(({ id }) => id)).toEqual(["e2e-expressive"]);
  await expect(settings(page).getByRole("button", { name: "Import theme…" })).toBeFocused();

  await pick(picker(page), (await installedKey(page, "e2e-expressive"))!);
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
  await list.getByRole("button", { name: "Remove E2E expressive" }).click();
  await expect(settings(page).getByRole("alert").filter({ hasText: "It is in use, so Default is restored first" })).toBeVisible();
  await settings(page).getByRole("alert").getByRole("button", { name: "Remove" }).click();
  await expect(settings(page).getByRole("list", { name: "Installed themes" })).toHaveCount(0);
  await expect(picker(page)).toHaveAttribute("data-value", "default");
  expect(await state(page, keys.id)).toBe("default");
  expect(await token(page, "radius-md")).toBe("6px");
  expect(await installedIds(page)).toEqual([]);

  await importFile(page, { ...header, id: "default", name: "Default" });
  await expect(alertIn(page)).toHaveText(/Invalid theme ID/);
});

test("F re-import: identical bytes are a no-op, Cancel writes nothing, Apply and review stages and Confirm promotes", async ({ page }) => {
  await open(page);
  await openSettings(page);
  await importAndConfirm(page, outlined);
  const first = await state(page, keys.id);
  await importFile(page, outlined);
  await expect(alertIn(page)).toHaveText(/already installed with identical contents/);
  await expect(review(page)).toHaveCount(0);

  const changed = { ...outlined, name: "E2E outline v2", shared: { ...outlined.shared, "radius-sm": "2px" } };
  await importFile(page, changed);
  const prompt = settings(page).getByRole("alert").filter({ hasText: /would replace/ });
  await expect(prompt).toBeVisible();
  await expect(prompt.getByRole("button", { name: "Cancel" })).toBeFocused();
  await prompt.getByRole("button", { name: "Cancel" }).click();
  await expect(settings(page).getByRole("button", { name: "Import theme…" })).toBeFocused();
  expect(await candidates(page)).toBe(0);
  expect(await state(page, keys.pending)).toBeNull();
  expect(await state(page, keys.id)).toBe(first);
  await expect(picker(page)).toHaveText("E2E outline");

  await importFile(page, changed);
  await prompt.getByRole("button", { name: "Apply and review" }).click();
  await expect(review(page)).toBeVisible();
  expect(await candidates(page)).toBe(1);
  expect(await state(page, keys.id)).toBe(first);
  await revert(page);
  await expect.poll(() => candidates(page)).toBe(0);
  await expect(picker(page)).toHaveAttribute("data-value", "default");
  expect((await installedIds(page))).toEqual([{ id: "e2e-outline", confirmed: true }]);

  await importFile(page, changed);
  await prompt.getByRole("button", { name: "Apply and review" }).click();
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
  await expect.poll(() => state(page, keys.id)).not.toBe(first);
  await expect(picker(page)).toHaveText("E2E outline v2");
  await expect(settings(page).getByRole("list", { name: "Installed themes" }).getByRole("listitem")).toHaveCount(1);
});

test("G the whole flow works from the keyboard with focus returned", async ({ page }) => {
  // Playwright catches choosers only while something listens, and turning that on can lose a race with the Enter below.
  page.on("filechooser", () => {});
  await open(page);
  await openSettings(page);
  await importAndConfirm(page, outlined);
  await importFile(page, expressive);
  await revert(page);
  const trigger = picker(page);
  await trigger.focus();
  await page.keyboard.press("Enter");
  await expect(trigger).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  await expect(review(page)).toBeVisible();
  await expect(review(page).getByRole("button", { name: "Revert" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(review(page)).toHaveCount(0);
  await expect(picker(page)).toHaveAttribute("data-value", "default");

  await page.keyboard.press("Tab");
  const importButton = settings(page).getByRole("button", { name: "Import theme…" });
  await expect(importButton).toBeFocused();
  const [chosen] = await Promise.all([page.waitForEvent("filechooser"), page.keyboard.press("Enter")]);
  await chosen.setFiles({ name: "t.json", mimeType: "application/json", buffer: bytes({ ...outlined, name: "Changed" }) });
  const prompt = settings(page).getByRole("alert").filter({ hasText: /would replace/ });
  await expect(prompt.getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(importButton).toBeFocused();

  await settings(page).getByRole("button", { name: "Remove E2E expressive" }).focus();
  await page.keyboard.press("Enter");
  const remove = settings(page).getByRole("alert").filter({ hasText: /Remove "E2E expressive"/ });
  await expect(remove.getByRole("button", { name: "Cancel" })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(remove.getByRole("button", { name: "Remove" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(settings(page).getByRole("button", { name: "Remove E2E expressive" })).toHaveCount(0);
  await expect(importButton).toBeFocused();
});

test("H E14 packaged fonts and a backdrop import under the built CSP with no violation; an engine that cannot load fonts refuses", async ({ page }) => {
  const violations: string[] = [];
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      ((window as unknown as { __violations: string[] }).__violations ??= []).push(`${event.violatedDirective} ${event.blockedURI}`);
    });
  });
  page.on("console", (message) => { if (/Content Security Policy|Refused to/.test(message.text())) violations.push(message.text()); });
  await open(page);
  await openSettings(page);
  const rich = { ...fontTheme(), id: "e2e-assets", name: "E2E assets", images: { backdrop: `data:image/png;base64,${pngPixel}` } };
  await importFile(page, rich);
  await expect(review(page)).toBeVisible();
  await expect.poll(() => page.evaluate(() => [...document.fonts].filter((face) => face.family.startsWith("agentop-theme-")).map((face) => face.status))).toEqual(["loaded", "loaded", "loaded"]);
  await expect(page.locator("html")).toHaveAttribute("data-theme-image", /.*/);
  expect(await picker(page).evaluate((node) => getComputedStyle(node).fontFamily)).toMatch(/^system-ui/);
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
  await page.reload();
  await expect(page.locator(".link-connected").first()).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-theme-image", /.*/);
  expect(await page.evaluate(() => (window as unknown as { __violations?: string[] }).__violations ?? [])).toEqual([]);
  expect(violations).toEqual([]);

  await openSettings(page);
  await page.getByRole("button", { name: "Remove E2E assets" }).click();
  await settings(page).getByRole("alert").getByRole("button", { name: "Remove" }).click();
  await expect(page.locator("html")).not.toHaveAttribute("data-theme-image", /.*/);
  await expect(alertIn(page)).toHaveText('Removed "E2E assets".');
  await page.evaluate(() => { FontFace.prototype.load = () => Promise.reject(new Error("unsupported")); });
  await importFile(page, fontTheme());
  await expect(alertIn(page)).toHaveText(/fonts could not be imported/);
  await expect(review(page)).toHaveCount(0);
  expect(await installedIds(page)).toEqual([]);
  expect(await token(page, "code")).not.toContain("agentop-theme");
});

test("I export downloads the stored bytes", async ({ page }) => {
  await open(page);
  await openSettings(page);
  const text = JSON.stringify(outlined, null, 3);
  await importFile(page, text);
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
  const [download] = await Promise.all([page.waitForEvent("download"), settings(page).getByRole("button", { name: "Export E2E outline" }).click()]);
  expect(download.suggestedFilename()).toBe("e2e-outline.json");
  expect(readFileSync((await download.path())!).toString()).toBe(text);
});

test.describe("phone", () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  for (const scheme of ["dark", "light"] as const) {
    test(`J 390x844 Settings with the theme controls does not overflow (${scheme}), touch targets and reduced motion hold`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
      await open(page);
      await openSettings(page);
      await importAndConfirm(page, expressive);
      await importFile(page, { ...outlined, id: "a-theme-with-a-very-long-identifier-that-keeps-going", name: "AVeryLongThemeNameWithoutAnySpacesThatMustWrapInsideTheNarrowDialog".slice(0, 64) });
      await expect(review(page)).toBeVisible();
      await review(page).getByRole("button", { name: "Confirm" }).click();
      await expect(review(page)).toHaveCount(0);
      await importFile(page, { ...header, id: "dim", name: "Dim", dark: { text: "#6a7280", focus: "#1c222b" }, light: { text: "#9a9a9a" } });
      await expect(alertIn(page)).toBeVisible();
      const overflow = await page.evaluate(() => {
        const dialog = document.querySelector<HTMLElement>("dialog.dialog")!;
        return { page: document.documentElement.scrollWidth - innerWidth, body: document.body.scrollWidth - innerWidth, dialog: dialog.scrollWidth - dialog.clientWidth };
      });
      expect(overflow).toEqual({ page: 0, body: 0, dialog: 0 });
      for (const control of [picker(page), settings(page).getByRole("button", { name: "Import theme…" }), settings(page).getByRole("button", { name: /^(Export|Remove) / })]) {
        for (const handle of await control.elementHandles()) {
          const box = (await handle.boundingBox())!;
          expect(box.height).toBeGreaterThanOrEqual(44);
          expect(box.width).toBeGreaterThanOrEqual(44);
        }
      }
      const motion = await settings(page).locator(".theme-list button, .theme-actions button, .select-trigger").evaluateAll((all) =>
        all.map((node) => { const style = getComputedStyle(node); return `${style.transitionDuration}|${style.animationName}`; }));
      for (const entry of motion) expect(entry).toMatch(/^0s(, 0s)*\|none$/);
      await settings(page).screenshot({ path: join(process.env.THEME_SHOTS ?? tmpdir(), `settings-${scheme}-390.png`) });
    });
  }
});
