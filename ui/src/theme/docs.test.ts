import { describe, expect, it } from "vitest";
import { contrastReport } from "./contrast";
import { defaultTheme } from "./default";
import { parseTheme } from "./package";
// @ts-expect-error The UI has no Node types; the test only reads the guide from disk.
import { readFileSync } from "node:fs";

// Vite serves files outside its root as /@fs/<path>; the path is resolved from this file, not the working directory.
const guide = decodeURIComponent(new URL("../../../docs/0_10_01_ui-themes.md", import.meta.url).pathname).replace(/^\/@fs(?=\/)/, "");
const text: string = readFileSync(guide, "utf8");

const fences = [...text.matchAll(/^```(\w+)(?: ([\w-]+))?\n([\s\S]*?)^```$/gm)].map(([, lang, tag, body]) => ({ lang, tag, body }));
const encode = (body: string) => new TextEncoder().encode(body);
const internal = /^(ui|code|edge|ui-stack|code-stack|border-extra|motion-.*)$/;

describe("theme author documentation examples", () => {
  it("tags every JSON fence so none escapes validation", () => {
    const json = fences.filter((fence) => fence.lang === "json");
    expect(json.length).toBeGreaterThanOrEqual(8);
    for (const fence of json) {
      expect(["theme-valid", "theme-invalid", "theme-contrast-invalid", "theme-shape"]).toContain(fence.tag);
    }
  });

  it.each(fences.filter((fence) => fence.tag === "theme-valid").map((fence, index) => [index, fence.body] as const))(
    "valid example %i imports and passes contrast", (_index, body) => {
      const theme = parseTheme(encode(body));
      expect(contrastReport(theme).failures).toEqual([]);
    });

  it("lists unknown names of the tolerant example as ignored", () => {
    const body = fences.find((fence) => fence.body.includes('"future-proof"'))!.body;
    expect(parseTheme(encode(body)).warnings).toEqual([
      "Unknown theme field: extra", "Unknown theme value: shared.sparkle", "Unknown theme value: shared.hooks.glow",
    ]);
  });

  it.each(fences.filter((fence) => fence.tag === "theme-invalid").map((fence, index) => [index, fence.body] as const))(
    "invalid example %i is refused by the parser", (_index, body) => {
      expect(() => parseTheme(encode(body))).toThrow();
    });

  it("refuses the contrast example only on contrast", () => {
    const [fence] = fences.filter((item) => item.tag === "theme-contrast-invalid");
    const failures = contrastReport(parseTheme(encode(fence.body))).failures;
    expect(failures).toContain("dark control-line / ink: 1.49 < 3.00");
    expect(failures.length).toBeGreaterThan(0);
  });

  it("refuses the Sunburst glass example only on contrast", () => {
    const fence = fences.find((item) => item.tag === "theme-contrast-invalid" && item.body.includes('"sunburst"'))!;
    expect(contrastReport(parseTheme(encode(fence.body))).failures).toContain("dark quiet / glass header: 1.57 < 4.50");
  });

  it("refuses the floating-panel examples with the messages the guide quotes", () => {
    const body = (id: string) => fences.find((fence) => fence.body.includes(`"${id}"`))!.body;
    expect(parseTheme(encode(body("floating-bloom"))).panels).toMatchObject({ margin: 12, gap: 12, radius: 20 });
    const shadow = "Invalid theme panels: panels.dark.shadow must be #rrggbbaa with alpha 00 to 99.";
    expect(text).toContain(shadow);
    expect(() => parseTheme(encode(body("sneaky-shadow")))).toThrow(shadow);
    const radius = "Invalid theme panels: panels.radius must be an integer from 0 to 24.";
    expect(text).toContain(radius);
    for (const value of ['"22px"', "28"]) {
      expect(() => parseTheme(encode(body("floating-bloom").replace('"radius": 20', `"radius": ${value}`)))).toThrow(radius);
    }
    const gap = contrastReport(parseTheme(encode(body("bright-gaps")))).failures;
    expect(gap).toEqual([expect.stringMatching(/^dark action \/ canvas gap: /)]);
    expect(text).toContain(`\`${gap[0]}\``);
  });

  it("parses the font shape example", () => {
    const [fence] = fences.filter((item) => item.tag === "theme-shape");
    expect(parseTheme(encode(fence.body)).fonts).toHaveLength(1);
  });

  it("documents exactly the tokens the validator accepts, with no unknown warnings", () => {
    const [block] = fences.filter((item) => item.tag === "theme-tokens");
    const pairs = block.body.trim().split("\n").map((line) => line.split(/: (.*)/s).slice(0, 2) as [string, string]);
    const shared = Object.fromEntries(pairs);
    const theme = parseTheme(encode(JSON.stringify({ format: "agentop-theme", schema: 1, id: "all-tokens", name: "All tokens", shared })));
    expect(theme.warnings).toEqual([]);
    expect(Object.keys(theme.shared).sort()).toEqual(pairs.map(([name]) => name).sort());
    const documented = new Set(pairs.map(([name]) => name));
    const missing = Object.keys({ ...defaultTheme.shared, ...defaultTheme.dark })
      .filter((name) => !internal.test(name) && !documented.has(name) && !/^ansi-/.test(name));
    expect(missing).toEqual([]);
  });

  it("documents every hook value", () => {
    for (const value of ["edge", "fill", "outline", "flat", "underline", "pill", "line", "gap", "none", "uppercase", "small-caps", "subtle", "lively"]) {
      expect(text).toContain(`\`${value}\``);
      const hook = ["edge", "fill", "outline"].includes(value) ? "selection-style" : ["flat", "underline", "pill"].includes(value) ? "tab-style"
        : ["line", "gap"].includes(value) ? "panel-divider" : ["uppercase", "small-caps"].includes(value) ? "heading-case" : value === "none" ? "motion" : "motion";
      const body = JSON.stringify({ format: "agentop-theme", schema: 1, id: "hook", name: "Hook", shared: { hooks: { [hook]: value } } });
      expect(parseTheme(encode(body)).warnings).toEqual([]);
    }
  });
});
