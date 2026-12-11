import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const services: Service[] = [];

async function service(name: string) {
  const created = await new Service(name).start();
  services.push(created);
  return created;
}

test.afterEach(async () => {
  await Promise.all(services.splice(0).map((s) => s.dispose()));
});

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("agentop.renderer", "dom");
    // These type in the terminal, as a device that chose it over the Input bar does.
    localStorage.setItem("agentop.input.mode", "terminal");
  });
});

async function startSession(page: Page, name: string, cwd: string) {
  await startSessionFromForm(page, { cwd: cwd, name: name, tool: "claude" });
  await expect(page.getByRole("tab", { name, selected: true })).toBeVisible();
  await expect(shownTerminals(page).first().locator(".xterm-rows")).toContainText("fake agent ready", { timeout: 15_000 });
}

/** The terminals on screen, not those kept out of sight for a quick return. */
const shownTerminals = (page: Page) => page.locator(".tab-pane:not([hidden])").getByTestId("terminal");

const row = (page: Page, name: string) => page.getByRole("navigation", { name: "Sessions" }).getByRole("button", { name });

test("New session opens nothing by default, opens from its button, and closes itself once a session starts", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  const main = page.locator(".main");
  const create = page.getByRole("region", { name: "Create new session", exact: true }).getByRole("button", { name: "New session", exact: true });
  // The pinned New buffer went in bc55477: no tab opens by default, and none comes back with a reload.
  await expect(page.getByRole("navigation", { name: "Sessions", exact: true })).toBeVisible();
  await expect(main.getByRole("tab")).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("navigation", { name: "Sessions", exact: true })).toBeVisible();
  await expect(main.getByRole("tab")).toHaveCount(0);
  // Its button opens it as a closable tab.
  await create.click();
  await expect(main.getByRole("tab", { name: "New session", exact: true })).toBeVisible();
  await main.getByRole("button", { name: "Close New session", exact: true }).click();
  await expect(main.getByRole("tab")).toHaveCount(0);
  await create.click();
  await startSession(page, "one", join(s.root, "project"));
  // Starting closes the New session tab, leaving only the session's.
  await expect(main.getByRole("tab")).toHaveText(["one"]);
  await expect(row(page, "one")).toBeVisible();
  await page.reload();
  await expect(main.getByRole("tab")).toHaveText(["one"]);
  await expect(shownTerminals(page).locator(".xterm-rows")).toContainText("fake agent ready");
  await create.click();
  await expect(main.getByRole("tab", { name: "New session", exact: true })).toBeVisible();
});

test("clicking a session switches the tab, and a new tab or the side keeps both", async ({ page }) => {
  const s = await service("alpha");
  const other = join(s.root, "other");
  mkdirSync(other);
  await page.goto(s.signedInUrl);
  await startSession(page, "one", join(s.root, "project"));
  await startSession(page, "two", other);

  const main = page.locator(".main");
  // Each start opens a tab after the active one (insertAfterActive), and the New session tab it started from closes: oldest first.
  await expect(main.getByRole("tab")).toHaveText(["one", "two"]);

  // Clicking a session already in a tab shows that tab.
  await row(page, "one").click();
  await expect(main.getByRole("tab")).toHaveText(["one", "two"]);
  await expect(main.getByRole("tab", { name: "one" })).toHaveAttribute("aria-selected", "true");
  // Ctrl+Shift+A to K pick the active area's tabs by position: S the second, then A the first.
  await page.keyboard.press("Control+Shift+KeyS");
  await expect(main.getByRole("tab", { name: "two" })).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Control+Shift+KeyA");
  await expect(main.getByRole("tab", { name: "one" })).toHaveAttribute("aria-selected", "true");

  await row(page, "two").click({ button: "right" });
  await page.getByRole("menuitem", { name: "Open in the right area" }).click();
  await expect(page.getByRole("region", { name: "Right area" }).getByRole("tab")).toHaveText(["two"]);
  await expect(shownTerminals(page)).toHaveCount(2);
  // Ctrl+Shift+W and E make the left and right area active.
  await page.keyboard.press("Control+Shift+KeyW");
  await expect(page.getByRole("region", { name: "Left area" })).toHaveAttribute("data-focused", "true");
  await page.keyboard.press("Control+Shift+KeyE");
  await expect(page.getByRole("region", { name: "Right area" })).toHaveAttribute("data-focused", "true");

  // The right panel follows the focused group.
  await page.getByRole("region", { name: "Left area" }).getByRole("tab", { name: "one" }).click();
  await expect(page.locator(".details").getByRole("button", { name: "one", exact: true })).toBeVisible();

  await page.getByRole("region", { name: "Right area" }).getByRole("button", { name: "Close two" }).click();
  await expect(page.getByRole("region", { name: "Right area" })).toHaveCount(0);
  await expect(main.getByRole("tab")).toHaveText(["one", "two"]);

  await page.reload();
  await expect(page.locator(".main").getByRole("tab")).toHaveText(["one", "two"]);
  // Ctrl+Shift+L closes the active tab; the session keeps running.
  await page.keyboard.press("Control+Shift+KeyL");
  await expect(page.locator(".main").getByRole("tab")).toHaveText(["two"]);
  // The pinned New tab, which Ctrl+Shift+L could not close, went in bc55477: the last tab closes like any other.
  await page.keyboard.press("Control+Shift+KeyA");
  await page.keyboard.press("Control+Shift+KeyL");
  await expect(page.locator(".main").getByRole("tab")).toHaveCount(0);
  await expect(row(page, "one")).toBeVisible();
  await expect(row(page, "two")).toBeVisible();
});

test("a session shown before keeps its terminal, and only the last few are kept", async ({ page }) => {
  const s = await service("alpha");
  await page.goto(s.signedInUrl);
  const names = ["one", "two", "three", "four"];
  for (const name of names) {
    const cwd = join(s.root, name);
    mkdirSync(cwd);
    await startSession(page, name, cwd);
  }
  // Each start opened a tab; the last few shown stay on the page out of sight.
  await expect(page.locator(".main").getByRole("tab")).toHaveText(["one", "two", "three", "four"]);
  await expect(page.getByTestId("terminal")).toHaveCount(3);
  await expect(shownTerminals(page)).toHaveCount(1);

  // Going back to a kept session shows the same terminal, with no new one built.
  await page.evaluate(() => {
    const kept = [...document.querySelectorAll(".tab-pane[hidden] [data-testid=terminal]")];
    kept.forEach((terminal) => terminal.setAttribute("data-mark", "kept"));
  });
  await row(page, "three").click();
  await expect(page.getByRole("tab", { name: "three", selected: true })).toBeVisible();
  await expect(shownTerminals(page)).toHaveAttribute("data-mark", "kept");
  await expect(shownTerminals(page).locator(".xterm-rows")).toContainText("fake agent ready");
  // It takes the keyboard back, with no click.
  await page.keyboard.type("back again\n");
  await expect(shownTerminals(page).locator(".xterm-rows")).toContainText("got: back again");

  // "one" was the fourth, so it was dropped, and comes back as a new terminal.
  await row(page, "one").click();
  await expect(page.getByRole("tab", { name: "one", selected: true })).toBeVisible();
  await expect(shownTerminals(page)).not.toHaveAttribute("data-mark", "kept");
  await expect(shownTerminals(page).locator(".xterm-rows")).toContainText("fake agent ready", { timeout: 15_000 });
  await expect(page.getByTestId("terminal")).toHaveCount(3);

  // Closing a kept session's tab lets it go.
  await page.getByRole("button", { name: "Close one" }).click();
  await expect(page.getByTestId("terminal")).toHaveCount(2);
});

test("a file from the right panel opens in the right group, beside the terminal", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  mkdirSync(join(project, "src"), { recursive: true });
  writeFileSync(join(project, "src", "hello.py"), "print('hello')\nprint('again')\n");
  writeFileSync(join(project, "notes.txt"), "notes\n");
  await page.goto(s.signedInUrl);
  await startSession(page, "demo", project);

  const details = page.locator(".details");
  await details.getByRole("button", { name: "src" }).click();
  await details.getByRole("button", { name: "hello.py" }).click();

  const left = page.getByRole("region", { name: "Left area" });
  const right = page.getByRole("region", { name: "Right area" });
  await expect(left.getByRole("tab")).toHaveText(["demo"]);
  await expect(right.getByRole("tab")).toHaveText(["hello.py"]);
  await expect(right).toHaveAttribute("data-focused", "true");
  await expect(right.getByLabel("Contents of src/hello.py")).toHaveText("print('hello')\nprint('again')\n");
  await expect(right.getByText("2 lines")).toBeVisible();
  // Coloured as Python, with the text unchanged.
  await expect(right.getByLabel("Contents of src/hello.py").locator(".hljs-string").first()).toHaveText("'hello'");
  await expect(page.getByTestId("terminal")).toBeVisible();

  // Clicking the session goes back to the left; another file still opens on the right.
  await row(page, "demo").click();
  await expect(left).toHaveAttribute("data-focused", "true");
  await details.getByRole("button", { name: "notes.txt" }).click();
  await expect(right.getByRole("tab")).toHaveText(["hello.py", "notes.txt"]);
  await expect(right).toHaveAttribute("data-focused", "true");

  // A file can still be moved to the left.
  await right.getByRole("tab", { name: "hello.py" }).click({ button: "right" });
  await page.getByRole("menuitem", { name: "Move to the left area" }).click();
  await expect(left.getByRole("tab")).toHaveText(["demo", "hello.py"]);
  await expect(right.getByRole("tab")).toHaveText(["notes.txt"]);
});

test("file buffers keep their scroll and mode, retain ten recent files, and release closed tabs", async ({ page }) => {
  const s = await service("file-buffers");
  const project = join(s.root, "project");
  const names = Array.from({ length: 12 }, (_, i) => `reading-${String(i).padStart(2, "0")}.md`);
  for (const name of names) writeFileSync(join(project, name), Array.from({ length: 200 }, (_, i) => `Paragraph ${i}: ${name}\n`).join("\n"));
  let reads = 0;
  page.on("request", (request) => {
    if (request.url().includes("/plugin/viewer/file?") && new URL(request.url()).searchParams.get("path") === names[0]) reads++;
  });
  await page.goto(s.signedInUrl);
  await startSession(page, "reader", project);
  const files = page.getByRole("region", { name: "Files", exact: true });
  const right = page.getByRole("region", { name: "Right area", exact: true });
  await files.getByRole("button", { name: names[0], exact: true }).click();
  await right.getByRole("button", { name: "Raw", exact: true }).click();
  await right.getByRole("button", { name: "Wrap", exact: true }).click();
  const text = right.getByLabel(`Contents of ${names[0]}`, { exact: true });
  const scroller = text.locator("..");
  await expect(text).toContainText("Paragraph 199");
  await text.evaluate((element) => { element.dataset.retained = "yes"; });
  await scroller.evaluate((element) => { element.scrollTop = 650; });
  const scroll = await scroller.evaluate((element) => element.scrollTop);
  expect(scroll).toBeGreaterThan(0);
  await files.getByRole("button", { name: names[1], exact: true }).click();
  await expect(right.getByRole("button", { name: "Preview", exact: true })).toHaveAttribute("aria-pressed", "true");
  await files.getByRole("button", { name: names[0], exact: true }).click();
  await expect(text).toHaveAttribute("data-retained", "yes");
  await expect.poll(() => scroller.evaluate((element) => element.scrollTop)).toBe(scroll);
  await expect(right.getByRole("button", { name: "Raw", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(right.getByRole("button", { name: "Wrap", exact: true })).toHaveAttribute("aria-pressed", "true");
  expect(reads).toBe(1);

  for (const name of names.slice(2, 11)) {
    await files.getByRole("button", { name, exact: true }).click();
    await expect(right.getByLabel(`Preview of ${name}`, { exact: true })).toContainText("Paragraph 199");
  }
  await expect(right.locator("[data-file-buffer]")).toHaveCount(10);
  await expect(right.getByLabel(`Preview of ${names[1]}`, { exact: true })).toHaveCount(0);
  await files.getByRole("button", { name: names[0], exact: true }).click();
  await expect.poll(() => scroller.evaluate((element) => element.scrollTop)).toBe(scroll);
  await page.keyboard.press("Control+Shift+Slash");
  await expect(right.getByRole("search")).toBeVisible();
  await expect(right.locator('[data-file-buffer]:not([hidden])').getByRole("search")).toBeVisible();
  await right.getByRole("button", { name: "Close search", exact: true }).click();
  await files.getByRole("button", { name: names[11], exact: true }).click();
  await expect(right.locator("[data-file-buffer]")).toHaveCount(10);
  // An inactive tab's × takes a press only while the tab is hovered (it is hidden otherwise).
  await right.getByRole("tab", { name: names[0], exact: true }).hover();
  await right.getByRole("button", { name: `Close ${names[0]}`, exact: true }).click();
  await expect(right.locator("[data-file-buffer]")).toHaveCount(9);
  await expect(text).toHaveCount(0);
});

test("both tab bars reveal the displayed buffer after selection and resizing", async ({ page }) => {
  const s = await service("tab-overflow");
  const project = join(s.root, "project");
  const names = Array.from({ length: 8 }, (_, i) => `wide-file-${i}-with-a-long-title.txt`);
  for (const name of names) writeFileSync(join(project, name), "read me\n");
  await page.goto(s.signedInUrl);
  await startSession(page, "reader", project);
  const files = page.getByRole("region", { name: "Files", exact: true });
  const right = page.getByRole("region", { name: "Right area", exact: true });
  const left = page.getByRole("region", { name: "Left area", exact: true });
  const revealed = async (area: typeof right) => {
    await expect.poll(() => area.locator(".tab-list").evaluate((list) => {
      const tab = list.querySelector(".tab[data-active]")!;
      const bounds = list.getBoundingClientRect(), active = tab.getBoundingClientRect();
      return active.left >= bounds.left - 1 && active.right <= bounds.right + 1;
    })).toBe(true);
  };
  for (const name of names) {
    await files.getByRole("button", { name, exact: true }).click();
    await revealed(right);
  }
  await files.getByRole("button", { name: names[0], exact: true }).click();
  await revealed(right);
  await expect.poll(() => right.locator(".tab-list").evaluate((list) => list.scrollLeft)).toBe(0);
  for (const name of names.slice(0, 4)) {
    await files.getByRole("button", { name, exact: true }).click();
    await right.getByRole("tab", { name, exact: true }).click({ button: "right" });
    await page.getByRole("menuitem", { name: "Move to the left area", exact: true }).click();
    await revealed(left);
  }
  await files.getByRole("button", { name: names[0], exact: true }).click();
  await revealed(left);
  await files.getByRole("button", { name: names[7], exact: true }).click();
  await revealed(right);
  await page.setViewportSize({ width: 1100, height: 820 });
  await revealed(left);
  await revealed(right);

  // Tabs before the active one widen later, as late titles or fonts do, while the strip keeps its size.
  const strip = right.locator(".tab-list");
  const stripWidth = await strip.evaluate((list) => list.clientWidth);
  await page.addStyleTag({ content: '.tab-group[data-area="right"] .tab:not([data-active]) .tab-label { padding-right: 160px; }' });
  expect(await strip.evaluate((list) => list.clientWidth)).toBe(stripWidth);
  await revealed(right);

  // A manual scroll stays put until a buffer is chosen again, even the one already shown.
  await strip.evaluate((list) => { list.scrollLeft = 0; });
  await page.waitForTimeout(300);
  expect(await strip.evaluate((list) => list.scrollLeft)).toBe(0);
  const leftScroll = await left.locator(".tab-list").evaluate((list) => list.scrollLeft);
  await files.getByRole("button", { name: names[7], exact: true }).click();
  await revealed(right);
  expect(await left.locator(".tab-list").evaluate((list) => list.scrollLeft)).toBe(leftScroll);
});

test("folder expansion survives session switches, parent collapse, panel changes and reload", async ({ page }) => {
  const s = await service("file-tree");
  const project = join(s.root, "project");
  mkdirSync(join(project, "outer", "inner"), { recursive: true });
  writeFileSync(join(project, "outer", "inner", "nested.txt"), "nested\n");
  await page.goto(s.signedInUrl);
  await startSession(page, "one", project);
  const files = page.getByRole("region", { name: "Files", exact: true });
  const outer = files.getByRole("button", { name: "outer", exact: true });
  const inner = files.getByRole("button", { name: "inner", exact: true });
  await outer.click();
  await inner.click();
  await expect(files.getByRole("button", { name: "nested.txt", exact: true })).toBeVisible();
  await startSession(page, "two", project);
  await expect(outer).toHaveAttribute("aria-expanded", "false");
  await row(page, "one").click();
  await expect(inner).toHaveAttribute("aria-expanded", "true");
  await outer.click();
  await outer.click();
  await expect(inner).toHaveAttribute("aria-expanded", "true");
  await files.getByRole("button", { name: "Reload files", exact: true }).click();
  await expect(inner).toHaveAttribute("aria-expanded", "true");
  await page.getByRole("button", { name: "Toggle right panel", exact: true }).click();
  await page.getByRole("button", { name: "Toggle right panel", exact: true }).click();
  await expect(inner).toHaveAttribute("aria-expanded", "true");
  await page.reload();
  await expect(inner).toHaveAttribute("aria-expanded", "true");
  await expect(files.getByRole("button", { name: "nested.txt", exact: true })).toBeVisible();
  await outer.click();
  await page.reload();
  await expect(outer).toHaveAttribute("aria-expanded", "false");
});

test("a Markdown file opens drawn, with its links and images", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  mkdirSync(join(project, "docs", "img"), { recursive: true });
  // A 1x1 PNG.
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  writeFileSync(join(project, "docs", "img", "dot.png"), png);
  writeFileSync(join(project, "docs", "other.md"), "# Other page\n");
  writeFileSync(
    join(project, "docs", "guide.md"),
    [
      "# Guide",
      "",
      "Read **this** and [the other page](other.md), or [jump](#later).",
      "",
      "| Tool | Kind |",
      "| --- | --- |",
      "| claude | agent |",
      "",
      "- [x] done",
      "",
      "```python",
      "def hello():",
      "    return 1",
      "```",
      "",
      "![a dot](img/dot.png)",
      "",
      "<script>window.ran = true</script>",
      '<details><summary>More</summary><img src="x" onerror="window.ran = true"> hidden</details>',
      "",
      "## Later",
      "",
      "See https://example.com/docs.",
    ].join("\n"),
  );
  await page.goto(s.signedInUrl);
  await startSession(page, "demo", project);

  const details = page.locator(".details");
  await details.getByRole("button", { name: "docs" }).click();
  await details.getByRole("button", { name: "guide.md" }).click();

  const main = page.locator(".main");
  const preview = main.getByLabel("Preview of docs/guide.md");
  await expect(preview.getByRole("heading", { level: 1, name: "Guide" })).toBeVisible();
  await expect(preview.locator("strong")).toHaveText("this");
  await expect(preview.getByRole("cell", { name: "claude" })).toBeVisible();
  await expect(preview.getByRole("checkbox")).toBeChecked();
  await expect(preview.locator("pre code .hljs-keyword").first()).toHaveText("def");
  await expect(preview.getByRole("link", { name: "https://example.com/docs" })).toHaveAttribute("target", "_blank");
  await expect(preview.getByRole("img", { name: "a dot" })).toHaveAttribute("src", /^data:image\/png;base64,/);
  // HTML is drawn, but nothing in it runs.
  await expect(preview.locator("details summary")).toHaveText("More");
  await expect(preview).not.toContainText("window.ran");
  expect(await page.evaluate(() => (window as { ran?: boolean }).ran)).toBeUndefined();

  // Raw shows the text, and Preview comes back.
  await main.getByRole("button", { name: "Raw" }).click();
  await expect(main.getByLabel("Contents of docs/guide.md")).toContainText("# Guide");
  await main.getByRole("button", { name: "Preview" }).click();

  // The app drawing itself again leaves the page's elements alone, so a selection being made survives.
  await preview.getByRole("link", { name: "the other page" }).evaluate((a) => ((a as HTMLElement).dataset.kept = "yes"));
  await page.getByRole("button", { name: "Toggle right panel" }).click();
  await page.getByRole("button", { name: "Toggle right panel" }).click();
  await expect(details).toBeVisible();
  await expect(preview.getByRole("link", { name: "the other page" })).toHaveAttribute("data-kept", "yes");

  // A link to a file beside it opens that file in a tab.
  await preview.getByRole("link", { name: "the other page" }).click();
  await expect(main.getByRole("tab")).toHaveText(["demo", "guide.md", "other.md"]);
  await expect(main.getByLabel("Preview of docs/other.md").getByRole("heading", { name: "Other page" })).toBeVisible();
});

test("an image file opens drawn in the middle of the tab", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  // A 1x1 PNG.
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==", "base64");
  writeFileSync(join(project, "dot.PNG"), png);
  await page.goto(s.signedInUrl);
  await startSession(page, "demo", project);

  const details = page.locator(".details");
  await details.getByRole("button", { name: "dot.PNG" }).click();

  const main = page.locator(".main");
  await expect(main.getByRole("tab")).toHaveText(["demo", "dot.PNG"]);
  const image = main.getByRole("img", { name: "dot.PNG" });
  await expect(image).toHaveAttribute("src", /^data:image\/png;base64,/);
  expect(await image.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth)).toBe(1);
  // In the middle of the area below the bar.
  const [box, area] = [await image.boundingBox(), await main.locator(".viewer-image").boundingBox()];
  expect(Math.abs(box!.x + box!.width / 2 - (area!.x + area!.width / 2))).toBeLessThan(2);
  expect(Math.abs(box!.y + box!.height / 2 - (area!.y + area!.height / 2))).toBeLessThan(2);
  await expect(main.getByText(`${png.length} B`)).toBeVisible();
  await expect(main.getByRole("button", { name: "Wrap" })).toHaveCount(0);
});

function gitIn(folder: string) {
  return (...args: string[]) => execFileSync("git", ["-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.com", ...args]);
}

/** A repository at `folder` with these files committed. */
function repoAt(folder: string, files: Record<string, string>) {
  mkdirSync(folder, { recursive: true });
  for (const [name, text] of Object.entries(files)) writeFileSync(join(folder, name), text);
  const git = gitIn(folder);
  git("init", "-q", "-b", "main");
  git("add", ".");
  git("commit", "-q", "-m", "first");
  return git;
}

test("a file in the Changes list opens as its diff, and Open file shows its text", async ({ page }) => {
  const s = await service("alpha");
  const project = join(s.root, "project");
  repoAt(project, { "app.py": "one\ntwo\nthree\n", "gone.txt": "bye\n" });
  writeFileSync(join(project, "app.py"), "one\ndeux\nthree\n");
  rmSync(join(project, "gone.txt"));
  await page.goto(s.signedInUrl);
  await startSession(page, "demo", project);

  // A session's own repository is the only one, so it shows open.
  const changes = page.locator(".details").getByRole("region", { name: "Changes" });
  await expect(changes.getByText("1 repository with changes.")).toBeVisible();
  await changes.getByRole("button", { name: "app.py" }).click();
  const main = page.locator(".main");
  await expect(main.getByRole("tab")).toHaveText(["demo", "app.py (unstaged diff)"]);
  const diff = main.getByLabel("Changes to app.py");
  await expect(diff.locator('.diff-row[data-kind="del"]')).toHaveText(["2-two"]);
  await expect(diff.locator('.diff-row[data-kind="add"]')).toHaveText(["2+deux"]);
  await expect(main.locator(".viewer-meta")).toHaveText("+1 −1");

  await main.getByRole("button", { name: "Open file" }).click();
  await expect(main.getByRole("tab")).toHaveText(["demo", "app.py (unstaged diff)", "app.py"]);
  await expect(main.getByLabel("Contents of app.py")).toHaveText("one\ndeux\nthree\n");

  // A deleted file opens too, as its removed lines, with nothing to open.
  await changes.getByRole("button", { name: "gone.txt" }).click();
  await expect(main.getByLabel("Changes to gone.txt").locator('.diff-row[data-kind="del"]')).toHaveText(["1-bye"]);
  await expect(main.getByRole("button", { name: "Open file" })).toHaveCount(0);
  await expect(page.locator(".details").getByRole("region", { name: "Files" })).toBeVisible();
});

test("Changes lists the dirty repositories two folders down, each opening its own diffs", async ({ page }) => {
  const s = await service("alpha");
  // As a project folder: not a repository itself, with repositories under code/ and elsewhere.
  const project = join(s.root, "project");
  const app = repoAt(join(project, "code", "app"), { "a.txt": "app\n", "old.txt": "rename me\n".repeat(20) });
  repoAt(join(project, "code", "clean"), { "a.txt": "x\n" });
  repoAt(join(project, "other", "app"), { "a.txt": "other\n" });
  repoAt(join(project, "deep", "er", "still"), { "a.txt": "x\n" });
  writeFileSync(join(project, "code", "app", "a.txt"), "app two\n");
  app("add", "a.txt");
  writeFileSync(join(project, "code", "app", "a.txt"), "app three\n");
  app("mv", "old.txt", "new.txt");
  writeFileSync(join(project, "code", "app", "fresh.txt"), "fresh\n");
  writeFileSync(join(project, "other", "app", "a.txt"), "other two\n");
  writeFileSync(join(project, "deep", "er", "still", "a.txt"), "too deep\n");
  await page.goto(s.signedInUrl);
  await startSession(page, "demo", project);

  const changes = page.locator(".details").getByRole("region", { name: "Changes" });
  await expect(changes.getByText("2 repositories with changes, 1 clean.")).toBeVisible();
  // Two share the name app, so each shows as its path; with two, both start shut.
  const first = changes.getByRole("button", { name: /code\/app/ });
  const second = changes.getByRole("button", { name: /other\/app/ });
  await expect(first).toHaveAttribute("aria-expanded", "false");
  await expect(second).toHaveAttribute("aria-expanded", "false");
  await expect(changes.getByRole("button", { name: /still/ })).toHaveCount(0);

  await first.click();
  await expect(first).toHaveAttribute("aria-expanded", "true");
  await expect(changes.locator(".changes-stage-title")).toHaveText(["Staged 2", "Unstaged 1", "Untracked 1"]);
  const main = page.locator(".main");
  const buffer = main.locator("[data-file-buffer]:not([hidden])");
  await changes.getByRole("button", { name: /^M\s*a\.txt$/ }).first().click();
  await expect(main.getByRole("tab", { name: "a.txt (staged diff)", selected: true })).toBeVisible();
  await expect(buffer.getByLabel("Changes to code/app/a.txt").locator('.diff-row[data-kind="add"]')).toHaveText(["1+app two"]);
  await changes.getByRole("button", { name: /^M\s*a\.txt$/ }).last().click();
  await expect(main.getByRole("tab", { name: "a.txt (unstaged diff)", selected: true })).toBeVisible();
  await expect(buffer.getByLabel("Changes to code/app/a.txt").locator('.diff-row[data-kind="add"]')).toHaveText(["1+app three"]);
  await changes.getByRole("button", { name: /new\.txt from old\.txt/ }).click();
  await expect(buffer.locator(".diff-notes")).toContainText("rename from old.txt");
  await changes.getByRole("button", { name: /^N\s*fresh\.txt$/ }).click();
  await expect(buffer.getByLabel("Changes to code/app/fresh.txt").locator('.diff-row[data-kind="add"]')).toHaveText(["1+fresh"]);

  // The same path in the other repository opens that repository's change.
  await second.click();
  await changes.getByRole("button", { name: /^M\s*a\.txt$/ }).last().click();
  await expect(buffer.getByLabel("Changes to other/app/a.txt").locator('.diff-row[data-kind="add"]')).toHaveText(["1+other two"]);

  // Committing makes a repository clean, and Reload drops it from the list.
  app("add", "-A");
  app("commit", "-q", "-m", "second");
  await changes.getByRole("button", { name: "Reload changes" }).click();
  await expect(changes.getByText("1 repository with changes, 2 clean.")).toBeVisible();
  // No other repository shares its name now, and it was unfolded by hand.
  await expect(changes.getByRole("button", { name: /app/ })).toHaveAttribute("aria-expanded", "true");
});

test("Changes follows the selected session, and says when there is nothing to list", async ({ page }) => {
  const s = await service("alpha");
  const dirty = join(s.root, "project");
  repoAt(dirty, { "a.txt": "x\n" });
  writeFileSync(join(dirty, "a.txt"), "y\n");
  const plain = join(s.root, "plain");
  mkdirSync(plain);
  const clean = join(s.root, "clean");
  repoAt(clean, { "a.txt": "x\n" });
  await page.goto(s.signedInUrl);
  await startSession(page, "dirty", dirty);
  await startSession(page, "plain", plain);
  await startSession(page, "clean", clean);

  const changes = page.locator(".details").getByRole("region", { name: "Changes" });
  for (const [name, note] of [
    ["dirty", "1 repository with changes."],
    ["plain", "No git repositories here or two folders down."],
    ["clean", "No uncommitted changes in the repository here."],
    ["dirty", "1 repository with changes."],
  ]) {
    await page.locator(".main").getByRole("tab", { name }).click();
    await expect(changes.getByText(note)).toBeVisible();
    await expect(page.locator(".details").getByRole("heading", { name: "Changes" })).toHaveCount(1);
  }

  // Turned off, the section goes; Files stays.
  const [connection] = await page.evaluate(() => JSON.parse(localStorage.getItem("agentop.connections") ?? "[]") as { token: string }[]);
  const auth = { Authorization: `Bearer ${connection.token}` };
  expect((await page.request.post(`${s.url}/api/v3/plugin/changes/disable`, { headers: auth })).ok()).toBe(true);
  await expect(changes).toHaveCount(0);
  await expect(page.locator(".details").getByRole("region", { name: "Files" })).toBeVisible();
});
