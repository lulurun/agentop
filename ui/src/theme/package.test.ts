import { describe, expect, it, vi } from "vitest";
import { contrastReport, standardAnsi } from "./contrast";
import { defaultThemeFingerprint } from "./default";
import { readCache } from "./grammar";
import { maxPackageBytes, parseTheme, readThemeFile } from "./package";
import { writeThemeStyle } from "./stylesheet";

const packageHeader = { format: "agentop-theme", schema: 1, id: "test-theme", name: "Test theme" };
const encode = (json: unknown) => new TextEncoder().encode(JSON.stringify(json));
const parse = (overrides: object) => parseTheme(encode({ ...packageHeader, ...overrides }));

describe("E15 theme package validation", () => {
  it("normalizes known values, warns about unknown names and leaves inherited values absent", () => {
    const theme = parse({
      shared: { "search-active-ruler": "#FFDF89", unrecognized: "url(evil)", hooks: { "tab-style": "pill", unused: "x" } },
      light: { "radius-pill": "999px", "shadow-card": "-24px 24px 48px #000000AF" },
      ignored: {},
    });
    expect(theme.shared).toEqual({ "search-active-ruler": "#ffdf89" });
    expect(theme.dark).toEqual({});
    expect(theme.light).toEqual({ "radius-pill": "999px", "shadow-card": "-24px 24px 48px #000000af" });
    expect(theme.warnings).toEqual([
      "Unknown theme field: ignored", "Unknown theme value: shared.unrecognized", "Unknown theme value: shared.hooks.unused",
    ]);
  });

  it.each([
    ["CSS injection", { shared: { text: '#ffffff;}body{display:none' } }],
    ["newline after opaque color", { shared: { text: "#ffffff\n" } }],
    ["script URL", { shared: { "shadow-card": "0px 0px 0px url(javascript:x)" } }],
    ["shadow offset out of range", { shared: { "shadow-card": "-24.01px 0px 0px #aabbcc" } }],
    ["shape out of range", { shared: { "radius-md": "16.01px" } }],
    ["invalid opacity", { shared: { text: "#aabbccdd" } }],
    ["numeric stricture", { shared: { "font-size-base": 14 } }],
    ["unitless zero", { shared: { "radius-sm": "0" } }],
    ["token layer", { dark: { hooks: {} } }],
    ["enum injection", { shared: { hooks: { motion: "none\" onload=\"" } } }],
    ["reserved ID", { id: "default" }],
    ["ID trailing newline", { id: "allowed\n" }],
    ["ID too long", { id: "a".repeat(65) }],
    ["name control code", { name: "x\u0000y" }],
    ["future schema", { schema: 2 }],
    ["duplicate face", { fonts: { ui: [{ weight: 400, data: "d09GMg==" }, { weight: 400, data: "d09GMg==" }] } }],
    ["font lacks regular face", { fonts: { code: [{ weight: 700, data: "d09GMg==" }] } }],
    ["font magic", { fonts: { code: [{ weight: 400, data: "AAAAAAAA" }] } }],
    ["image URL", { images: { backdrop: "https://example.com/background.png" } }],
    ["image magic and type", { images: { backdrop: "data:image/png;base64,d09GMg==" } }],
  ])("rejects %s", (_label, change) => expect(() => parse(change)).toThrow());

  it("rejects decoded duplicate keys anywhere before discarding unknown fields", () => {
    const json = JSON.stringify(packageHeader).slice(0, -1);
    expect(() => parseTheme(new TextEncoder().encode(json + ',"ignored":[{"name":1,"\\u006eame":2}]}'))).toThrow("Duplicate");
    expect(() => parseTheme(new TextEncoder().encode(json + ',"id":"duplicate"}'))).toThrow("Duplicate");
  });

  it("checks the file size before reading and the image dimensions before decoding", async () => {
    const arrayBuffer = vi.fn();
    await expect(readThemeFile({ size: maxPackageBytes + 1, arrayBuffer } as unknown as File)).rejects.toThrow("6 MiB");
    expect(arrayBuffer).not.toHaveBeenCalled();
    const header = "\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + "\x00\x00\x10\x01".repeat(2) + "\x00".repeat(9);
    expect(() => parse({ images: { backdrop: "data:image/png;base64," + btoa(header) } })).toThrow("dimension");
  });
});

describe("TH5 stylesheet and C9 contrast", () => {
  it("generates an override-only stylesheet scoped to the chosen scheme", () => {
    const base = defaultThemeFingerprint();
    const cache = {
      v: 1, id: "test-theme", rev: "1234567890abcdef", inst: 8, base, contract: 1,
      shared: { "radius-md": "1px" }, dark: { "radius-sm": "2px" }, light: { "radius-lg": "3px" }, hooks: {}, fonts: [],
    };
    const key = "test-theme@1234567890abcdef.8";
    writeThemeStyle(readCache(JSON.stringify(cache), base, key));
    const css = document.querySelector("#agentop-theme")?.textContent;
    expect(css).toContain(":root:root:root{--radius-md:1px;}");
    expect(css).toContain('@media not all and (prefers-color-scheme: light){:root:root:root:not([data-theme="light"]){--radius-sm:2px;}}');
    expect(css).toContain('@media (prefers-color-scheme: light){:root:root:root:not([data-theme="dark"]){--radius-lg:3px;}}');
    expect(css).not.toContain("--ink");
    writeThemeStyle();
    expect(document.querySelector("#agentop-theme")).toBeNull();
  });

  it("checks inherited and composited pairs in both schemes and lists exemptions", () => {
    const report = contrastReport();
    expect(report).toMatchSnapshot();
    expect(report.failures).toEqual([]);
    expect(report.exceptions).toContain("dark term-fg / search-active: 1.00");
    expect(report.exceptions).toContain("light quiet 70% over term-bg / term-bg: 2.98");
    expect(report.ansi).toHaveLength(2 * standardAnsi.length);
    expect(report.exempt).toEqual(["decorative separators", "disabled controls", "backdrops", "shadows"]);
    expect(contrastReport(parse({ shared: { "radius-sm": "2px", hooks: { "selection-style": "fill", "tab-style": "pill" } } })).failures).toEqual([]);
    expect(contrastReport(parse({ dark: { ink: "#181b22" } })).failures).toEqual([
      "dark quiet / starting 35% over ink: 2.93 < 2.95",
      "dark action / starting 35% over ink: 3.81 < 3.83",
      "dark control-line / ink: 1.49 < 3.00",
    ]);
    expect(contrastReport(parse({ dark: { "ansi-4": "#12161c" } })).failures).toEqual([expect.stringMatching(/^dark ansi-4 .*: 1\.00 < /)]);
  });
});
