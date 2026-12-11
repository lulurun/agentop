// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { defaultTheme, defaultThemeCss, defaultThemeFingerprint, fnv1a64 } from "./default";

const { readFileSync } = await vi.importActual<{ readFileSync(path: URL, encoding: "utf8"): string }>("node:fs");
const css = readFileSync(new URL("../styles.css", import.meta.url), "utf8");

const properties = (block: string) => Object.fromEntries(
  [...block.matchAll(/^\s*--([\w-]+): ([^;]+);$/gm)].map(([, key, value]) => [key, value]),
);

describe("built-in Default", () => {
  it("generates every root token and alias in both scheme paths", () => {
    const generated = css.slice(0, css.indexOf("/* End Default theme. */") + "/* End Default theme. */".length);
    expect(generated).toBe(defaultThemeCss());
    const [dark, systemLight, explicitLight] = [...generated.matchAll(/:root[^\n]*\{([^}]+)\}/g)]
      .map(([, body]) => properties(body));
    expect(dark).toEqual({ ...defaultTheme.shared, ...defaultTheme.dark });
    expect(systemLight).toEqual(defaultTheme.light);
    expect(explicitLight).toEqual(defaultTheme.light);
    expect(Object.keys(defaultTheme.dark).sort()).toEqual(Object.keys(defaultTheme.light).sort());
    expect(dark).toMatchObject({ "control-line": "var(--line)", focus: "var(--action)", "term-cursor": "var(--term-fg)" });
  });

  it("uses each generated property in CSS or in a terminal or highlight reader", async () => {
    const readers = (await import("../terminal/TerminalView.tsx?raw")).default
      + (await import("../search/PaneSearch.tsx?raw")).default;
    for (const key of Object.keys({ ...defaultTheme.dark, ...defaultTheme.shared })) {
      expect(css.includes(`var(--${key})`) || readers.includes(`"${key}"`) || readers.includes(`var(--${key})`), key).toBe(true);
    }
  });

  it("fingerprints canonical bytes with unsigned FNV-1a 64", () => {
    const bytes = new TextEncoder();
    expect(fnv1a64(bytes.encode(""))).toBe("cbf29ce484222325");
    expect(fnv1a64(bytes.encode("foobar"))).toBe("85944171f73967e8");
    expect(defaultThemeFingerprint()).toBe("70e1eca60bd85be0");
  });
});
