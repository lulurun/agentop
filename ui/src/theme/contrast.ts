import { canvasCorners, glassPanels, hexRgb, type RGB, type SchemeCanvas, type ThemeCanvas } from "./canvas";
import { defaultTheme } from "./default";
import { glowAlpha, type ThemeEffects } from "./effects";
import type { Overrides, Scheme, Tokens } from "./grammar";
import type { ThemePanels } from "./panels";

type Paint = string | readonly [fg: Paint, bg: Paint, coverage: number];
type Range = { lo: RGB; hi: RGB };
type Pair = { fg: Paint; bg: Paint; threshold: number; hook?: boolean; ansi?: number };

export const standardAnsi = [
  "#2e3436", "#cc0000", "#4e9a06", "#c4a000", "#3465a4", "#75507b", "#06989a", "#d3d7cf",
  "#555753", "#ef2929", "#8ae234", "#fce94f", "#729fcf", "#ad7fa8", "#34e2e2", "#eeeeec",
];
const surfaces = ["ink", "surface", "raised", "line", "term-bg"];
const statuses = ["running", "starting", "failed", "exited"];
const tint = ["action", "surface", .14] as const;
const chat = ["action", "surface", .16] as const;
const pairs: Pair[] = [];
const add = (fg: Paint, backgrounds: Paint[], threshold = 4.5) => {
  for (const bg of backgrounds) pairs.push({ fg, bg, threshold });
};

for (const fg of ["text", "quiet", "action"]) add(fg, surfaces);
for (const fg of statuses.slice(0, 3)) add(fg, ["ink", "surface", "raised", "term-bg"]);
add("starting", ["line"]);
add("action-ink", ["action", "starting", ["starting", "text", .85], ["action", "text", .85]]);
add("text", [tint, chat]);
add("quiet", [tint, chat]);
add("action", [chat]);
for (const fg of ["tool-claude", "tool-codex", "tool-antigravity", "quiet"]) {
  add(fg, ["surface", "raised", "term-bg"].map((bg) => [fg, bg, .16]));
}
for (const fg of ["text", "quiet", "action"]) {
  add(fg, ["ink", "surface", "raised", "term-bg", chat].map((bg) => ["starting", bg, .35]));
}
for (const fg of Object.keys(defaultTheme.dark).filter((token) => token.startsWith("syn-"))) add(fg, ["term-bg"]);
for (const status of ["running", "failed"]) {
  for (const fg of ["term-fg", "quiet", status]) add(fg, [[status, "term-bg", .16]]);
}
add(["quiet", "term-bg", .7], ["term-bg"]);
add("failed", [["failed", "surface", .14], ["failed", "ink", .14]]);
add("running", [["running", "surface", .13]]);
add("text", [["starting", "term-bg", .18], ["starting", "surface", .18]]);
for (const fg of ["text", "starting", "quiet"]) add(fg, [["starting", "term-bg", .11]]);
add("term-fg", ["term-bg", "term-selection", "search-match", "search-active"]);
add("term-cursor", ["term-bg"], 3);
add("highlight-fg", ["highlight-bg"]);
add("highlight-active-fg", ["highlight-active-bg"]);
add("control-line", surfaces, 3);
add("quiet", surfaces, 3);
add("starting", ["surface", "line"], 3);
add("failed", ["raised"], 3);
add("focus", surfaces, 3);
add(["focus", "control-line", .70], ["term-bg"], 3);
add(["action", "control-line", .55], ["term-bg"], 3);
for (const fg of statuses) add(fg, ["surface", "raised", "term-bg", "line"], 3);
add("action", ["term-bg", "surface", tint, "raised", "ink"], 3);
add("search-match-ruler", ["term-bg"], 3);
add("search-active-ruler", ["term-bg"], 3);
standardAnsi.forEach((fg, ansi) => pairs.push({ fg, bg: "term-bg", threshold: 4.5, ansi }));

export const contrastExemptions = ["decorative separators", "disabled controls", "backdrops", "shadows"];

function hookPairs(theme?: Overrides): Pair[] {
  const selection = theme?.hooks["selection-style"];
  const tab = theme?.hooks["tab-style"];
  const result: Pair[] = [];
  if (selection === "fill" || tab === "pill") {
    result.push({ fg: "text", bg: tint, threshold: 4.5, hook: true });
    for (const fg of statuses) result.push({ fg, bg: tint, threshold: 3, hook: true });
  }
  if (selection === "fill") result.push({ fg: "text", bg: ["starting", "surface", .35], threshold: 4.5, hook: true });
  if (selection === "outline" || tab === "underline") result.push({ fg: "action", bg: "surface", threshold: 3, hook: true });
  return result;
}

function mix(fg: RGB, bg: RGB, coverage: number): RGB {
  return fg.map((value, i) => value * coverage + bg[i] * (1 - coverage)) as unknown as RGB;
}

function resolve(paint: Paint, tokens: Tokens): RGB {
  if (typeof paint !== "string") return mix(resolve(paint[0], tokens), resolve(paint[1], tokens), paint[2]);
  const value = tokens[paint] ?? paint;
  const alias = /^var\(--([\w-]+)\)$/.exec(value);
  if (alias) return resolve(alias[1], tokens);
  const rgba = /^rgba\((\d+), (\d+), (\d+), ([\d.]+)\)$/.exec(value);
  const rgb: RGB = rgba
    ? [Number(rgba[1]) / 255, Number(rgba[2]) / 255, Number(rgba[3]) / 255]
    : hexRgb(value);
  if (paint === "term-selection") {
    const alpha = rgba ? Number(rgba[4]) : value.length === 9 ? parseInt(value.slice(7), 16) / 255 : 1;
    return mix(rgb, resolve("term-bg", tokens), alpha);
  }
  return rgb;
}

function luminance(rgb: RGB): number {
  return rgb.reduce((sum, value, index) =>
    sum + [0.2126, 0.7152, 0.0722][index] * (value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4), 0);
}

function ratio(fg: RGB, bg: RGB): number {
  const a = luminance(fg);
  const b = luminance(bg);
  return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
}

function haloContrast(ink: RGB, background: RGB, halo: RGB, coverage: number): number {
  const blended = mix(halo, background, coverage);
  // Each displayed channel lies in its endpoint range, even when luminance has an interior extremum.
  const low = luminance(background.map((value, i) => Math.min(value, blended[i])) as unknown as RGB);
  const high = luminance(background.map((value, i) => Math.max(value, blended[i])) as unknown as RGB);
  const fg = luminance(ink);
  return fg > high ? (fg + .05) / (high + .05) : fg < low ? (low + .05) / (fg + .05) : 1;
}

function checkEffects(effects: ThemeEffects, scheme: Scheme, tokens: Tokens, failures: string[]) {
  const glow = effects[scheme]?.glow;
  if (glow) {
    const halo = resolve("focus", tokens);
    for (const background of ["ink", "surface", "line"]) {
      for (const [ink, floor] of [["text", 4.5], ["quiet", 3]] as const) {
        const actual = haloContrast(resolve(ink, tokens), resolve(background, tokens), halo, glowAlpha[glow]);
        if (actual + 1e-12 < floor) {
          failures.push(`${scheme} ${ink} / ${background} with ${glow} focus glow: ${actual.toFixed(2)} < ${floor.toFixed(2)}`);
        }
      }
    }
  }
  // The pulse varies only an isolated halo. Its opaque dot stays on the composer's solid base.
  if (effects.pulse) {
    const actual = ratio(resolve("action", tokens), resolve("term-bg", tokens));
    if (actual + 1e-12 < 3) failures.push(`${scheme} busy dot / term-bg: ${actual.toFixed(2)} < 3.00`);
  }
}

const glass = "glass";
const glassTint = ["action", glass, .14] as const;
const glassText = ["text", "quiet", "action", ...statuses.slice(0, 3)]
  .map((fg) => ({ fg, bg: glass, threshold: 4.5 }));
const glassControls = ["control-line", "focus", ...statuses]
  .map((fg) => ({ fg, bg: glass, threshold: 3 }));
const glassError: Pair = { fg: "failed", bg: ["failed", glass, .14], threshold: 4.5 };
const glassPairs: Pair[] = [
  ...glassText,
  ...["text", "quiet"].map((fg) => ({ fg, bg: glassTint, threshold: 4.5 })),
  ...["tool-claude", "tool-codex", "tool-antigravity", "quiet"].map((fg) => ({ fg, bg: [fg, glass, .16] as const, threshold: 4.5 })),
  glassError,
  { fg: "running", bg: ["running", glass, .13], threshold: 4.5 },
  ...glassControls,
  { fg: "action", bg: glassTint, threshold: 3 },
];
const workbenchPairs: Partial<Record<typeof glassPanels[number], Pair[]>> = {
  tabs: [
    ...["text", "quiet"].map((fg) => ({ fg, bg: glass, threshold: 4.5 })),
    ...glassControls,
    { fg: "action", bg: glass, threshold: 3 },
  ],
  main: [
    ...glassText, ...glassControls, glassError,
    { fg: "term-fg", bg: glass, threshold: 4.5 },
    ...["text", "quiet", "action"].map((fg) => ({ fg, bg: ["starting", glass, .35] as const, threshold: 4.5 })),
    ...["running", "failed"].flatMap((status) => ["term-fg", "quiet", status].map((fg) => ({
      fg, bg: [status, glass, .16] as const, threshold: 4.5,
    }))),
  ],
  dialog: [...glassText, ...glassControls, glassError],
};

export function glassRange(corners: readonly RGB[], fill: string): Range {
  const rgb = hexRgb(fill);
  const alpha = fill.length === 9 ? parseInt(fill.slice(7), 16) / 255 : 1;
  const shown = corners.map((corner) => mix(rgb, corner, alpha));
  return {
    lo: [0, 1, 2].map((i) => Math.min(...shown.map((color) => color[i]))) as unknown as RGB,
    hi: [0, 1, 2].map((i) => Math.max(...shown.map((color) => color[i]))) as unknown as RGB,
  };
}

function resolveRange(paint: Paint, tokens: Tokens, panel: Range): Range {
  if (paint === glass) return panel;
  if (typeof paint === "string") {
    const rgb = resolve(paint, tokens);
    return { lo: rgb, hi: rgb };
  }
  const [front, back, coverage] = paint;
  const fg = resolveRange(front, tokens, panel);
  const bg = resolveRange(back, tokens, panel);
  return { lo: mix(fg.lo, bg.lo, coverage), hi: mix(fg.hi, bg.hi, coverage) };
}

function rangeContrast(fg: Range, bg: Range): number {
  const fl = luminance(fg.lo);
  const fh = luminance(fg.hi);
  const bl = luminance(bg.lo);
  const bh = luminance(bg.hi);
  if (fl > bh) return (fl + .05) / (bh + .05);
  if (fh < bl) return (bl + .05) / (fh + .05);
  return 1;
}

function describe(paint: Paint, panel?: string): string {
  if (typeof paint === "string") return panel && paint === glass ? `glass ${panel}` : paint;
  return `${describe(paint[0], panel)} ${Math.round(paint[2] * 100)}% over ${describe(paint[1], panel)}`;
}

function checkGlass(scheme: Scheme, tokens: Tokens, canvas: SchemeCanvas, failures: string[]) {
  const corners = canvasCorners(canvas);
  for (const panel of glassPanels) {
    const fill = canvas.glass?.[panel];
    if (!fill) continue;
    const range = glassRange(corners, fill);
    for (const { fg, bg, threshold } of workbenchPairs[panel] ?? glassPairs) {
      const actual = rangeContrast(resolveRange(fg, tokens, range), resolveRange(bg, tokens, range));
      if (actual + 1e-12 < threshold) {
        failures.push(`${scheme} ${describe(fg, panel)} / ${describe(bg, panel)}: ${actual.toFixed(2)} < ${threshold.toFixed(2)}`);
      }
    }
  }
}

// The splitter highlight and focus line are drawn in the gaps, over the bare canvas.
function checkGap(scheme: Scheme, tokens: Tokens, canvas: SchemeCanvas, failures: string[]) {
  const corners = canvasCorners(canvas);
  const range: Range = {
    lo: [0, 1, 2].map((i) => Math.min(...corners.map((color) => color[i]))) as unknown as RGB,
    hi: [0, 1, 2].map((i) => Math.max(...corners.map((color) => color[i]))) as unknown as RGB,
  };
  const action = resolve("action", tokens);
  const actual = rangeContrast({ lo: action, hi: action }, range);
  if (actual + 1e-12 < 3) failures.push(`${scheme} action / canvas gap: ${actual.toFixed(2)} < 3.00`);
}

export function contrastReport(theme?: Overrides & { effects?: ThemeEffects; canvas?: ThemeCanvas; panels?: ThemePanels }) {
  const failures: string[] = [];
  const exceptions: string[] = [];
  const ansi: string[] = [];
  for (const scheme of ["dark", "light"] as const satisfies Scheme[]) {
    const base = { ...defaultTheme.shared, ...defaultTheme[scheme] };
    const effective: Tokens = { ...base, ...theme?.shared, ...theme?.[scheme] };
    for (const pair of [...pairs, ...hookPairs(theme)]) {
      const baseFg = resolve(pair.fg, base);
      const baseBg = resolve(pair.bg, base);
      const override = pair.ansi === undefined ? undefined : effective[`ansi-${pair.ansi}`];
      const fg = resolve(override ?? pair.fg, effective);
      const bg = resolve(pair.bg, effective);
      const actual = ratio(fg, bg);
      const changed = pair.hook || fg.some((value, i) => value !== baseFg[i] || bg[i] !== baseBg[i]);
      const label = `${scheme} ${pair.ansi === undefined ? describe(pair.fg) : `ansi-${pair.ansi}`} / ${describe(pair.bg)}`;
      if (pair.ansi !== undefined && !override) {
        ansi.push(`${label}: ${actual.toFixed(2)} (xterm standard)`);
        continue;
      }
      const floor = pair.hook || pair.threshold === 3 ? pair.threshold : Math.min(pair.threshold, ratio(baseFg, baseBg));
      if ((changed || override !== undefined) && actual + 1e-12 < floor) {
        failures.push(`${label}: ${actual.toFixed(2)} < ${floor.toFixed(2)}`);
      } else if (actual < pair.threshold) {
        exceptions.push(`${label}: ${actual.toFixed(2)}`);
      }
    }
    if (theme?.effects) checkEffects(theme.effects, scheme, effective, failures);
    const canvas = theme?.canvas?.[scheme];
    if (canvas?.glass) checkGlass(scheme, effective, canvas, failures);
    if (canvas && theme?.panels && (theme.panels.margin > 0 || theme.panels.gap > 0)) checkGap(scheme, effective, canvas, failures);
  }
  return { failures, exceptions, ansi, exempt: contrastExemptions };
}
