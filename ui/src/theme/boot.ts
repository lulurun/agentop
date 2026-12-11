import { installResetChord, keys, resetEvent, resetStorage, resolvedScheme, safeMode } from "./activation";
import { readCache, type ThemeCache } from "./grammar";
import { schemeQuery, writeAppearance, writeThemeColor, writeThemeStyle } from "./stylesheet";

const state: NonNullable<Window["__themeBoot"]> = { bypass: safeMode() };
window.__themeBoot = state;
const system = window.matchMedia?.(schemeQuery);
let cached: ThemeCache | undefined;

function reset() {
  const result = resetStorage();
  state.reset = result;
  cached = undefined;
  writeThemeStyle();
  syncColor();
  return result;
}

function syncColor() {
  const scheme = resolvedScheme(document.documentElement.dataset.theme ?? null, system?.matches ?? false);
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  const fallback = meta?.dataset[scheme] ?? meta?.content ?? "";
  writeThemeColor(cached?.[scheme].ink ?? cached?.shared.ink ?? fallback);
}

system?.addEventListener?.("change", () => {
  if (!state.runtimeReady && !document.documentElement.dataset.theme) syncColor();
});

try {
  if (localStorage.getItem(keys.pending) !== null) {
    state.recoveredPending = true;
    reset();
  }
  writeAppearance(localStorage.getItem(keys.appearance));
  if (!state.bypass && !state.reset) {
    const key = localStorage.getItem(keys.id);
    const raw = localStorage.getItem(keys.cache);
    const base = document.querySelector<HTMLMetaElement>('meta[name="agentop-theme-base"]')?.content;
    if (key && raw && base) {
      try {
        cached = readCache(raw, base, key);
        writeThemeStyle(cached);
      } catch {
        cached = undefined;
        writeThemeStyle();
      }
    }
  }
  syncColor();
} catch {
  state.storageFailed = true;
  writeThemeStyle();
}
installResetChord(() => window.dispatchEvent(new CustomEvent(resetEvent, { detail: reset() })));
state.chordInstalled = true;
