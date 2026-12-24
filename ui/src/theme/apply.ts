import { resolvedScheme } from "./activation";
import { defaultTheme } from "./default";
import type { ThemeAssets } from "./assets";
import type { ThemeCanvas } from "./canvas";
import type { ThemeEffects } from "./effects";
import type { ThemePanels } from "./panels";
import type { ThemeCache } from "./grammar";
import type { Settings } from "../settings";
import { writeAppearance, writeThemeColor, writeThemeStyle } from "./stylesheet";

export type PreparedTheme = { cache: ThemeCache; assets: ThemeAssets; effects?: ThemeEffects; canvas?: ThemeCanvas; panels?: ThemePanels };
export type TerminalParticipant = {
  suspend(): () => void;
  update(geometryChanged: boolean): void;
  fit(): void;
  release(): void;
};
const terminals = new Set<TerminalParticipant>();
const composers = new Set<() => void>();
const committed = new Set<() => void>();
let generation = 0;
let shown: PreparedTheme | undefined;
let geometry = "";

export function currentTheme() { return shown; }

export function watchTerminal(terminal: TerminalParticipant) {
  terminals.add(terminal);
  return () => { terminals.delete(terminal); };
}

export function watchThemeCommit(listener: () => void) {
  committed.add(listener);
  return () => { committed.delete(listener); };
}

export function watchComposer(measure: () => void) {
  composers.add(measure);
  return () => { composers.delete(measure); };
}

function layoutFingerprint(theme: PreparedTheme | undefined, appearance: Settings["theme"], prefersLight: boolean): string {
  const scheme = resolvedScheme(appearance, prefersLight);
  const tokens = { ...defaultTheme.shared, ...theme?.cache.shared, ...theme?.cache[scheme] };
  return JSON.stringify([
    tokens["font-size-base"], tokens["weight-strong"], tokens["border-width"],
    theme?.cache.hooks["heading-case"] ?? "none", theme?.assets.faces.map(({ face }) => face.family).join(",") ?? "",
    ...(theme?.panels ? [theme.panels.margin, theme.panels.gap, theme.panels.radius] : []),
  ]);
}

export function initializeThemeLayout(appearance: Settings["theme"], prefersLight: boolean) {
  geometry = layoutFingerprint(undefined, appearance, prefersLight);
}

function setStyle(theme: PreparedTheme | undefined, appearance: Settings["theme"]) {
  if (theme) {
    for (const { face } of theme.assets.faces) document.fonts.add(face);
  }
  writeAppearance(appearance);
  writeThemeStyle(theme && { ...theme.cache, fonts: [...new Set(theme.assets.faces.map(({ role }) => role))] }, theme?.assets.image, theme?.effects, theme?.canvas, theme?.panels);
}

export function commitTheme(theme: PreparedTheme | undefined, appearance: Settings["theme"], prefersLight: boolean) {
  const id = ++generation;
  const previous = shown;
  const nextGeometry = layoutFingerprint(theme, appearance, prefersLight);
  const geometryChanged = geometry !== "" && geometry !== nextGeometry;
  const held: { terminal: TerminalParticipant; restoreSize: () => void }[] = [];
  try {
    for (const terminal of terminals) held.push({ terminal, restoreSize: terminal.suspend() });
    setStyle(theme, appearance);
    if (id !== generation) return;
    for (const { terminal } of held) terminal.update(geometryChanged);
    if (geometryChanged) {
      for (const measure of composers) measure();
      for (const { terminal } of held) terminal.fit();
    }
    writeThemeColor(defaultTheme[resolvedScheme(appearance, prefersLight)].ink);
    shown = theme;
    geometry = nextGeometry;
  } catch (error) {
    // Restore while sends are still held so a partial fit cannot send intermediate dimensions.
    const restore = (operation: () => void) => {
      try { operation(); } catch { /* One participant must not prevent recovery of the others. */ }
    };
    const defaultGeometry = layoutFingerprint(undefined, appearance, prefersLight);
    // Refitting equivalent Default geometry would let a failed preview resize tmux.
    const keepSize = geometry === defaultGeometry;
    const geometryAffected = geometryChanged || !keepSize;
    restore(() => setStyle(undefined, appearance));
    shown = undefined;
    geometry = defaultGeometry;
    for (const { terminal } of held) restore(() => terminal.update(geometryAffected));
    if (geometryAffected) {
      for (const measure of composers) restore(measure);
      for (const { terminal, restoreSize } of held) {
        restore(keepSize ? restoreSize : () => terminal.fit());
      }
    }
    restore(() => writeThemeColor(defaultTheme[resolvedScheme(appearance, prefersLight)].ink));
    throw error;
  } finally {
    for (const { terminal } of held) terminal.release();
    for (const listener of committed) listener();
    for (const old of [previous, theme]) {
      if (old && old !== shown) for (const { face } of old.assets.faces) document.fonts.delete(face);
    }
  }
}
