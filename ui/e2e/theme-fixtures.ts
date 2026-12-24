import { readFileSync } from "node:fs";
import type { Plugin } from "vite";
import type { ThemeRuntime } from "../src/theme/runtime";
import type { ThemeStorage } from "../src/theme/storage";
import type { ThemeCanvas } from "../src/theme/canvas";

export const palette = {
  format: "agentop-theme", schema: 1, id: "e2e-palette-only", name: "E2E palette only",
  shared: { "highlight-active-bg": "#fff28c", "search-active": "#fff28c" },
  dark: { "term-selection": "#9db2ff33", "ansi-0": "#5a6270" },
  light: { "term-selection": "#3d55c41a" },
};

export const expressive = {
  format: "agentop-theme", schema: 1, id: "e2e-expressive", name: "E2E expressive",
  shared: {
    "font-size-base": "15px", "weight-strong": "500", "border-width": "2px",
    "radius-sm": "0px", "radius-md": "12px", "radius-xl": "0px", "radius-pill": "18px",
    "shadow-dialog": "0px 12px 36px #00000055", "shadow-menu": "0px 6px 12px #00000088",
    hooks: { "selection-style": "fill", "tab-style": "pill", "panel-divider": "gap", "heading-case": "small-caps", motion: "lively" },
  },
};

export const outlined = {
  format: "agentop-theme", schema: 1, id: "e2e-outline", name: "E2E outline",
  shared: {
    "font-size-base": "13px", "radius-md": "0px", "shadow-card": "0px 3px 9px #00000060",
    hooks: { "selection-style": "outline", "tab-style": "underline", "panel-divider": "none", "heading-case": "uppercase", motion: "none" },
  },
};

export const effectBase = {
  format: "agentop-theme", schema: 1, id: "e2e-effect-base", name: "E2E accents",
  shared: { hooks: { "tab-style": "underline" } },
  dark: { quiet: "#a7b4c2" },
};

export const effectTheme = {
  ...effectBase, schema: 2, id: "e2e-effects",
  effects: {
    pulse: "gentle",
    dark: { glow: "bright", tabAccent: ["#7aa2ff", "#c084fc"] },
    light: { glow: "soft", tabAccent: ["#4f46e5", "#9333ea"] },
  },
};

export function glassTheme() {
  const guide = readFileSync(new URL("../../docs/0_10_01_ui-themes.md", import.meta.url), "utf8");
  const example = [...guide.matchAll(/^```json theme-valid\n([\s\S]*?)^```$/gm)].find(([, body]) => body.includes('"glass-bloom"'));
  if (!example) throw new Error("Glass bloom example is missing from the theme guide.");
  return JSON.parse(example[1]) as {
    format: string; schema: number; id: string; name: string; canvas: ThemeCanvas;
    shared: Record<string, unknown>; dark: Record<string, string>; light: Record<string, string>;
  };
}

export function fontTheme() {
  const font = (file: string) => readFileSync(new URL(`../node_modules/@fontsource/${file}`, import.meta.url)).toString("base64");
  return {
    ...expressive, id: "e2e-package-fonts", name: "E2E package fonts",
    fonts: {
      ui: [{ weight: 400, data: font("jetbrains-mono/files/jetbrains-mono-latin-400-normal.woff2") }],
      code: [
        { weight: 400, data: font("ibm-plex-sans/files/ibm-plex-sans-latin-400-normal.woff2") },
        { weight: 700, data: font("jetbrains-mono/files/jetbrains-mono-latin-700-normal.woff2") },
      ],
    },
  };
}

declare global {
  interface Window {
    __themeFixture: ThemeRuntime;
    __themeFixtureStorage: ThemeStorage;
    __themeFixtureDatabase: ThemeStorage;
    __themeFixtureTerminal?: { options: { fontSize: number; fontFamily: string; theme: { background?: string } }; cols: number; rows: number; element?: HTMLElement; resize(cols: number, rows: number): void; clearTextureAtlas(): void }[];
    __themeFixtureRelease?: () => void;
    __themeFixtureConfirmation?: Promise<void>;
    __themeFixtureSent?: number;
  }
}

export function fixtureRuntime(): Plugin {
  return {
    name: "e2e-theme-fixture-runtime",
    enforce: "pre",
    transform(source, id) {
      if (id.endsWith("/src/terminal/TerminalView.tsx")) {
        const assignment = "      macOptionClickForcesSelection: true,\n    });";
        if (!source.includes(assignment)) throw new Error("Terminal fixture insertion point is missing.");
        return source.replace(assignment, assignment + "\n    (window.__themeFixtureTerminal ??= []).push(this.terminal);");
      }
      if (!id.endsWith("/src/main.tsx")) return;
      return source + `
import { themeRuntime as fixtureRuntime } from "./theme/runtime";
import { ThemeStorage as FixtureStorage } from "./theme/storage";
window.__themeFixture = fixtureRuntime;
window.__themeFixtureStorage = FixtureStorage.prototype;
window.__themeFixtureDatabase = new FixtureStorage();`;
    },
  };
}
