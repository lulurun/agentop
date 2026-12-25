/** Preferences for this browser or app. They belong to the viewer, not to a service. */
export interface Settings {
  theme: "system" | "light" | "dark";
  /** "auto" uses WebGL where it works. "dom" is slower but works everywhere. */
  renderer: "auto" | "dom";
  fontSize: number;
  /** The physical key that opens the command palette with Ctrl+Shift, or "none". */
  paletteKey: PaletteKey;
}

/** Keys no other part of the app, nor a terminal, uses (docs/0_10_ui.md, Command palette). The first is the default. */
export const PALETTE_KEYS = ["KeyO", "KeyP", "none"] as const;
export type PaletteKey = (typeof PALETTE_KEYS)[number];

const THEME_KEY = "agentop.theme";
const RENDERER_KEY = "agentop.renderer";
const FONT_SIZE_KEY = "agentop.fontSize";
const PALETTE_KEY_KEY = "agentop.paletteKey";

export const FONT_SIZES = { min: 10, max: 22, default: 13 };

function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function loadSettings(): Settings {
  const theme = read(THEME_KEY);
  const fontSize = Number(read(FONT_SIZE_KEY));
  return {
    theme: theme === "light" || theme === "dark" ? theme : "system",
    renderer: read(RENDERER_KEY) === "dom" ? "dom" : "auto",
    fontSize: fontSize >= FONT_SIZES.min && fontSize <= FONT_SIZES.max ? fontSize : FONT_SIZES.default,
    paletteKey: PALETTE_KEYS.find((key) => key === read(PALETTE_KEY_KEY)) ?? PALETTE_KEYS[0],
  };
}

export function saveSettings(settings: Settings) {
  try {
    localStorage.setItem(THEME_KEY, settings.theme);
    localStorage.setItem(RENDERER_KEY, settings.renderer);
    localStorage.setItem(FONT_SIZE_KEY, String(settings.fontSize));
    localStorage.setItem(PALETTE_KEY_KEY, settings.paletteKey);
    return true;
  } catch {
    return false;
  }
}
