import { afterEach, describe, expect, it } from "vitest";
import { commitTheme, initializeThemeLayout, watchTerminal, type PreparedTheme } from "./apply";
import { contrastReport } from "./contrast";
import { contractVersion, themeCacheBase, type ThemeCache } from "./grammar";
import { parseTheme } from "./package";
import { readPanels } from "./panels";
import { writeThemeStyle } from "./stylesheet";

const header = { format: "agentop-theme", schema: 5, id: "panels-test", name: "Panels test" };
const canvas = { dark: { base: "#05070b" } };
const geometry = { margin: 12, gap: 12, radius: 20 };
const encode = (json: unknown) => new TextEncoder().encode(JSON.stringify(json));
const parse = (change: object) => parseTheme(encode({ ...header, canvas, panels: geometry, ...change }));
const panelsOf = (panels: unknown) => readPanels(panels);

describe("schema-5 panels grammar", () => {
  it.each(["margin", "gap", "radius"] as const)("accepts %s at its bounds and refuses just outside them", (key) => {
    const max = { margin: 24, gap: 32, radius: 24 }[key];
    const message = `Invalid theme panels: panels.${key} must be an integer from 0 to ${max}.`;
    expect(panelsOf({ ...geometry, [key]: 0 })[key]).toBe(0);
    expect(panelsOf({ ...geometry, [key]: max })[key]).toBe(max);
    for (const bad of [-1, max + 1, 12.5, "12px", "12", null, true]) {
      expect(() => panelsOf({ ...geometry, [key]: bad })).toThrow(message);
    }
  });

  it("refuses unknown keys at each level, missing keys and empty schemes", () => {
    expect(() => panelsOf({ ...geometry, blur: 1 })).toThrow("Unknown theme panels field: panels.blur.");
    expect(() => panelsOf({ ...geometry, dark: { rim: "#ffffff", glow: "#ffffff" } })).toThrow("Unknown theme panels field: panels.dark.glow.");
    for (const key of ["margin", "gap", "radius"]) {
      const { [key as keyof typeof geometry]: _, ...rest } = geometry;
      expect(() => panelsOf(rest)).toThrow(`Invalid theme panels: panels.${key} is required.`);
    }
    expect(() => panelsOf({ ...geometry, light: {} })).toThrow("Invalid theme panels: panels.light must set rim, shadow or both.");
    expect(() => panelsOf("panels")).toThrow("Expected an object.");
    expect(() => panelsOf({ ...geometry, dark: [] })).toThrow("Expected an object.");
  });

  it("normalizes rims of 6 and 8 digits and bounds the shadow alpha", () => {
    expect(panelsOf({ ...geometry, dark: { rim: "#FFFFFF" }, light: { rim: "#0F172A14", shadow: "#0f172a99" } })).toEqual({
      ...geometry, dark: { rim: "#ffffff" }, light: { rim: "#0f172a14", shadow: "#0f172a99" },
    });
    expect(() => panelsOf({ ...geometry, dark: { rim: "#fff" } })).toThrow("Invalid theme panels: panels.dark.rim must be #rrggbb or #rrggbbaa.");
    const shadow = "Invalid theme panels: panels.dark.shadow must be #rrggbbaa with alpha 00 to 99.";
    for (const bad of ["#0000009a", "#000000", "0 0 40px red;}body{display:none", 0x99]) {
      expect(() => panelsOf({ ...geometry, dark: { shadow: bad } })).toThrow(shadow);
    }
  });
});

describe("schema-5 packages", () => {
  it("requires panels and canvas, refuses nested panels and returns the parsed value", () => {
    expect(parse({}).panels).toEqual(geometry);
    expect(parse({}).warnings).toEqual([]);
    expect(() => parseTheme(encode({ ...header, canvas }))).toThrow("A schema-5 theme requires a panels object.");
    expect(() => parseTheme(encode({ ...header, panels: geometry }))).toThrow("A schema-5 theme requires a canvas object.");
    for (const scope of ["shared", "dark", "light"]) {
      expect(() => parse({ [scope]: { panels: geometry } })).toThrow("Theme panels must be in the top-level panels object.");
    }
    expect(() => parse({ shared: { hooks: { panels: geometry } } })).toThrow("Theme panels must be in the top-level panels object.");
  });

  it("accepts schema-4 workbench glass and ignores panels in schemas 1 to 4", () => {
    expect(parse({ canvas: { dark: { base: "#05070b", glass: { tabs: "#12161f99", dialog: "#12161f99" } } } }).canvas?.dark?.glass)
      .toEqual({ tabs: "#12161f99", dialog: "#12161f99" });
    for (const schema of [1, 2, 3, 4]) {
      const theme = parse({ schema, ...(schema === 2 && { effects: { pulse: "gentle" } }) });
      expect(theme.panels).toBeUndefined();
      expect(theme.warnings).toContain("Unknown theme field: panels");
    }
  });
});

const cache: ThemeCache = {
  v: 1, base: themeCacheBase(), contract: contractVersion, id: "panels-test", rev: "abcdef0123456789", inst: 1,
  shared: {}, dark: {}, light: {}, hooks: {}, fonts: [],
};

describe("panel styles", () => {
  afterEach(() => writeThemeStyle());

  it("sets the marker only for panels and writes only integers and hex values", () => {
    const root = document.documentElement;
    const theme = parse({ panels: { ...geometry, dark: { rim: "#ffffff1f", shadow: "#00000073" }, light: { rim: "#0f172a14" } } });
    writeThemeStyle(cache, undefined, undefined, theme.canvas, theme.panels);
    expect(root.hasAttribute("data-theme-panels")).toBe(true);
    const text = document.getElementById("agentop-theme")!.textContent!;
    expect(text).toContain("--theme-panel-margin-set:12px;--theme-panel-gap-set:12px;--theme-panel-radius-set:20px;");
    expect(text).toContain("--theme-panel-rim:#ffffff1f;--theme-panel-shadow:#00000073;");
    expect(text).toContain("--theme-panel-rim:#0f172a14;");
    expect(text).not.toContain("url(");
    const values = [...text.matchAll(/--theme-panel-[\w-]+:([^;]*);/g)].map((match) => match[1]);
    expect(values).toHaveLength(3 + 2 + 2 + 1 + 1);
    for (const value of values) expect(value).toMatch(/^(?:\d{1,2}px|#[0-9a-f]{6}(?:[0-9a-f]{2})?)$/);
    const schema4 = parse({ schema: 4 });
    writeThemeStyle(cache, undefined, undefined, schema4.canvas, schema4.panels);
    expect(root.hasAttribute("data-theme-panels")).toBe(false);
    expect(document.getElementById("agentop-theme")!.textContent).not.toContain("--theme-panel");
    writeThemeStyle(cache, undefined, undefined, theme.canvas, theme.panels);
    writeThemeStyle();
    expect(root.hasAttribute("data-theme-panels")).toBe(false);
  });
});

describe("panel contrast", () => {
  it("checks action over the canvas gap only when there is a gap or margin", () => {
    const light = { kind: "radial", color: "#f0f4ff", opacity: 100, x: 50, y: 50, width: 80, height: 80, fade: 100 };
    const bright = { dark: { base: "#05070b", blooms: [light] } };
    expect(contrastReport(parse({ canvas: bright })).failures).toEqual([expect.stringMatching(/^dark action \/ canvas gap: \d\.\d\d < 3\.00$/)]);
    expect(contrastReport(parse({ canvas: bright, panels: { margin: 0, gap: 0, radius: 20 } })).failures).toEqual([]);
    expect(contrastReport(parse({ canvas: bright, schema: 4 })).failures).toEqual([]);
    expect(contrastReport(parse({})).failures).toEqual([]);
  });
});

describe("panel geometry and terminal refits", () => {
  afterEach(() => commitTheme(undefined, "dark", false));

  it("refits once for a geometry change, never for rim or shadow alone", () => {
    initializeThemeLayout("dark", false);
    let fits = 0;
    const unwatch = watchTerminal({ suspend: () => () => {}, update() {}, fit: () => { fits++; }, release() {} });
    const prepared = (panels: object): PreparedTheme => {
      const theme = parse({ panels });
      return { cache, assets: { faces: [], fontFailed: false, imageFailed: false }, canvas: theme.canvas, panels: theme.panels };
    };
    commitTheme(prepared({ ...geometry, dark: { rim: "#ffffff1f" } }), "dark", false);
    expect(fits).toBe(1);
    commitTheme(prepared({ ...geometry, dark: { rim: "#0000001f", shadow: "#00000073" } }), "dark", false);
    expect(fits).toBe(1);
    commitTheme(prepared({ ...geometry, radius: 24 }), "dark", false);
    expect(fits).toBe(2);
    commitTheme(undefined, "dark", false);
    expect(fits).toBe(3);
    unwatch();
  });
});
