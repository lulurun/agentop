import type { Locator, Page } from "@playwright/test";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const PROPS = [
  "display", "position", "box-sizing", "margin", "padding", "border-top", "border-right", "border-bottom", "border-left",
  "border-radius", "background-color", "background-image", "color", "font-family", "font-size", "font-weight",
  "font-variant-numeric", "line-height", "letter-spacing", "text-transform", "text-decoration-line", "text-overflow",
  "white-space", "box-shadow", "outline", "outline-offset", "opacity", "visibility", "pointer-events", "z-index",
  "gap", "transform", "filter", "backdrop-filter", "mask-image", "cursor", "appearance", "color-scheme",
  "animation-name", "animation-duration", "transition-property", "transition-duration",
];

/** Replace what differs from run to run (temp dirs, ports, clocks, versions) with fixed text of fixed width. */
function normalize() {
  const rules: [RegExp, string][] = [
    [/\/tmp\/agentop-e2e-[A-Za-z0-9]+/g, "/tmp/agentop-e2e-XXXXXX"],
    [/agentop-e2e-[A-Za-z0-9]{6}/g, "agentop-e2e-XXXXXX"],
    [/(?<![\d.])\bv?\d+\.\d+\.\d+(-\d+-g[0-9a-f]+)?(-dirty)?(?![.\d])/g, "v0.0.0"],
    [/agentop-launch-[A-Za-z0-9_]+/g, "agentop-launch-XXXXXXXX"],
    [/\b(alpha|beta|gamma)-[a-z0-9]{6}\b/g, "$1-xxxxxx"],
    [/\b\d+(\.\d+)? ms\b/g, "5 ms"],
    [/\((?=[0-9a-f]*\d)[0-9a-f]{7,12}\)/g, "(0000000)"],
    [/(?<!Last )\b(under a minute|\d+(\.\d+)? ?(seconds?|minutes?|hours?|days?|weeks?|months?|s|m|h|d|w)( \d+ ?(s|m|h))?)( ago)?\b/gi, "5 min"],
    [/\b\d{1,2}:\d{2}(:\d{2})?( ?[AP]M)?\b/g, "00:00"],
    [/\b\d{1,2}\/\d{1,2}\/20\d\d\b|\b\d{1,2}\/\d{1,2}(?=, \d)/g, "1/1"],
    [/\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}(, \d{4})?\b/g, "Jan 1"],
    [/\b20\d\d-\d\d-\d\d\b/g, "2000-01-01"],
    [/\b\d+(\.\d+)? MB\b/g, "100 MB"],
    [/\bfake-\d+\b/g, "fake-0000"],
  ];
  const fix = (text: string) => rules.reduce((out, [pattern, to]) => out.replace(pattern, to), text);
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const next = fix(node.nodeValue ?? "");
    if (next !== node.nodeValue) node.nodeValue = next;
  }
  for (const input of document.querySelectorAll<HTMLInputElement>("input:not([type=number]):not([type=checkbox]), textarea")) {
    const next = fix(input.value);
    if (next !== input.value) input.value = next;
    if (input.placeholder) input.placeholder = fix(input.placeholder);
  }
  // The process id is a bare number, so it is found by its label.
  for (const row of document.querySelectorAll(".detail-row")) {
    if (row.querySelector("dt")?.textContent === "Process") row.querySelector("dd")!.textContent = "1000";
  }
}

function styles(props: string[]) {
  const table: string[] = [];
  const seen = new Map<string, number>();
  const elements: [string, number[], number, number?, number?][] = [];
  const id = (style: CSSStyleDeclaration) => {
    const value = props.map((p) => style.getPropertyValue(p)).join("|");
    let found = seen.get(value);
    if (found === undefined) {
      found = table.push(value) - 1;
      seen.set(value, found);
    }
    return found;
  };
  const walk = (element: Element, path: string) => {
    const rects = element.getClientRects();
    const style = getComputedStyle(element);
    if (style.display === "none") return;
    if (rects.length) {
      const r = element.getBoundingClientRect();
      const pseudo = (name: string) => {
        const s = getComputedStyle(element, name);
        return s.content === "none" || s.content === "normal" ? undefined : id(s);
      };
      elements.push([path, [r.x, r.y, r.width, r.height].map((v) => Math.round(v * 2) / 2), id(style), pseudo("::before"), pseudo("::after")]);
    }
    // xterm's rows are one span per run of cells; the container's style stands for them.
    if (element.classList.contains("xterm") || element.tagName === "svg") return;
    const counts: Record<string, number> = {};
    for (const child of element.children) {
      const name = child.tagName.toLowerCase() + [...child.classList].map((c) => `.${c}`).join("");
      const n = (counts[name] = (counts[name] ?? 0) + 1);
      walk(child, `${path}>${name}[${n}]`);
    }
  };
  walk(document.body, "body");
  const root = getComputedStyle(document.documentElement);
  const names = new Set<string>();
  for (const sheet of document.styleSheets) {
    for (const rule of sheet.cssRules) {
      for (const m of rule.cssText.matchAll(/(--[a-z0-9-]+)\s*:/g)) names.add(m[1]);
    }
  }
  const tokens = Object.fromEntries([...names].sort().map((n) => [n, root.getPropertyValue(n).trim()]));
  return { props, table, elements, tokens };
}

export interface Entry {
  name: string;
  note?: string;
  options?: unknown;
}

export class Recorder {
  readonly entries: Entry[] = [];
  constructor(readonly dir: string) {
    mkdirSync(dir, { recursive: true });
  }

  /** `clip` limits the image to one element and its surroundings; the styles are always the whole page's. */
  async snap(page: Page, name: string, options: { clip?: Locator; keepMouse?: boolean; note?: string; options?: unknown } = {}) {
    if (!options.keepMouse) await page.mouse.move(0, 0);
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(350);
    await page.evaluate(normalize);
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
    let clip: { x: number; y: number; width: number; height: number } | undefined;
    if (options.clip) {
      await options.clip.scrollIntoViewIfNeeded();
      const box = (await options.clip.boundingBox())!;
      const size = page.viewportSize()!;
      const x = Math.max(0, box.x - 16);
      const y = Math.max(0, box.y - 16);
      clip = { x, y, width: Math.min(size.width - x, box.width + 32), height: Math.min(size.height - y, box.height + 32) };
    }
    if (process.env.BASELINE_THEME_FIXTURE) {
      const widths = await page.evaluate(() => {
        const root = document.documentElement;
        return { viewport: root.clientWidth, document: root.scrollWidth, body: document.body.scrollWidth };
      });
      if (widths.document > widths.viewport || widths.body > widths.viewport) {
        throw new Error(`${name} has horizontal page overflow: ${JSON.stringify(widths)}`);
      }
    }
    await page.screenshot({ path: join(this.dir, `${name}.png`), animations: "disabled", caret: "hide", clip });
    writeFileSync(join(this.dir, `${name}.json`), JSON.stringify(await page.evaluate(styles, PROPS)));
    this.entries.push({ name, note: options.note, options: options.options });
  }

  finish(extra: Record<string, unknown>) {
    writeFileSync(join(this.dir, "scenes.json"), JSON.stringify({ ...extra, scenes: this.entries }, null, 2));
  }
}

/** A Select's contract: its label and state, and (when its list is open) what the list offers. */
export async function describeSelect(select: Locator) {
  const label = await select.evaluate((el: HTMLElement) => el.getAttribute("aria-label") ?? document.getElementById(el.getAttribute("aria-labelledby") ?? "")?.textContent ?? null);
  const state = await select.evaluate((el: HTMLButtonElement) => ({ value: el.dataset.value ?? "", disabled: el.disabled, required: el.getAttribute("aria-required") === "true" }));
  const options = await select.page().getByRole("listbox").evaluateAll((lists) =>
    lists.flatMap((list) =>
      [...list.querySelectorAll<HTMLElement>('[role="option"]')].map((o) => ({
        value: o.dataset.value ?? "",
        text: o.textContent ?? "",
        disabled: o.getAttribute("aria-disabled") === "true",
        selected: o.getAttribute("aria-selected") === "true",
        group: o.closest('[role="group"]')?.querySelector(":scope > .select-group-label")?.textContent ?? null,
      })),
    ),
  );
  return { label, ...state, options };
}
