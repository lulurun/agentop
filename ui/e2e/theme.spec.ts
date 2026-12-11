import { expect, test, type Page } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { Service } from "./service";
import { startSessionFromForm } from "./start";

const css = readFileSync(join(process.cwd(), "src/styles.css"), "utf8");

async function hook(page: Page, name: string, value: string) {
  await page.locator("html").evaluate((root, [name, value]) => root.setAttribute(`data-hook-${name}`, value), [name, value]);
}

async function computed(page: Page, selector: string, prop: string, pseudo?: string) {
  return page.locator(selector).evaluate((element, [prop, pseudo]) => getComputedStyle(element, pseudo).getPropertyValue(prop), [prop, pseudo] as const);
}

async function fixtures(page: Page) {
  await page.setContent(`
    <aside class="sidebar">
      <button class="session-row" aria-current="true" data-status="starting">
        <i class="mark mark-starting"></i><span class="session-tag">Tag</span>
        <span class="session-meta"><span class="attention-tag">Attention</span><b class="tool-badge" data-tool="claude">Claude</b></span>
      </button>
      <div class="project-row" aria-current="true"><button class="project-pick">Project</button></div>
      <button class="memory-result" aria-current="true" data-role="assistant">
        <span class="memory-result-title">Title</span><span class="memory-result-session">Session</span>
        <span class="memory-hit-text"><strong>Assistant</strong></span>
        <span class="dialogue-status" data-status="failed">Status</span><span class="dialogue-done">Done</span>
        <mark>Match</mark><span class="memory-keyword">Keyword</span>
      </button>
      <button class="fold-toggle"><i class="fold-chevron"></i>Section title</button>
    </aside>
    <div class="workbench" data-areas="2">
      <div class="tab-group" data-focused>
        <div class="tab-bar"><div class="tab" data-active>
          <button class="tab-label" data-status="running">Tab</button><button class="tab-close">×</button>
        </div></div>
      </div>
      <div class="splitter splitter-areas"></div>
    </div>
    <div class="details"></div>
    <div class="view"><h2>View heading</h2></div>
    <dialog class="dialog"><h2>Dialog heading</h2></dialog>
    <section class="status-section"><h3>Status heading</h3></section>
    <section class="settings-plugins"><h3>Settings heading</h3></section>
    <div class="steps"><ul><li data-state="active">Step</li></ul></div>
    <div class="composer" data-reception="checking">
      <textarea></textarea><div class="composer-tools"><button class="input-send">Send</button><i class="reception-pulse"></i></div>
    </div>
    <div class="select-list"><div class="select-option">Option</div></div>
    <button class="select-trigger" data-variant="bordered">Trigger</button>
    <div id="palette"></div>
  `);
  await page.addStyleTag({ content: css });
  await page.locator("dialog").evaluate((dialog: HTMLDialogElement) => dialog.showModal());
  await page.locator("#palette").evaluate((element) => {
    element.style.color = "var(--text)";
    element.style.background = "var(--surface)";
    element.style.border = "1px solid var(--action)";
  });
}

test("Default hook attributes preserve every computed fixture style and box", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await fixtures(page);
  const snapshot = () => page.locator("body *").evaluateAll((elements) => elements.map((element) => ({
    box: element.getBoundingClientRect().toJSON(),
    styles: [null, "::before", "::after"].map((pseudo) => {
      const style = getComputedStyle(element, pseudo);
      return [...style].map((name) => [name, style.getPropertyValue(name)]);
    }),
  })));
  // Freeze active loops at equal times on both reads.
  await page.evaluate(() => { for (const animation of document.getAnimations()) { animation.pause(); animation.currentTime = 0; } });
  const before = await snapshot();
  for (const [name, value] of Object.entries({ selection: "edge", tab: "flat", divider: "line", heading: "none", motion: "subtle" })) {
    await hook(page, name, value);
  }
  expect(await snapshot()).toEqual(before);
});

test("selection fill and outline preserve row boxes and the contrast pairs", async ({ page }) => {
  await fixtures(page);
  const rows = [".session-row", ".project-row", ".memory-result"];
  const before = await Promise.all(rows.map((row) => page.locator(row).boundingBox()));
  const text = await computed(page, "#palette", "color");
  const surface = await computed(page, "#palette", "background-color");
  const action = await computed(page, "#palette", "border-top-color");
  expect(await computed(page, ".memory-hit-text strong", "color")).toBe(action);
  expect(await computed(page, ".dialogue-status", "color")).not.toBe(text);
  const keywordColor = await computed(page, ".memory-keyword", "color");
  const keywordBacking = await computed(page, ".memory-keyword", "background-color");
  await hook(page, "selection", "fill");
  for (const row of rows) {
    expect(await computed(page, row, "box-shadow")).toBe("none");
    await expect(page.locator(row)).toHaveCSS("background-color", /color\(srgb /);
  }
  for (const selector of [
    ".session-tag", ".session-meta", ".attention-tag", ".project-pick", ".memory-result-title", ".memory-result-session",
    ".memory-hit-text strong", ".dialogue-status", ".dialogue-done", ".memory-result mark",
  ]) {
    await expect(page.locator(selector)).toHaveCSS("color", text);
  }
  expect(await computed(page, ".tool-badge", "color")).not.toBe(text);
  await expect(page.locator(".memory-keyword")).toHaveCSS("color", keywordColor);
  await expect(page.locator(".memory-keyword")).toHaveCSS("background-color", keywordBacking);
  await expect(page.locator(".tool-badge")).toHaveCSS("background-color", /color\(srgb [^/]+\)/);
  await expect(page.locator(".memory-result mark")).toHaveCSS("background-color", /color\(srgb [^/]+\)/);
  expect(await Promise.all(rows.map((row) => page.locator(row).boundingBox()))).toEqual(before);
  await hook(page, "selection", "outline");
  for (const row of rows) {
    await expect(page.locator(row)).toHaveCSS("background-color", surface);
    await expect(page.locator(row)).toHaveCSS("box-shadow", `${action} 0px 0px 0px 2px inset`);
  }
  expect(await Promise.all(rows.map((row) => page.locator(row).boundingBox()))).toEqual(before);
});

test("tab, divider and heading hooks paint without moving the tabs or dividers", async ({ page }) => {
  await fixtures(page);
  const selectors = [".tab", ".tab-label", ".tab-close", ".sidebar", ".details", ".splitter-areas"];
  const boxes = () => Promise.all(selectors.map((selector) => page.locator(selector).boundingBox()));
  const before = await boxes();
  const text = await computed(page, "#palette", "color");
  const surface = await computed(page, "#palette", "background-color");
  const action = await computed(page, "#palette", "border-top-color");
  await hook(page, "tab", "underline");
  await expect(page.locator(".tab")).toHaveCSS("background-color", surface);
  await expect(page.locator(".tab")).toHaveCSS("box-shadow", `${action} 0px 2px 0px 0px inset, ${action} 0px -2px 0px 0px inset`);
  expect(await boxes()).toEqual(before);
  await hook(page, "tab", "pill");
  await expect(page.locator(".tab")).toHaveCSS("box-shadow", `${action} 0px 2px 0px 0px inset`);
  for (const selector of [".tab-label", ".tab-close"]) {
    await expect(page.locator(selector)).toHaveCSS("color", text);
    await expect(page.locator(selector)).toHaveCSS("border-radius", "999px");
    await expect(page.locator(selector)).toHaveCSS("background-color", /color\(srgb /);
  }
  expect(await boxes()).toEqual(before);
  await hook(page, "divider", "gap");
  const ink = await computed(page, "body", "background-color");
  await expect(page.locator(".sidebar")).toHaveCSS("border-right-color", ink);
  await expect(page.locator(".details")).toHaveCSS("border-left-color", ink);
  await expect(page.locator(".splitter-areas")).toHaveCSS("background-color", ink);
  expect(await boxes()).toEqual(before);
  await hook(page, "divider", "none");
  await expect(page.locator(".sidebar")).toHaveCSS("border-right-color", "rgba(0, 0, 0, 0)");
  await expect(page.locator(".details")).toHaveCSS("border-left-color", "rgba(0, 0, 0, 0)");
  await expect(page.locator(".splitter-areas")).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
  expect(await boxes()).toEqual(before);
  const headings = page.locator(".fold-toggle, .view h2, .dialog h2, .status-section h3, .settings-plugins h3");
  await hook(page, "heading", "uppercase");
  for (const heading of await headings.all()) await expect(heading).toHaveCSS("text-transform", "uppercase");
  await hook(page, "heading", "small-caps");
  for (const heading of await headings.all()) await expect(heading).toHaveCSS("font-variant-caps", "small-caps");
});

test("border and backdrop tokens control paint and preserve outer geometry", async ({ page }) => {
  await fixtures(page);
  await page.locator(".composer").evaluate((element) => element.removeAttribute("data-reception"));
  const selectors = [".dialog", ".composer", ".select-trigger", ".select-list"];
  const boxes = () => Promise.all(selectors.map((selector) => page.locator(selector).boundingBox()));
  const before = await boxes();
  expect(await computed(page, ".dialog", "background-color", "::backdrop")).toBe("rgba(8, 11, 16, 0.55)");
  await page.locator("html").evaluate((element: HTMLElement) => {
    element.style.setProperty("--border-width", "2px");
    element.style.setProperty("--control-line", "#447788");
    element.style.setProperty("--backdrop", "#00881188");
  });
  for (const selector of selectors) {
    await expect(page.locator(selector)).toHaveCSS("border-top-width", "2px");
    await expect(page.locator(selector)).toHaveCSS("border-top-color", "rgb(68, 119, 136)");
  }
  expect(await boxes()).toEqual(before);
  expect(await computed(page, ".dialog", "background-color", "::backdrop")).toBe("rgba(0, 136, 17, 0.533)");
});

test("reduced motion overrides lively and keeps the status shapes visible", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await fixtures(page);
  const transitions = [[".fold-chevron"], [".splitter", "::before"], [".composer"], [".input-send"]];
  const loops = [[".mark-starting"], [".steps li", "::before"], [".composer", "::before"], [".reception-pulse"]];
  const durations = (items: string[][], property: string) => Promise.all(items.map(([selector, pseudo]) => computed(page, selector, property, pseudo)));
  expect(await durations(transitions, "transition-duration")).toEqual(["0.12s", "0.12s", "0.12s, 0.12s", "0.12s, 0.12s"]);
  expect(await durations(loops, "animation-duration")).toEqual(["0.9s", "0.9s", "1.3s", "1.1s"]);
  await hook(page, "motion", "lively");
  expect(await durations(transitions, "transition-duration")).toEqual(["0.2s", "0.2s", "0.2s, 0.2s", "0.2s, 0.2s"]);
  expect(await durations(transitions, "transition-timing-function")).toEqual(["ease-out", "ease-out", "ease-out", "ease-out"]);
  expect(await durations(loops, "animation-duration")).toEqual(["0.9s", "0.9s", "1.3s", "1.1s"]);
  const stopped = async () => {
    expect(await durations(transitions, "transition-duration")).toEqual(["0s", "0s", "0s", "0s"]);
    expect(await durations(loops, "animation-duration")).toEqual(["0s", "0s", "0s", "0s"]);
  };
  await page.emulateMedia({ reducedMotion: "reduce" });
  await stopped();
  for (const selector of [".mark-starting", ".reception-pulse"]) {
    await expect(page.locator(selector)).toBeVisible();
    await expect(page.locator(selector)).toHaveCSS("border-radius", "50%");
  }
  expect(await computed(page, ".steps li", "content", "::before")).toBe('""');
  expect(await computed(page, ".steps li", "border-top-style", "::before")).toBe("solid");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await hook(page, "motion", "none");
  await stopped();
});

test("terminal decorations and pane highlights use search tokens", async ({ page }) => {
  const service = await new Service("theme-search").start();
  try {
    const project = join(service.root, "project");
    writeFileSync(join(project, "search.txt"), "agent ready\nagent ready again\n");
    await page.addInitScript(() => {
      localStorage.setItem("agentop.renderer", "dom");
      localStorage.setItem("agentop.input.mode", "terminal");
    });
    await page.goto(service.signedInUrl);
    await startSessionFromForm(page, { cwd: project, name: "search" });
    const terminal = page.locator(".tab-pane:not([hidden]) .terminal");
    await terminal.getByRole("button", { name: "Search", exact: true }).click();
    const terminalQuery = terminal.getByRole("textbox", { name: "Search terminal" });
    await terminalQuery.fill("agent");
    await expect(terminal.locator(".pane-search [role=status]")).toContainText("of");
    // xterm paints the selection over its decoration until a terminal click clears it.
    const clearSelection = () => terminal.locator(".xterm-screen").click({ position: { x: 4, y: 60 } });
    await clearSelection();
    const active = terminal.locator(".xterm-rows span");
    await expect.poll(() => active.evaluateAll((elements) => elements.map((element) => getComputedStyle(element).backgroundColor))).toContain("rgb(255, 224, 138)");
    const override = (name: string, value: string) => page.locator("html").evaluate((element: HTMLElement, [name, value]) => element.style.setProperty(name, value), [name, value]);
    await override("--search-active", "#aa2255");
    await terminalQuery.fill("ready");
    await clearSelection();
    await expect.poll(() => active.evaluateAll((elements) => elements.map((element) => getComputedStyle(element).backgroundColor))).toContain("rgb(170, 34, 85)");
    await terminalQuery.press("Escape");

    await page.getByRole("region", { name: "Files", exact: true }).getByRole("button", { name: "search.txt", exact: true }).click();
    const pane = page.locator(".tab-pane[data-file-buffer]:not([hidden])");
    await pane.locator("[data-search-scope]").first().focus();
    await page.keyboard.press("Control+Shift+Slash");
    await pane.getByRole("textbox", { name: /Search/ }).fill("agent");
    const text = pane.locator(".viewer-text");
    const getHighlight = (active: boolean) => text.evaluate((element, active) => {
      const name = [...CSS.highlights.keys()].find((name) => name.endsWith("-active") === active);
      if (!name) return null;
      const style = getComputedStyle(element, `::highlight(${name})`);
      return [style.backgroundColor, style.color, CSS.highlights.get(name)?.size];
    }, active);
    await expect.poll(() => getHighlight(false)).toEqual(["rgb(119, 92, 22)", "rgb(255, 255, 255)", 2]);
    await expect.poll(() => getHighlight(true)).toEqual(["rgb(255, 224, 138)", "rgb(17, 17, 17)", 1]);
    await override("--highlight-bg", "#224488");
    await override("--highlight-active-fg", "#f3f3f3");
    expect(await getHighlight(false)).toEqual(["rgb(34, 68, 136)", "rgb(255, 255, 255)", 2]);
    expect(await getHighlight(true)).toEqual(["rgb(255, 224, 138)", "rgb(243, 243, 243)", 1]);
  } finally {
    await service.dispose();
  }
});
