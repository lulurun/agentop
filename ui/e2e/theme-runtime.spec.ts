import { expect, test, type Page } from "@playwright/test";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { build } from "vite";
import { fnv1a64 } from "../src/theme/default";
import { contractVersion, themeCacheBase } from "../src/theme/grammar";
import { standardAnsi } from "../src/theme/contrast";
import { keys, type PendingTheme } from "../src/theme/activation";
import { effectBase, effectTheme, expressive, fixtureRuntime, fontTheme, outlined, palette } from "./theme-fixtures";
import { Service } from "./service";
import { startSessionFromForm } from "./start";
import { pick } from "./select";

let testDist: string;
let service: Service;

test.beforeAll(async () => {
  testDist = mkdtempSync(join(tmpdir(), "agentop-theme-fixture-dist-"));
  await build({ plugins: [fixtureRuntime()], logLevel: "error", build: { outDir: testDist } });
});

test.afterAll(() => rmSync(testDist, { recursive: true, force: true }));

test.beforeEach(async () => {
  service = new Service("theme fixture");
  const state = join(service.root, "state/state");
  mkdirSync(state, { recursive: true });
  writeFileSync(join(state, "plugins.json"), JSON.stringify({ input: { enabled: true }, dialogue: { enabled: true } }));
  await service.start(testDist);
});

const frameLogs = new WeakMap<Page, () => object>();
test.afterEach(async ({ page }, info) => {
  const collect = frameLogs.get(page);
  if (collect) await info.attach("terminal-websocket-frames", { body: JSON.stringify(collect()), contentType: "application/json" });
  await service.dispose();
});

async function open(page: Page, url = service.signedInUrl) {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    localStorage.setItem("agentop.fontSize", "17");
  });
  await page.goto(url);
  await expect(page.locator(".link-connected").first()).toBeVisible();
}

const token = (page: Page, name: string) =>
  page.locator("html").evaluate((root, key) => getComputedStyle(root).getPropertyValue(`--${key}`).trim(), name);
const state = (page: Page, name: string) => page.evaluate((key) => localStorage.getItem(key), name);
const review = (page: Page) => page.getByRole("dialog", { name: "Keep this theme?" });

async function install(page: Page, theme: object, replace = false) {
  expect(await page.evaluate(([fixture, allow]) => window.__themeFixture.install(
    new TextEncoder().encode(JSON.stringify(fixture)), allow,
  ), [theme, replace] as const)).toBe("pending");
  await expect(review(page)).toBeVisible();
}

async function confirm(page: Page) {
  await review(page).getByRole("button", { name: "Confirm" }).click();
  await expect(review(page)).toHaveCount(0);
}

async function active(page: Page, id: string) {
  await expect.poll(() => state(page, keys.id)).toMatch(id === "default" ? /^default$/ : new RegExp(`^${id}[@]`));
}

async function installed(page: Page) {
  return page.evaluate(async () => (await window.__themeFixture.list()).map(({ inst, id, rev, confirmed }) => ({ inst, id, rev, confirmed })));
}

function frames(page: Page) {
  const sockets: string[] = [];
  const leases: string[] = [];
  const resizes: { socket: string; cols: number; rows: number }[] = [];
  const inputs: Buffer[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/auth/ticket") && request.postDataJSON()?.purpose === "terminal") leases.push(request.url());
  });
  page.on("websocket", (socket) => {
    if (!/terminal/.test(socket.url())) return;
    sockets.push(socket.url());
    socket.on("framesent", ({ payload }) => {
      if (Buffer.isBuffer(payload)) inputs.push(payload);
      else {
        const value = JSON.parse(payload);
        if (value.type === "resize") resizes.push({ socket: socket.url(), cols: value.cols, rows: value.rows });
      }
    });
  });
  frameLogs.set(page, () => ({
    sockets: sockets.map((url) => new URL(url).pathname),
    leases: leases.length,
    resizes: resizes.map(({ socket, cols, rows }) => ({ connection: sockets.indexOf(socket), cols, rows })),
    inputFrameCount: inputs.length,
  }));
  return { sockets, leases, resizes, inputs, counts: () => [sockets.length, leases.length, resizes.length] };
}

const editor = (page: Page) => page.locator('.tab-pane:not([hidden]) .xterm-helper-textarea').first();

test("E7 E12 color, Appearance and OS scheme keep the same live lease, buffer, focus and match", async ({ page }) => {
  const sent = frames(page);
  await page.emulateMedia({ colorScheme: "dark" });
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "color-buffer" });
  await expect.poll(() => sent.sockets.length).toBe(1);
  await expect.poll(() => sent.resizes.length).toBe(1);
  await page.getByRole("button", { name: "Type in the terminal" }).click();
  await expect(editor(page)).not.toHaveAttribute("readonly", "");
  await editor(page).focus();
  await page.keyboard.type("scrollback marker");
  await page.keyboard.press("Enter");
  const content = page.locator(".xterm-rows").first();
  await expect(content).toContainText("got: scrollback marker");
  const element = await editor(page).elementHandle();
  const before = sent.counts();
  const ansi = () => page.evaluate(() => {
    const terminal = window.__themeFixtureTerminal?.[0] as unknown as { _core: { _themeService: { colors: { ansi: { css: string }[] } } } };
    return terminal._core._themeService.colors.ansi.slice(0, 16).map(({ css }) => css);
  });
  expect(await ansi()).toEqual(standardAnsi);

  await install(page, palette);
  expect(await token(page, "ansi-0")).toBe("#5a6270");
  expect(await token(page, "ansi-1")).toBe("");
  expect(await ansi()).toEqual(["#5a6270", ...standardAnsi.slice(1)]);
  await confirm(page);
  await expect(editor(page)).toBeFocused();
  await expect(content).toContainText("got: scrollback marker");

  await page.locator(".terminal-search-open").first().click({ force: true });
  await page.getByRole("textbox", { name: "Search terminal" }).fill("scrollback marker");
  await expect(page.locator(".terminal .pane-search [role=status]")).toContainText("of");
  const selection = await page.locator(".xterm-selection > div").first().boundingBox();
  await page.emulateMedia({ colorScheme: "light" });
  await expect.poll(() => token(page, "ink")).toBe("#eef1f5");
  await expect.poll(() => token(page, "ansi-0")).toBe("");
  await expect.poll(ansi).toEqual(standardAnsi);
  await expect.poll(() => page.locator(".xterm-selection > div").first().boundingBox()).toEqual(selection);
  await expect(page.getByRole("textbox", { name: "Search terminal" })).toBeFocused();
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await pick(page.getByRole("combobox", { name: "Appearance" }), "dark");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  expect(await state(page, keys.appearance)).toBe("dark");
  await page.keyboard.press("Escape");
  await editor(page).focus();
  expect(await editor(page).evaluate((node, prior) => node === prior, element)).toBe(true);
  const previousInput = sent.inputs.length;
  await page.keyboard.type("x");
  await expect.poll(() => sent.inputs.length).toBe(previousInput + 1);
  expect(sent.inputs.at(-1)?.toString()).toBe("x");
  expect(sent.counts()).toEqual(before);
  const confirmed = await state(page, keys.id);
  for (const chord of ["Control+Alt+Shift+KeyR", "Control+Alt+Shift+Digit0"]) {
    await expect(editor(page)).toBeFocused();
    await page.keyboard.press(chord);
    await active(page, "default");
    expect(sent.inputs.length).toBe(previousInput + 1);
    expect(sent.counts()).toEqual(before);
    if (chord.endsWith("KeyR")) {
      expect(await page.evaluate((key) => window.__themeFixture.select(key!), confirmed)).toBe(true);
      await confirm(page);
    }
  }
});

test("E7 E8 settled packaged fonts refit an open composer once and preserve its draft and size setting", async ({ page }) => {
  const sent = frames(page);
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "font-buffer" });
  await expect.poll(() => sent.resizes.length).toBe(1);
  const composer = page.locator(".composer textarea");
  await composer.fill("the current draft ".repeat(18));
  // The taller composer resizes the terminal too, a moment later.
  await expect.poll(() => sent.resizes.length).toBe(2);
  const before = sent.counts();
  await install(page, fontTheme());
  await confirm(page);
  await expect(composer).toBeFocused();
  await expect(composer).toHaveValue("the current draft ".repeat(18));
  const family = await token(page, "code");
  expect(family).toMatch(/^"agentop-theme-e2e-package-fonts-.*-code",\s*"JetBrains Mono"/);
  const faces = await page.evaluate(() => [...document.fonts].filter((face) => face.family.startsWith("agentop-theme-")).map((face) => face.status));
  expect(faces).toEqual(["loaded", "loaded", "loaded"]);
  expect(await state(page, "agentop.fontSize")).toBe("17");
  expect(await page.evaluate(() => window.__themeFixtureTerminal?.[0]?.options.fontSize)).toBe(17);
  expect(sent.counts().slice(0, 2)).toEqual(before.slice(0, 2));
  expect(sent.resizes.length - before[2]).toBeLessThanOrEqual(1);
  await expect(page.locator(".xterm-rows").first()).toContainText("fake agent ready");
});

test("E9 G1 double Confirm shares one activation and stalled Confirm cannot overwrite a revert", async ({ page }) => {
  await open(page);
  await install(page, expressive);
  await confirm(page);
  await active(page, expressive.id);
  const previous = await state(page, keys.id);
  const second = { ...expressive, name: "Second staged revision" };
  await install(page, second, true);
  expect(await state(page, keys.id)).toBe(previous);
  await page.evaluate(() => {
    const storage = window.__themeFixtureStorage;
    const promote = storage.promote;
    window.__themeFixtureSent = 0;
    storage.promote = async function (...args) {
      window.__themeFixtureSent!++;
      await promote.apply(this, args);
      await new Promise<void>((resolve) => { window.__themeFixtureRelease = resolve; });
    };
    void window.__themeFixture.confirm();
    void window.__themeFixture.confirm();
  });
  await expect.poll(() => page.evaluate(() => typeof window.__themeFixtureRelease)).toBe("function");
  expect(await page.evaluate(() => window.__themeFixtureSent)).toBe(1);
  await review(page).getByRole("button", { name: "Revert" }).click();
  await active(page, "default");
  await page.evaluate(() => window.__themeFixtureRelease?.());
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: expressive.id, confirmed: true, inst: Number(previous?.split(".").at(-1)) })]);
  expect(await state(page, keys.pending)).toBeNull();
  expect(await state(page, keys.cache)).toBeNull();
  await page.reload();
  await expect.poll(() => token(page, "radius-md")).toBe("6px");
});

for (const phase of ["before", "after"] as const) {
  for (const gesture of ["timer", "Escape", "Revert", "Control+Alt+Shift+KeyR", "Control+Alt+Shift+Digit0", "Default selection", "tab"] as const) {
    test(`E9 G1 ${gesture} cancels Confirm ${phase} promotion`, async ({ page, context }) => {
      await open(page);
      await install(page, outlined);
      await confirm(page);
      const prior = await state(page, keys.id);
      await install(page, { ...outlined, name: "Stalled second revision" }, true);
      await page.evaluate((phase) => {
        const storage = window.__themeFixtureStorage;
        const promote = storage.promote;
        storage.promote = async function (...args) {
          if (phase === "after") await promote.apply(this, args);
          await new Promise<void>((resolve) => { window.__themeFixtureRelease = resolve; });
          if (phase === "before") await promote.apply(this, args);
        };
        window.__themeFixtureConfirmation = window.__themeFixture.confirm();
      }, phase);
      await expect.poll(() => page.evaluate(() => typeof window.__themeFixtureRelease)).toBe("function");
      expect(await page.evaluate(() => window.__themeFixture.select("unrelated@abcdef0123456789.2"))).toBe(false);
      if (gesture === "timer") {
        // Trigger visibility handling with a clock beyond the persisted deadline.
        await page.evaluate(() => {
          const original = Date.now;
          Date.now = () => original() + 16_000;
          document.dispatchEvent(new Event("visibilitychange"));
          Date.now = original;
        });
      } else if (gesture === "Default selection") {
        await page.evaluate(() => window.__themeFixture.select("default"));
      } else if (gesture === "Revert") {
        await review(page).getByRole("button", { name: "Revert" }).click();
      } else if (gesture === "tab") {
        const peer = await context.newPage();
        await open(peer);
        await expect(peer.getByText("Default restored after an unfinished theme review.")).toBeVisible();
      } else {
        await page.keyboard.press(gesture);
      }
      await active(page, "default");
      await page.evaluate(() => {
        window.__themeFixtureRelease?.();
        return window.__themeFixtureConfirmation;
      });
      await expect(review(page)).toHaveCount(0);
      await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ confirmed: true, inst: Number(prior?.split(".").at(-1)) })]);
      expect(await state(page, keys.cache)).toBeNull();
      await page.reload();
      await expect.poll(() => token(page, "radius-md")).toBe("6px");
    });
  }
}

test("E9 G2 G3 reset preserves a revision whose Confirm persisted but whose mark has not run", async ({ page }) => {
  await open(page);
  await install(page, expressive);
  await page.evaluate(() => {
    const storage = window.__themeFixtureStorage;
    const mark = storage.mark;
    storage.mark = async function (...args) {
      await new Promise<void>((resolve) => { window.__themeFixtureRelease = resolve; });
      return mark.apply(this, args);
    };
  });
  await confirm(page);
  await active(page, expressive.id);
  await expect.poll(() => page.evaluate(() => typeof window.__themeFixtureRelease)).toBe("function");
  await page.keyboard.press("Control+Alt+Shift+Digit0");
  await active(page, "default");
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: expressive.id, confirmed: true })]);
  await page.evaluate(() => window.__themeFixtureRelease?.());
  await install(page, { ...expressive, name: "Rejected next revision" }, true);
  await review(page).getByRole("button", { name: "Revert" }).click();
  await install(page, { ...expressive, name: "Rejected third revision" }, true);
  await review(page).getByRole("button", { name: "Revert" }).click();
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: expressive.id, confirmed: true, inst: 1 })]);
});

test("E9 tabs follow Confirm, and safe mode keeps Default across scheme changes until an explicit selection", async ({ page, context }) => {
  await open(page);
  const peer = await context.newPage();
  await open(peer);
  await install(page, expressive);
  await expect.poll(() => token(peer, "radius-md")).toBe("6px");
  await confirm(page);
  await expect.poll(() => token(peer, "radius-md")).toBe("12px");
  const confirmed = await state(page, keys.id);
  const safe = await context.newPage();
  const sent = frames(safe);
  await open(safe, `${service.url}/?theme=default`);
  await startSessionFromForm(safe, { cwd: join(service.root, "project"), name: "safe-mode" });
  await expect.poll(() => sent.counts()).toEqual([1, 1, 1]);
  await safe.emulateMedia({ colorScheme: "light" });
  await expect.poll(() => token(safe, "ink")).toBe("#eef1f5");
  await expect.poll(() => token(safe, "radius-md")).toBe("6px");
  expect(await state(safe, keys.id)).toBe(confirmed);
  expect(await safe.evaluate((key) => window.__themeFixture.select(key!), confirmed)).toBe(true);
  await confirm(safe);
  await safe.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const beforeScheme = sent.counts();
  await safe.emulateMedia({ colorScheme: "dark" });
  await expect.poll(() => token(safe, "ink")).toBe("#161b22");
  await expect.poll(() => token(safe, "radius-md")).toBe("12px");
  await expect.poll(() => safe.evaluate(() => window.__themeFixtureTerminal?.[0]?.options.theme.background)).toBe("#12161c");
  expect(sent.counts()).toEqual(beforeScheme);
});

test("E9 recovery dialog is readable and above Settings with a touch-sized Revert", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  const settings = page.locator("dialog.dialog");
  await expect(settings).toBeVisible();
  await install(page, {
    ...expressive,
    shared: { ...expressive.shared, "font-size-base": "15px", "shadow-dialog": "0px 0px 48px #000000ff",
      backdrop: "#000000ff", hooks: { ...expressive.shared.hooks, "heading-case": "uppercase" } },
  });
  const revert = review(page).getByRole("button", { name: "Revert" });
  await expect(revert).toBeFocused();
  expect((await revert.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await expect(review(page)).toHaveCSS("font-family", "system-ui, sans-serif");
  await expect(review(page)).toHaveCSS("color", "rgb(220, 227, 234)");
  await revert.click();
  await expect(settings).toBeVisible();
  await active(page, "default");
});

test("E9 Confirm write failures restore Default and keep installed confirmed bytes", async ({ page }) => {
  await open(page);
  await install(page, outlined);
  await confirm(page);
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, confirmed: true })]);
  for (const step of ["promote", keys.cache, keys.id, keys.pending]) {
    await install(page, { ...outlined, name: `Fail ${step}` }, true);
    await page.evaluate((failedStep) => {
      const storage = window.__themeFixtureStorage;
      if (failedStep === "promote") {
        const promote = storage.promote;
        storage.promote = async function () {
          storage.promote = promote;
          throw new DOMException("Test promotion failure", "QuotaExceededError");
        };
      } else if (failedStep === "agentop.themePending") {
        const remove = Storage.prototype.removeItem;
        Storage.prototype.removeItem = function (key) {
          if (key === failedStep) {
            Storage.prototype.removeItem = remove;
            throw new DOMException("Test remove failure", "SecurityError");
          }
          remove.call(this, key);
        };
      } else {
        const set = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
          if (key === failedStep) {
            Storage.prototype.setItem = set;
            throw new DOMException("Test write failure", "QuotaExceededError");
          }
          set.call(this, key, value);
        };
      }
    }, step);
    await confirm(page);
    await active(page, "default");
    expect(await state(page, keys.cache)).toBeNull();
    expect(await state(page, keys.pending)).toBeNull();
    await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 1, confirmed: true })]);
  }
  await page.evaluate(() => {
    const set = Storage.prototype.setItem;
    Storage.prototype.setItem = function (key, value) {
      if (key === "agentop.themePending") throw new DOMException("Test pending write failure", "QuotaExceededError");
      set.call(this, key, value);
    };
  });
  expect(await page.evaluate(async (fixture) => {
    try {
      await window.__themeFixture.install(new TextEncoder().encode(JSON.stringify(fixture)));
      return false;
    } catch {
      return true;
    }
  }, palette)).toBe(true);
  await expect(review(page)).toHaveCount(0);
  expect(await token(page, "radius-md")).toBe("6px");
});

for (const step of ["preview", "promotion", "cache", "identity", "pending-removed"] as const) {
  test(`E9 G2 crash after ${step} leaves only revisions proven by Confirm`, async ({ page }) => {
    await open(page);
    await install(page, outlined);
    await confirm(page);
    await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, confirmed: true })]);
    const replacement = { ...outlined, name: `Crash ${step}`, shared: { ...outlined.shared, "radius-md": "8px" } };
    await install(page, replacement, true);
    const pending: PendingTheme = JSON.parse((await state(page, keys.pending))!);
    const raw = {
      v: 1, ...pending, base: themeCacheBase(), contract: contractVersion, shared: { "radius-md": "8px" },
      light: {}, dark: {}, fonts: [], hooks: {},
    };
    const { deadline: _deadline, ...cache } = raw;
    await page.evaluate(async ([crash, cache, pending]) => {
      if (crash === "preview") return;
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        const open = indexedDB.open("agentop-themes", 1);
        open.onsuccess = () => resolve(open.result);
        open.onerror = () => reject(open.error);
      });
      try {
        await new Promise<void>((resolve, reject) => {
          const tx = db.transaction(["packages", "candidates"], "readwrite");
          const read = tx.objectStore("candidates").get(pending.id);
          read.onsuccess = () => tx.objectStore("packages").put(read.result);
          tx.oncomplete = () => resolve();
          tx.onabort = () => reject(tx.error);
        });
      } finally {
        db.close();
      }
      if (crash === "promotion") return;
      localStorage.setItem("agentop.themeCache", JSON.stringify(cache));
      if (crash === "cache") return;
      localStorage.setItem("agentop.themeId", `${pending.id}@${pending.rev}.${pending.inst}`);
      if (crash === "pending-removed") localStorage.removeItem("agentop.themePending");
    }, [step, cache, pending] as const);
    await page.reload();
    if (step === "pending-removed") {
      await expect.poll(() => token(page, "radius-md")).toBe("8px");
      await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 2, confirmed: true })]);
    } else {
      await active(page, "default");
      await expect.poll(() => token(page, "radius-md")).toBe("6px");
      await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 1, confirmed: true })]);
      await page.reload();
      await expect.poll(() => token(page, "radius-md")).toBe("6px");
    }
  });
}

test("G2 mark of a missing identity keeps the confirmed record; promoting and marking each use one transaction", async ({ page }) => {
  await open(page);
  await install(page, outlined);
  await confirm(page);
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, confirmed: true })]);
  const transactionModes = await page.evaluate(async () => {
    const modes: string[] = [];
    const transaction = IDBDatabase.prototype.transaction;
    IDBDatabase.prototype.transaction = function (names, mode, options) {
      modes.push(mode ?? "readonly");
      return transaction.call(this, names, mode, options);
    };
    try {
      const database = window.__themeFixtureDatabase;
      const [record] = await database.list();
      if (await database.mark({ ...record, inst: record.inst + 200 })) throw new Error("Missing mark succeeded");
      const [preserved] = await database.list();
      if (preserved?.inst !== record.inst || !preserved.confirmed) throw new Error("Mark removed the confirmed revision.");
      const location = await database.install({ ...record, bytes: new TextEncoder().encode("other revision") }, true, () => true);
      await database.promote(location!, () => true);
      await database.mark(location!.record);
      await database.cleanup(() => ({ active: null, pending: false }));
      return modes;
    } finally {
      IDBDatabase.prototype.transaction = transaction;
    }
  });
  expect(transactionModes).toEqual(["readonly", "readwrite", "readonly", "readwrite", "readwrite", "readwrite", "readwrite"]);
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 2, confirmed: true })]);
});

test("E10 before the module, the classic script paints cached tokens under CSP and follows explicit and system scheme", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.addInitScript(() => {
    window.__themeFixtureSent = 0;
    document.addEventListener("securitypolicyviolation", () => window.__themeFixtureSent!++);
  });
  await open(page);
  await install(page, {
    ...palette, dark: { ...palette.dark, "radius-md": "4px" }, light: { ...palette.light, "radius-md": "12px" },
  });
  await confirm(page);
  let release!: () => void;
  const hold = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/assets/index-*.js", async (route) => {
    await hold;
    await route.continue();
  });
  await page.reload({ waitUntil: "commit" });
  try {
    await expect.poll(() => token(page, "radius-md")).toBe("4px");
    await expect(page.locator('meta[name="agentop-theme-base"]')).toHaveAttribute("content", themeCacheBase());
    expect(await page.evaluate(() => !!window.__themeFixture)).toBe(false);
    await page.emulateMedia({ colorScheme: "light" });
    await expect.poll(() => token(page, "radius-md")).toBe("12px");
    await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#eef1f5");
    await expect(page.locator('meta[http-equiv="Content-Security-Policy"]')).toHaveAttribute("content", /script-src 'self';/);
    expect(await page.evaluate(() => window.__themeFixtureSent)).toBe(0);
  } finally {
    release();
  }
  await expect(page.locator(".link-connected").first()).toBeVisible();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await pick(page.getByLabel("Appearance"), "dark");
  await expect.poll(() => token(page, "radius-md")).toBe("4px");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect.poll(() => token(page, "radius-md")).toBe("4px");
});

test("E10 evicted, corrupt and stale caches revalidate the exact package; invalid or missing packages stay Default", async ({ page }) => {
  await open(page);
  await install(page, expressive);
  await confirm(page);
  await active(page, expressive.id);
  for (const damage of ["evicted", "corrupt", "stale"]) {
    await page.evaluate((damage) => {
      const key = "agentop.themeCache";
      if (damage === "evicted") localStorage.removeItem(key);
      else if (damage === "corrupt") localStorage.setItem(key, '{"shared":{"ink":"url(evil)"}}');
      else localStorage.setItem(key, JSON.stringify({ ...JSON.parse(localStorage.getItem(key)!), base: "1111111111111111" }));
    }, damage);
    await page.reload();
    await expect.poll(() => token(page, "radius-md")).toBe("12px");
    await expect.poll(async () => JSON.parse((await state(page, keys.cache)) ?? "{}").base).toBe(themeCacheBase());
  }
  const invalid = JSON.stringify({ ...palette, schema: 42 });
  await page.evaluate(async ([data, rev]) => {
    const bytes = new TextEncoder().encode(data);
    const fixture = JSON.parse(data);
    const entry = await window.__themeFixtureDatabase.install({ ...fixture, bytes, rev }, true, () => true);
    const { id, inst } = entry!.record;
    localStorage.setItem("agentop.themeId", `${id}@${rev}.${inst}`);
    localStorage.setItem("agentop.themeCache", JSON.stringify({ base: "1111111111111111" }));
  }, [invalid, fnv1a64(new TextEncoder().encode(invalid))] as const);
  await page.reload();
  await expect(page.getByText(/newer agentop/)).toBeVisible();
  await active(page, "default");
  await page.evaluate(() => localStorage.setItem("agentop.themeId", "evicted@0123456789abcdef.120"));
  await page.reload();
  await expect(page.getByText(/selected theme is missing/)).toBeVisible();
  await active(page, "default");
  await expect.poll(() => token(page, "radius-md")).toBe("6px");
});

test("E10 unreadable theme persistence falls back with a dismissible notice", async ({ page }) => {
  await page.addInitScript(() => {
    const get = Storage.prototype.getItem;
    Storage.prototype.getItem = function (key) {
      if (key === "agentop.themePending") throw new DOMException("Theme settings unavailable", "SecurityError");
      return get.call(this, key);
    };
  });
  await open(page);
  await expect(page.getByText(/Theme settings (could not be reset|unavailable)/)).toBeVisible();
  await expect.poll(() => token(page, "radius-md")).toBe("6px");
  await page.getByRole("button", { name: "Dismiss" }).click();
  await expect(page.getByText(/Theme settings (could not be reset|unavailable)/)).toHaveCount(0);
});

test("reset during a delayed schema 2 restore cannot bring any effects back", async ({ page }) => {
  await open(page);
  await install(page, { ...effectTheme, fonts: fontTheme().fonts });
  await confirm(page);
  await expect.poll(() => state(page, keys.pending)).toBeNull();
  await page.addInitScript(() => {
    const load = FontFace.prototype.load;
    const barrier = new Promise<void>((resolve) => { window.__themeFixtureRelease = resolve; });
    FontFace.prototype.load = async function () {
      if (this.family.startsWith("agentop-theme-")) {
        window.__themeFixtureSent = 1;
        await barrier;
      }
      return load.call(this);
    };
  });
  await page.reload();
  await expect.poll(() => page.evaluate(() => window.__themeFixtureSent)).toBe(1);
  await expect(page.locator("html[data-theme-effects]")).toHaveCount(0);
  await page.keyboard.press("Control+Alt+Shift+0");
  await active(page, "default");
  await page.evaluate(async () => {
    window.__themeFixtureRelease!();
    await window.__themeFixture.fontsReady();
  });
  await expect(page.locator("html[data-theme-effects], html[data-theme-busy-pulse], #agentop-theme")).toHaveCount(0);
  expect(await state(page, keys.cache)).toBeNull();
  expect(await installed(page)).toEqual([expect.objectContaining({ id: effectTheme.id, confirmed: true })]);
});

for (const delay of ["ready", "timeout"] as const) {
  test(`E8 reload attaches once with the ${delay === "ready" ? "settled package" : "Default fallback"} font and no late resize`, async ({ page }) => {
    const sent = frames(page);
    await open(page);
    await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "reload-font" });
    await install(page, fontTheme());
    await confirm(page);
    await expect.poll(() => state(page, keys.pending)).toBeNull();
    const before = sent.counts();
    await page.addInitScript((mode) => {
      const load = FontFace.prototype.load;
      let resolveFont: () => void;
      const barrier = new Promise<void>((resolve) => { resolveFont = resolve; });
      FontFace.prototype.load = async function () {
        if (this.family.startsWith("agentop-theme-")) {
          window.__themeFixtureRelease = resolveFont;
          await barrier;
        }
        return load.call(this);
      };
      if (mode === "ready") setTimeout(() => resolveFont(), 900);
    }, delay);
    await page.reload();
    await expect.poll(() => page.evaluate(() => typeof window.__themeFixtureRelease)).toBe("function");
    expect(sent.sockets.length).toBe(before[0]);
    await expect.poll(() => sent.sockets.length).toBe(before[0] + 1);
    await expect.poll(() => sent.resizes.length).toBe(before[2] + 1);
    await expect(page.locator(".xterm-rows").first()).toContainText("fake agent ready");
    const font = () => page.evaluate(() => window.__themeFixtureTerminal?.[0]?.options.fontFamily);
    if (delay === "timeout") {
      await expect(page.getByText(/Default fonts are in use/)).toBeVisible();
      expect(await font()).toMatch(/^"JetBrains Mono"/);
      await page.evaluate(() => window.__themeFixtureRelease?.());
    } else {
      expect(await font()).toMatch(/^"agentop-theme-e2e-package-fonts-/);
    }
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    expect(sent.counts()).toEqual(before.map((count) => count + 1));
    expect(await page.evaluate(() => window.__themeFixtureTerminal?.[0]?.options.fontSize)).toBe(17);
  });
}

test("E7 failed commit rolls back before releasing terminal sends and leaves typing live", async ({ page }) => {
  const sent = frames(page);
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "rollback-font" });
  await expect.poll(() => sent.resizes.length).toBe(1);
  await page.getByRole("button", { name: "Type in the terminal" }).click();
  await editor(page).focus();
  await expect.poll(() => sent.resizes.length).toBe(2);
  const before = sent.counts();
  const size = () => page.evaluate(() => {
    const { cols, rows } = window.__themeFixtureTerminal![0];
    return { cols, rows };
  });
  const previousSize = await size();
  await page.evaluate(() => {
    const terminal = window.__themeFixtureTerminal![0];
    const resize = terminal.resize;
    terminal.resize = function (cols, rows) {
      this.resize = resize;
      resize.call(this, cols, rows);
      throw new Error("Injected failure after the staged terminal resize");
    };
  });
  expect(await page.evaluate((fixture) => window.__themeFixture.install(
    new TextEncoder().encode(JSON.stringify(fixture)),
  ), fontTheme())).toBe("busy");
  await expect(page.getByText(/Injected failure after the staged terminal resize/)).toBeVisible();
  await expect(editor(page)).toBeFocused();
  await active(page, "default");
  expect(await size()).toEqual(previousSize);
  expect(sent.counts()).toEqual(before);
  const count = sent.inputs.length;
  await page.keyboard.type("z");
  await expect.poll(() => sent.inputs.length).toBe(count + 1);
  expect(sent.counts()).toEqual(before);
  expect(await page.evaluate(() => window.__themeFixtureTerminal?.[0]?.options.fontFamily)).toMatch(/^"JetBrains Mono"/);
});

test("E7 failed recolor of a packaged font refits Default once", async ({ page }) => {
  const sent = frames(page);
  await page.emulateMedia({ colorScheme: "dark" });
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "rollback-color" });
  await install(page, fontTheme());
  await confirm(page);
  const before = sent.counts();
  const prior = sent.resizes.at(-1);
  const restored = await page.evaluate(() => {
    const terminal = window.__themeFixtureTerminal![0];
    const clear = terminal.clearTextureAtlas;
    terminal.clearTextureAtlas = function () {
      this.clearTextureAtlas = clear;
      throw new Error("Injected recolor failure");
    };
    window.__themeFixture.changeAppearance("light");
    const { cols, rows, options } = terminal;
    return { cols, rows, family: options.fontFamily };
  });
  expect(restored.family).toMatch(/^"JetBrains Mono"/);
  expect(restored.cols).toBeGreaterThan(prior!.cols);
  await expect(page.getByText(/Injected recolor failure/)).toBeVisible();
  await active(page, "default");
  await expect.poll(() => sent.counts()).toEqual([before[0], before[1], before[2] + 1]);
  expect(sent.resizes.at(-1)).toMatchObject({ cols: restored.cols, rows: restored.rows });
});

test("E7 E8 two read-only dialogue terminals follow fonts without resizing tmux, including the display-none area", async ({ page }) => {
  test.setTimeout(100_000);
  const sent = frames(page);
  await open(page);
  await page.getByRole("navigation", { name: "Features" }).getByRole("button", { name: "Dialogues" }).click();
  await page.locator(".sidebar").getByRole("button", { name: "New dialogue", exact: true }).click();
  const wizard = page.getByRole("region", { name: "New dialogue", exact: true });
  await pick(wizard.getByLabel("Scenario"), "shelf/pm-sde");
  await wizard.getByLabel("Title").fill("Check terminal metrics");
  await wizard.getByLabel("Brief text").fill("Compare both read-only terminal panes.");
  await wizard.getByRole("button", { name: "Start dialogue" }).click();
  await expect(wizard).toHaveCount(0, { timeout: 45_000 });
  const terminal = page.locator(".terminal[data-readonly]");
  await expect(terminal).toHaveCount(2);
  for (const host of await terminal.all()) await expect(host).toContainText("fake agent ready");
  await expect.poll(() => sent.sockets.length).toBe(2);
  expect(sent.leases.length).toBe(2);
  expect(sent.resizes).toEqual([]);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(terminal.filter({ visible: true })).toHaveCount(1);
  await install(page, fontTheme());
  await confirm(page);
  expect(await page.evaluate(() => window.__themeFixtureTerminal?.filter((term) => term.element?.isConnected).map((term) => term.options.fontFamily)))
    .toEqual([expect.stringMatching(/agentop-theme-e2e-package-fonts/), expect.stringMatching(/agentop-theme-e2e-package-fonts/)]);
  await page.setViewportSize({ width: 1360, height: 820 });
  await expect(terminal.filter({ visible: true })).toHaveCount(2);
  expect(await page.evaluate(() => window.__themeFixtureTerminal?.filter((term) => term.element?.isConnected).map((term) => term.options.fontSize)))
    .toEqual([expect.any(Number), expect.any(Number)]);
  expect(sent.counts()).toEqual([2, 2, 0]);
});

test("E7 both interactive areas and a retained hidden pane settle at most one frame per lease", async ({ page }) => {
  const sent = frames(page);
  await open(page);
  const project = join(service.root, "project");
  await startSessionFromForm(page, { cwd: project, name: "theme-left" });
  await startSessionFromForm(page, { cwd: project, name: "theme-right" });
  await page.getByRole("tab", { name: /theme-right/ }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the right area" }).click();
  await expect(page.locator(".workbench[data-areas='2']")).toBeVisible();
  await startSessionFromForm(page, { cwd: project, name: "theme-visible" });
  await expect.poll(() => page.locator(".tab-pane[hidden] .terminal").count()).toBeGreaterThan(0);
  // Every live xterm, the hidden pane's too, which is kept off the page.
  const frameSnapshot = () => page.evaluate(() => window.__themeFixtureTerminal?.map(
    ({ cols, rows, options }) => ({ cols, rows, family: options.fontFamily }),
  ));
  await expect(page.getByRole("tab", { name: "theme-visible", selected: true })).toBeVisible();
  await expect.poll(frameSnapshot).toHaveLength(3);
  await expect.poll(() => page.evaluate(() => window.__themeFixtureTerminal?.filter((term) => term.element?.isConnected).length)).toBe(2);
  await expect.poll(() => sent.sockets.length).toBeGreaterThanOrEqual(3);
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const before = sent.counts();
  for (const fixture of [fontTheme(), outlined]) {
    const index = sent.resizes.length;
    await install(page, fixture);
    await confirm(page);
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    const changes = sent.resizes.slice(index);
    expect(new Set(changes.map(({ socket }) => socket)).size).toBe(changes.length);
    expect(changes.filter(({ socket }) => socket === sent.sockets[0])).toEqual([]);
    expect(sent.counts().slice(0, 2)).toEqual(before.slice(0, 2));
    expect(await frameSnapshot()).toHaveLength(3);
  }
});

test("E8 another service attaches with the retained package font and viewer font size", async ({ page }) => {
  const sent = frames(page);
  const other = new Service("theme peer");
  try {
    await other.start();
    await open(page);
    await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "first-service" });
    await install(page, fontTheme());
    await confirm(page);
    await expect.poll(() => sent.sockets.length).toBe(1);
    await page.locator(".switcher-current").click();
    await page.getByRole("menuitem", { name: "Connect to a service" }).click();
    const connection = page.getByRole("dialog");
    await connection.getByLabel("Address").fill(other.connectInfo);
    await connection.getByRole("button", { name: "Test connection" }).click();
    await expect(connection.getByText("Found an agentop service")).toBeVisible();
    await connection.getByRole("button", { name: "Add and connect" }).click();
    await expect(page.locator(".switcher-current")).toContainText("theme peer");
    await startSessionFromForm(page, { cwd: join(other.root, "project"), name: "second-service" });
    await expect.poll(() => sent.sockets.length).toBe(2);
    expect(sent.leases.length).toBe(2);
    expect(sent.resizes.filter(({ socket }) => socket === sent.sockets[1])).toHaveLength(1);
    expect(await page.evaluate(() => window.__themeFixtureTerminal?.filter((terminal) => terminal.element?.isConnected).at(-1)?.options))
      .toMatchObject({ fontFamily: expect.stringMatching(/agentop-theme-e2e-package-fonts/), fontSize: 17 });
  } finally {
    await other.dispose();
  }
});

test("E9 expiry timer clears the staged preview and its cache across another reload", async ({ page }) => {
  await page.clock.install();
  await open(page);
  await install(page, expressive);
  await expect.poll(() => token(page, "radius-md")).toBe("12px");
  await page.clock.fastForward(16_000);
  await expect(review(page)).toHaveCount(0);
  await active(page, "default");
  await page.reload();
  await expect.poll(() => token(page, "radius-md")).toBe("6px");
  expect(await state(page, keys.cache)).toBeNull();
  expect(await state(page, keys.pending)).toBeNull();
});

test("E10 static Default paints when the classic boot script is blocked", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light" });
  await open(page);
  await install(page, expressive);
  await confirm(page);
  await page.route(/\/theme-boot\.js\?v=\d+$/, (route) => route.abort());
  let release!: () => void;
  const hold = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/assets/index-*.js", async (route) => {
    await hold;
    await route.continue();
  });
  await page.reload({ waitUntil: "commit" });
  try {
    await expect.poll(() => token(page, "radius-md")).toBe("6px");
    await expect.poll(() => token(page, "ink")).toBe("#eef1f5");
    expect(await page.evaluate(() => !!window.__themeBoot)).toBe(false);
  } finally {
    release();
  }
  await expect.poll(() => token(page, "radius-md")).toBe("12px");
  await page.keyboard.press("Control+Alt+Shift+Digit0");
  await active(page, "default");
});

test("E9 a failed post-activation mark is repaired using the confirmed identity", async ({ page }) => {
  await open(page);
  await install(page, outlined);
  await confirm(page);
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 1, confirmed: true })]);
  await install(page, { ...outlined, name: "Marked by recovery" }, true);
  await page.evaluate(() => {
    const storage = window.__themeFixtureStorage;
    const mark = storage.mark;
    storage.mark = async function () {
      storage.mark = mark;
      throw new DOMException("Test mark failure", "QuotaExceededError");
    };
  });
  await confirm(page);
  await expect(page.getByText(/confirmation could not be finalized/)).toBeVisible();
  await expect.poll(() => installed(page)).toEqual([expect.objectContaining({ id: outlined.id, inst: 2, confirmed: true })]);
  await page.reload();
  await expect.poll(() => token(page, "radius-md")).toBe("0px");
  await expect(review(page)).toHaveCount(0);
});

for (const [theme, suffix] of [[palette, ""], [effectTheme, " with effects"]] as const) {
test(`E7 app theme commit retains the current tmux scrollback position and history${suffix}`, async ({ page }) => {
  const sent = frames(page);
  await open(page);
  await startSessionFromForm(page, { cwd: join(service.root, "project"), name: "theme-history" });
  await page.getByRole("button", { name: "Type in the terminal" }).click();
  const session = service.tmux("list-sessions", "-F", "#{session_name}").split("\n").find((name) => name.startsWith("theme-history"))!;
  const target = `=${session}:`;
  const history = join(service.root, "theme-history.txt");
  writeFileSync(history, Array.from({ length: 90 }, (_, index) => `history-line-${String(index).padStart(2, "0")}\n`).join(""));
  service.tmux("load-buffer", history);
  service.tmux("paste-buffer", "-t", target);
  const terminal = page.getByTestId("terminal");
  await expect(terminal.locator(".xterm-rows")).toContainText("got: history-line-89");
  const capture = () => service.tmux("capture-pane", "-p", "-S", "-150", "-t", target);
  expect(capture()).toContain("got: history-line-00");

  await terminal.hover();
  await page.mouse.wheel(0, -700);
  const copyMode = () => service.tmux("display-message", "-p", "-t", target, "#{pane_in_mode}").trim();
  await expect.poll(copyMode).toBe("1");
  service.tmux("send-keys", "-t", target, "-X", "page-up");
  const copyPosition = () => Number(service.tmux("display-message", "-p", "-t", target, "#{scroll_position}").trim());
  await expect.poll(copyPosition).toBeGreaterThan(0);
  const displayedHistory = async () => (await terminal.locator(".xterm-rows").textContent())?.match(/history-line-\d\d/g);
  await expect.poll(displayedHistory).not.toContain("history-line-89");
  const beforeHistory = await displayedHistory();
  const beforePosition = copyPosition();
  expect(beforeHistory?.length).toBeGreaterThan(0);
  const before = sent.counts();

  await install(page, theme);
  await confirm(page);
  expect(await displayedHistory()).toEqual(beforeHistory);
  expect(copyMode()).toBe("1");
  expect(copyPosition()).toBe(beforePosition);
  expect(capture()).toContain("got: history-line-00");
  expect(sent.counts()).toEqual(before);
});
}

for (const [width, height, zoom, scheme] of [[1360, 820, "1", "dark"], [390, 844, "1.25", "light"]] as const) {
  test(`effect-only change preserves geometry, input and the live terminal at ${width}px`, async ({ page }, info) => {
    const sent = frames(page);
    const name = "effects-descenders-and-longs";
    await page.emulateMedia({ colorScheme: scheme });
    await open(page);
    await install(page, effectBase);
    await confirm(page);
    await startSessionFromForm(page, { cwd: join(service.root, "project"), name });
    await expect.poll(() => sent.sockets.length).toBe(1);
    await page.setViewportSize({ width, height });
    await page.evaluate((value) => {
      document.documentElement.style.zoom = value;
      document.documentElement.style.setProperty("--font-size-base", value === "1" ? "13px" : "15px");
    }, zoom);
    if (width < 900) {
      for (const side of ["left", "right"]) {
        const toggle = page.getByRole("button", { name: `Toggle ${side} panel`, exact: true });
        if (await toggle.getAttribute("aria-pressed") === "true") await toggle.click();
      }
    }
    const terminal = page.getByTestId("terminal").first();
    const tab = page.locator(".workbench:not([hidden]) .tab[data-active]").first();
    const label = tab.getByRole("tab");
    const close = tab.locator(".tab-close");
    await expect.poll(() => tab.evaluate((node) => {
      const bounds = node.getBoundingClientRect();
      return node.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2));
    })).toBe(true);
    const prompt = page.getByLabel(`Prompt for ${name}`);
    await expect(prompt).toBeEnabled();
    await prompt.fill("unsent draft");
    await expect(tab).toHaveCSS("background-image", "none");
    const outline = (element: typeof label) => element.evaluate((node) => {
      const style = getComputedStyle(node);
      return [style.outlineWidth, style.outlineOffset, style.outlineStyle, style.outlineColor];
    });
    const strip = page.locator(".tab-bar").first();
    const focusShot = async (name: string) =>
      info.attach(name, { body: await strip.screenshot(), contentType: "image/png" });
    await label.press("Tab");
    await expect(close).toBeFocused();
    const beforeCloseFocus = await outline(close);
    await focusShot("close-focus-off");
    await page.keyboard.press("Shift+Tab");
    await expect(label).toBeFocused();
    const beforeTabFocus = await outline(label);
    await focusShot("tab-focus-off");
    await prompt.focus();

    const geometry = () => page.evaluate(() => {
      const box = (item: Element | Range) => {
        const { x, y, width, height } = item.getBoundingClientRect();
        return [x, y, width, height];
      };
      const visible = document.querySelector(".workbench:not([hidden])")!;
      const active = visible.querySelector(".tab[data-active]")!;
      const label = active.querySelector(".tab-label")!;
      const line = document.createRange();
      line.selectNodeContents(label);
      const xterm = window.__themeFixtureTerminal!.at(-1)!;
      return {
        strip: box(visible.querySelector(".tab-bar")!), tab: box(active), label: box(label), lineBox: box(line),
        close: box(active.querySelector(".tab-close")!), terminal: box(xterm.element!), cols: xterm.cols, rows: xterm.rows,
        font: getComputedStyle(label).font, background: getComputedStyle(active).backgroundColor,
      };
    });
    const accentOff = await tab.screenshot();
    await info.attach("accent-off", { body: accentOff, contentType: "image/png" });
    const before = await geometry();
    const counts = sent.counts();
    const terminalNode = await terminal.elementHandle();

    await install(page, effectTheme);
    await confirm(page);
    await expect(tab).toHaveCSS("background-image", /linear-gradient/);
    expect(await geometry()).toEqual(before);
    expect(sent.counts()).toEqual(counts);
    await expect(prompt).toHaveValue("unsent draft");
    expect(await terminal.evaluate((node, prior) => node === prior, terminalNode)).toBe(true);
    await expect(terminal.locator(".xterm-rows")).toContainText("fake agent ready");
    await expect(terminal).toHaveCSS("background-image", "none");
    const accentOn = await tab.screenshot();
    expect(accentOn.equals(accentOff)).toBe(false);
    await info.attach("accent-on", { body: accentOn, contentType: "image/png" });
    await info.attach("geometry", {
      body: JSON.stringify({ width, height, zoom, scheme, before, after: await geometry(), counts }, null, 2),
      contentType: "application/json",
    });

    await label.press("Tab");
    await expect(close).toBeFocused();
    await expect(close).toHaveCSS("outline-style", "solid");
    expect(await outline(close)).toEqual(beforeCloseFocus);
    await expect(tab).toHaveCSS("background-image", "none");
    await focusShot("close-focus-on");
    await page.keyboard.press("Shift+Tab");
    await expect(label).toBeFocused();
    await expect(label).toHaveCSS("outline-style", "solid");
    expect(await outline(label)).toEqual(beforeTabFocus);
    await expect(tab).toHaveCSS("background-image", /linear-gradient/);
    await focusShot("tab-focus-on");

    await page.keyboard.press("Control+Alt+Shift+0");
    await expect(page.locator("html[data-theme-effects]")).toHaveCount(0);
    await expect(tab).toHaveCSS("background-image", "none");
    await expect(prompt).toHaveValue("unsent draft");
    expect(sent.counts()).toEqual(counts);
    await prompt.press("Enter");
    await expect(terminal.locator(".xterm-rows")).toContainText("got: unsent draft");
    expect(sent.counts().slice(0, 2)).toEqual(counts.slice(0, 2));
  });
}

test("E9 touch-emulated Revert is usable while Settings is open", async ({ browser }) => {
  const context = await browser.newContext({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });
  try {
    const phone = await context.newPage();
    await open(phone);
    await phone.getByRole("button", { name: "Settings", exact: true }).tap();
    await install(phone, expressive);
    await review(phone).getByRole("button", { name: "Revert" }).tap();
    await active(phone, "default");
    await expect(phone.locator("dialog.dialog")).toBeVisible();
    await expect(review(phone)).toHaveCount(0);
  } finally {
    await context.close();
  }
});
