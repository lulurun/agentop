import { afterEach, describe, expect, it, vi } from "vitest";
import { canvasCorners, type SchemeCanvas } from "./canvas";
import { contrastReport, glassRange } from "./contrast";
import { contractVersion, readCache, themeCacheBase } from "./grammar";
import { inspectFile } from "./importer";
import { parseTheme } from "./package";
import { canvasDeclarations, writeThemeStyle } from "./stylesheet";

const { readFileSync } = await vi.importActual<{ readFileSync(path: string, encoding: "utf8"): string }>("node:fs");
const guide = decodeURIComponent(new URL("../../../docs/0_10_01_ui-themes.md", import.meta.url).pathname).replace(/^\/@fs(?=\/)/, "");
const examples = [...readFileSync(guide, "utf8").matchAll(/^```json theme-[\w-]+\n([\s\S]*?)^```$/gm)].map((match) => match[1]);
const example = examples.find((body) => body.includes('"glass-bloom"'))!;
const workbenchExample = examples.find((body) => body.includes('"workbench-bloom"'))!;
const sunburst = examples.find((body) => body.includes('"sunburst"'))!;
const header = { format: "agentop-theme", schema: 3, id: "canvas-test", name: "Canvas test" };
const encode = (text: string) => new TextEncoder().encode(text);
const parse = (change: object) => parseTheme(encode(JSON.stringify({ ...header, ...change })));
const radial = { kind: "radial", color: "#123ABC", opacity: 90, x: 14, y: 18, width: 42, height: 46, fade: 70 };
const linear = { kind: "linear", color: "#123ABC", opacity: 60, angle: 0, fade: 45 };
const base = { base: "#07090D" };
const canvas = { dark: base };
const bloomCanvas = (...blooms: unknown[]) => ({ dark: { ...base, blooms } });
const glassCanvas = (glass: unknown) => ({ dark: { ...base, glass } });

describe("schema-3 import", () => {
  it("imports both schemes and verifies the contrast of the documented theme", async () => {
    const imported = await inspectFile(new File([example], "glass-bloom.json"));
    expect(imported).toMatchObject({ ok: true, theme: { warnings: [] } });
    if (!imported.ok) throw new Error(imported.message);
    expect(imported.theme.canvas?.dark?.blooms.map((bloom) => bloom.color)).toEqual(["#1d4fa8", "#4b2c9a", "#0e6a6b"]);
    expect(imported.theme.canvas?.light?.blooms.map((bloom) => bloom.kind)).toEqual(["radial", "radial", "linear"]);
    expect(imported.inherited.filter((line) => line.includes("glass"))).toEqual([]);
  });

  it("normalizes hex, retains bloom order and drops zero blur", () => {
    expect(parse({ canvas: { dark: { ...base, blooms: [linear, radial], glass: { left: "#AABBCC66", right: "#ABCDEF", blur: 0 } } } }).canvas)
      .toEqual({ dark: { base: "#07090d", blooms: [{ ...linear, color: "#123abc" }, { ...radial, color: "#123abc" }], glass: { left: "#aabbcc66", right: "#abcdef" } } });
  });

  it.each([
    ["absent canvas", {}, "A schema-3 theme requires a canvas object."],
    ["null canvas", { canvas: null }, "Expected an object."],
    ["array canvas", { canvas: [] }, "Expected an object."],
    ["empty canvas", { canvas: {} }, "A schema-3 theme requires a canvas for at least one scheme."],
    ["unknown scheme", { canvas: { shared: base, dark: null } }, "Unknown theme canvas field: canvas.shared."],
    ["nonobject scheme", { canvas: { dark: 42 } }, "Expected an object."],
    ["scheme order", { canvas: { light: {}, dark: null } }, "Invalid theme canvas: canvas.light.base is required."],
    ["unknown before missing", { canvas: { dark: { size: 10, opacity: 10 } } }, "Unknown theme canvas field: canvas.dark.size."],
    ["missing base", { canvas: { dark: { blooms: null } } }, "Invalid theme canvas: canvas.dark.base is required."],
    ["bad base", { canvas: { dark: { base: "#ffffff80" } } }, "Invalid theme canvas: canvas.dark.base must be an opaque #rrggbb colour."],
    ["blooms object", { canvas: { dark: { ...base, blooms: {} } } }, "Invalid theme canvas: canvas.dark.blooms must be a list of at most 4 blooms."],
    ["five blooms", { canvas: bloomCanvas(...Array(5).fill(radial)) }, "Invalid theme canvas: canvas.dark.blooms must be a list of at most 4 blooms."],
    ["nonobject bloom", { canvas: bloomCanvas(null) }, "Expected an object."],
    ["kind required", { canvas: bloomCanvas({ color: "#ff0000" }) }, "Invalid theme canvas: canvas.dark.blooms.0.kind is required."],
    ["unknown bloom key", { canvas: bloomCanvas({ ...radial, css: "radial-gradient(red,blue)" }) }, "Unknown theme canvas field: canvas.dark.blooms.0.css."],
    ["linear has x", { canvas: bloomCanvas({ ...linear, x: 5 }) }, "Unknown theme canvas field: canvas.dark.blooms.0.x."],
    ["radial missing y", { canvas: bloomCanvas({ ...radial, opacity: 101, y: undefined }) }, "Invalid theme canvas: canvas.dark.blooms.0.y is required."],
    ["nonobject glass", { canvas: glassCanvas([]) }, "Expected an object."],
    ["empty glass", { canvas: glassCanvas({}) }, "Invalid theme canvas: canvas.dark.glass must set at least one of header, left, right."],
    ["blur alone", { canvas: glassCanvas({ blur: 8 }) }, "Invalid theme canvas: canvas.dark.glass must set at least one of header, left, right."],
    ["unknown glass key", { canvas: glassCanvas({ tabs: "#161a2266" }) }, "Unknown theme canvas field: canvas.dark.glass.tabs."],
    ["nested shared", { canvas, shared: { canvas } }, "Theme canvas must be in the top-level canvas object."],
    ["nested dark", { canvas, dark: { canvas } }, "Theme canvas must be in the top-level canvas object."],
    ["nested light", { canvas, light: { canvas } }, "Theme canvas must be in the top-level canvas object."],
    ["nested hooks", { canvas, shared: { hooks: { canvas } } }, "Theme canvas must be in the top-level canvas object."],
  ])("refuses %s", (_label, change, message) => {
    expect(() => parse(change)).toThrow(new Error(message));
  });

  it.each(["conic", "image", false])("refuses kind %s before looking at other fields", (kind) => {
    expect(() => parse({ canvas: bloomCanvas({ ...radial, kind, css: "x" }) }))
      .toThrow(new Error('Invalid theme canvas: canvas.dark.blooms.0.kind must be "radial" or "linear".'));
  });

  it.each(["url(https://example.com/a.png)", "#fff", "var(--text)", "#11223380", "#112233;}", "#112233\n"])(
    "refuses bloom colour %s", (color) => {
      expect(() => parse({ canvas: bloomCanvas({ ...radial, color }) }))
        .toThrow(new Error("Invalid theme canvas: canvas.dark.blooms.0.color must be an opaque #rrggbb colour."));
    });

  it.each(["#161a2265", "#abc", "transparent", null])("refuses glass fill %s", (left) => {
    expect(() => parse({ canvas: glassCanvas({ left }) }))
      .toThrow(new Error("Invalid theme canvas: canvas.dark.glass.left must be #rrggbb or #rrggbbaa with alpha 66 to ff."));
  });

  const bounds = [
    [radial, "opacity", 5, 100, [50.5, "50", false, null]],
    [radial, "x", 0, 100, []],
    [radial, "y", 0, 100, []],
    [radial, "width", 10, 150, []],
    [radial, "height", 10, 150, []],
    [radial, "fade", 30, 100, []],
    [linear, "angle", 0, 359, []],
    [linear, "fade", 10, 100, []],
  ] as const;
  it.each(bounds.flatMap(([bloom, key, min, max, extras]) => [min - 1, max + 1, ...extras].map((value) => [bloom, key, value, min, max] as const)))(
    "refuses a %j bloom with %s set to %s", (bloom, key, value, min, max) => {
      expect(() => parse({ canvas: bloomCanvas({ ...bloom, [key]: value }) }))
        .toThrow(new Error(`Invalid theme canvas: canvas.dark.blooms.0.${key} must be an integer from ${min} to ${max}.`));
    });

  it.each([-1, 25, 1.5])("refuses blur %s", (blur) => {
    expect(() => parse({ canvas: glassCanvas({ header: "#161a2266", blur }) }))
      .toThrow(new Error("Invalid theme canvas: canvas.dark.glass.blur must be an integer from 0 to 24."));
  });

  it("refuses a duplicate key with an escaped spelling inside a bloom", () => {
    const input = JSON.stringify({ ...header, canvas: bloomCanvas(radial) }).replace('"opacity":90', '"opacity":90,"opacit\\u0079":60');
    expect(() => parseTheme(encode(input))).toThrow(new Error('Duplicate JSON key: "opacity".'));
  });

  it("reports the first unknown key in document order when another key is numeric", () => {
    const input = JSON.stringify({ ...header, canvas: bloomCanvas(radial) })
      .replace('"fade":70', '"fade":70,"first":0,"\\u0030":0');
    expect(() => parseTheme(encode(input))).toThrow(new Error("Unknown theme canvas field: canvas.dark.blooms.0.first."));
  });

  it.each([1, 2])("ignores canvas and preserves the schema-%i package otherwise", (schema) => {
    const older = schema === 2 ? { schema, effects: { pulse: "gentle" } } : { schema };
    const plain = parse(older);
    const withCanvas = parse({ ...older, canvas: { invalid: null } });
    expect(withCanvas).toEqual({ ...plain, rev: withCanvas.rev, warnings: ["Unknown theme field: canvas"] });
    expect(withCanvas.canvas).toBeUndefined();
    expect(contrastReport(withCanvas)).toEqual(contrastReport(plain));
  });

  it("validates optional schema-3 effects using the schema-2 rules", () => {
    expect(parse({ canvas, effects: { dark: { glow: "soft" } } }).effects).toEqual({ dark: { glow: "soft" } });
    expect(() => parse({ canvas, effects: {} })).toThrow("requires at least one effect");
    expect(() => parse({ canvas, dark: { effects: {} } })).toThrow("Theme effects must be in the top-level effects object.");
  });
});

describe("schema-4 workbench glass", () => {
  const panels = ["tabs", "main", "dialog"] as const;

  it.each(panels)("accepts %s independently and applies the existing fill bounds", (panel) => {
    const glass = { [panel]: "#12161F66" };
    expect(parse({ schema: 4, canvas: glassCanvas(glass) }).canvas?.dark?.glass).toEqual({ [panel]: "#12161f66" });
    expect(() => parse({ canvas: glassCanvas(glass) })).toThrow(`Unknown theme canvas field: canvas.dark.glass.${panel}.`);
    for (const fill of ["#12161f65", "url(example)"]) {
      expect(() => parse({ schema: 4, canvas: glassCanvas({ [panel]: fill }) }))
        .toThrow(`Invalid theme canvas: canvas.dark.glass.${panel} must be #rrggbb or #rrggbbaa with alpha 66 to ff.`);
    }
  });

  it.each(panels)("refuses %s when a bloom pushes it below the contrast floor", async (panel) => {
    const source = JSON.parse(workbenchExample);
    const { dark } = source.canvas;
    dark.glass = { [panel]: "#12161f99" };
    const importSource = () => inspectFile(new File([JSON.stringify(source)], "workbench-bloom.json"));
    expect(await importSource()).toMatchObject({ ok: true });
    dark.blooms.push({ ...linear, color: "#ffffff", opacity: 100 });
    const refused = await importSource();
    expect(refused).toMatchObject({ ok: false, details: expect.arrayContaining([
      expect.stringMatching(new RegExp(`^dark quiet / glass ${panel}: .* < 4\\.50$`)),
      expect.stringMatching(new RegExp(`^dark control-line / glass ${panel}: .* < 3\\.00$`)),
    ]) });
  });
});

describe("contrast over glass", () => {
  it("refuses Sunburst only on glass contrast and lists every failed pair", async () => {
    const theme = parseTheme(encode(sunburst));
    const report = contrastReport(theme);
    expect(report.exceptions).toEqual(contrastReport().exceptions);
    expect(report.failures).toEqual([
      "dark text / glass header: 3.23 < 4.50",
      "dark quiet / glass header: 1.57 < 4.50",
      "dark action / glass header: 2.04 < 4.50",
      "dark running / glass header: 1.92 < 4.50",
      "dark starting / glass header: 2.16 < 4.50",
      "dark failed / glass header: 1.50 < 4.50",
      "dark text / action 14% over glass header: 2.92 < 4.50",
      "dark quiet / action 14% over glass header: 1.42 < 4.50",
      "dark tool-claude / tool-claude 16% over glass header: 1.48 < 4.50",
      "dark tool-codex / tool-codex 16% over glass header: 1.81 < 4.50",
      "dark tool-antigravity / tool-antigravity 16% over glass header: 1.62 < 4.50",
      "dark quiet / quiet 16% over glass header: 1.46 < 4.50",
      "dark failed / failed 14% over glass header: 1.43 < 4.50",
      "dark running / running 13% over glass header: 1.78 < 4.50",
      "dark control-line / glass header: 1.00 < 3.00",
      "dark focus / glass header: 2.04 < 3.00",
      "dark running / glass header: 1.92 < 3.00",
      "dark starting / glass header: 2.16 < 3.00",
      "dark failed / glass header: 1.50 < 3.00",
      "dark exited / glass header: 1.22 < 3.00",
      "dark action / action 14% over glass header: 1.85 < 3.00",
    ]);
    expect(await inspectFile(new File([sunburst], "sunburst.json"))).toMatchObject({
      ok: false, message: expect.stringContaining('"Sunburst" is not readable enough: 21 text or indicator pairs'), details: report.failures,
    });
  });

  it("uses the existing opaque contrast report when no glass fill is supplied", () => {
    const { canvas: rawCanvas, ...theme } = JSON.parse(sunburst);
    const { glass: _glass, ...dark } = rawCanvas.dark;
    expect(contrastReport(parse({ ...theme, canvas: { dark } }))).toEqual(contrastReport(parse({ ...theme, schema: 1 })));
  });

  it("bounds channel values and luminance for random gradients and blur-like averages", () => {
    let seed = 0x8fd7f42d;
    const random = () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 2 ** 32;
    };
    const byte = () => Math.floor(random() * 256);
    const color = () => "#" + Array.from({ length: 3 }, () => byte().toString(16).padStart(2, "0")).join("");
    const rgb = (hex: string) => [1, 3, 5].map((offset) => parseInt(hex.slice(offset, offset + 2), 16) / 255);
    const composite = (front: number[], back: number[], coverage: number) =>
      back.map((channel, index) => channel + (front[index] - channel) * coverage);
    const luminance = (channels: readonly number[]) => channels.reduce((sum, channel, i) =>
      sum + [0.2126, 0.7152, 0.0722][i] * (channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4), 0);

    for (let i = 0; i < 2000; i++) {
      const canvas: SchemeCanvas = {
        base: color(),
        blooms: Array.from({ length: 1 + i % 4 }, () => ({ ...linear, kind: "linear", color: color(), opacity: 5 + Math.floor(random() * 96) })),
      };
      const fill = color();
      const alpha = 102 + Math.floor(random() * 154);
      const corners = canvasCorners(canvas);
      expect(corners).toHaveLength(2 ** canvas.blooms.length);
      const range = glassRange(corners, fill + alpha.toString(16));
      const lb = luminance(range.lo);
      const ub = luminance(range.hi);
      const sample = () => canvas.blooms.reduce((back, bloom) =>
        composite(rgb(bloom.color), back, random() * Math.round(bloom.opacity * 255 / 100) / 255), rgb(canvas.base));
      const samples = Array.from({ length: 20 }, sample);
      const weights = Array.from({ length: 8 }, random);
      const total = weights.reduce((sum, weight) => sum + weight, 0);
      const blurred = [0, 1, 2].map((c) => weights.reduce((sum, weight, index) => sum + samples[index][c] * weight / total, 0));
      for (const back of [...samples, blurred]) {
        const shown = composite(rgb(fill), back, alpha / 255);
        // Each assertion also reports the sampled value and its bound on a failure.
        for (const [channel, value] of shown.entries()) {
          if (value < range.lo[channel] - 1e-12 || value > range.hi[channel] + 1e-12) {
            throw new Error(`Channel ${channel} of ${shown} is outside ${range.lo} to ${range.hi}`);
          }
        }
        const actual = luminance(shown);
        if (actual < lb - 1e-12 || actual > ub + 1e-12) throw new Error(`Luminance ${actual} is outside ${lb} to ${ub}`);
      }
    }
  });
});

describe("canvas styles and fallback", () => {
  afterEach(() => writeThemeStyle());

  it("emits the golden layer order, hex opacities and only fixed CSS syntax", () => {
    const canvas = parseTheme(encode(example)).canvas!;
    const dark = canvasDeclarations(canvas.dark);
    const light = canvasDeclarations(canvas.light);
    expect(dark).toBe(
      "--theme-canvas-base:#07090d;--theme-canvas-image:" +
      "radial-gradient(48% 52% at 62% 92%,#0e6a6be6 0%,#0e6a6b00 70%)," +
      "radial-gradient(38% 44% at 86% 12%,#4b2c9ae6 0%,#4b2c9a00 72%)," +
      "radial-gradient(42% 46% at 14% 18%,#1d4fa8e6 0%,#1d4fa800 70%);" +
      "--theme-canvas-clear:transparent;--theme-glass-header:#161a22c0;--theme-glass-left:#12151ccc;--theme-glass-right:#161a22c0;--theme-glass-blur:blur(16px);",
    );
    expect(light).toBe(
      "--theme-canvas-base:#eef2f8;--theme-canvas-image:" +
      "linear-gradient(0deg,#9be6e099 0%,#9be6e000 45%)," +
      "radial-gradient(38% 44% at 86% 12%,#c7b5ffe6 0%,#c7b5ff00 72%)," +
      "radial-gradient(42% 46% at 14% 18%,#9cc2ffe6 0%,#9cc2ff00 70%);" +
      "--theme-canvas-clear:transparent;--theme-glass-header:#ffffffb8;--theme-glass-left:#fafbfdd1;--theme-glass-right:#ffffffb8;--theme-glass-blur:blur(16px);",
    );
    expect(dark + light).toMatch(/^[-a-z0-9#%(),. :;]+$/);
    expect(dark + light).not.toMatch(/\b(?:url|var)\(/);
  });

  it("generates no glass or blur for an omitted fill and no declarations for an absent scheme", () => {
    expect(canvasDeclarations(parse({ canvas }).canvas?.dark))
      .toBe("--theme-canvas-base:#07090d;--theme-canvas-image:none;--theme-canvas-clear:transparent;");
    expect(canvasDeclarations(parse({ canvas }).canvas?.light)).toBe("");
    expect(canvasDeclarations(parse({ canvas: glassCanvas({ left: "#161a2266", blur: 0 }) }).canvas?.dark))
      .not.toContain("--theme-glass-blur");
  });

  it("keeps canvas data out of the boot cache and clears the marker on opaque themes and reset", () => {
    const cache = { v: 1, base: themeCacheBase(), contract: contractVersion, id: "canvas-test", rev: "abcdef0123456789", inst: 1,
      shared: {}, dark: {}, light: {}, hooks: {}, fonts: [] } as const;
    const key = "canvas-test@abcdef0123456789.1";
    expect(() => readCache(JSON.stringify({ ...cache, canvas }), themeCacheBase(), key)).toThrow("Stale theme cache.");
    const validated = readCache(JSON.stringify(cache), themeCacheBase(), key);
    const parsed = parse({ canvas });
    const root = document.documentElement;
    writeThemeStyle(validated, undefined, undefined, parsed.canvas);
    expect(root.hasAttribute("data-theme-canvas")).toBe(true);
    expect(document.getElementById("agentop-theme")?.textContent).toContain("--theme-canvas-base:#07090d;");
    writeThemeStyle(validated);
    expect(root.hasAttribute("data-theme-canvas")).toBe(false);
    expect(document.getElementById("agentop-theme")?.textContent).toBe("");
    writeThemeStyle(validated, undefined, undefined, parsed.canvas);
    writeThemeStyle();
    expect(root.hasAttribute("data-theme-canvas")).toBe(false);
    expect(document.getElementById("agentop-theme")).toBeNull();
  });
});
