import { identity, object, parseJson, themeKey, type Identity, type Scheme } from "./grammar";

export const keys = {
  appearance: "agentop.theme",
  id: "agentop.themeId",
  cache: "agentop.themeCache",
  pending: "agentop.themePending",
} as const;
export const resetEvent = "agentop-theme-reset";
export const reviewMs = 15_000;
export type PendingTheme = Identity & { deadline: number };
export type Reset = { prior: string | null; failed: boolean };
type Boot = { bypass: boolean; reset?: Reset; recoveredPending?: boolean; storageFailed?: boolean; runtimeReady?: boolean; chordInstalled?: boolean };

declare global {
  interface Window {
    __themeEpoch?: number;
    __themeBoot?: Boot;
  }
}

export function safeMode() {
  return new URLSearchParams(location.search).get("theme") === "default";
}

export function epoch() {
  return window.__themeEpoch ?? 0;
}

export function advanceEpoch() {
  return window.__themeEpoch = epoch() + 1;
}

export function resolvedScheme(appearance: string | null, prefersLight: boolean): Scheme {
  return appearance === "dark" || (appearance !== "light" && !prefersLight) ? "dark" : "light";
}

function parsePending(raw: string): PendingTheme {
  if (raw.length > 512) throw new Error("Invalid pending theme.");
  const fields = object(parseJson(raw));
  if (Object.keys(fields).length !== 4 || typeof fields.deadline !== "number" || !Number.isSafeInteger(fields.deadline)) {
    throw new Error("Invalid pending theme.");
  }
  return { ...identity(fields), deadline: fields.deadline };
}

export function pendingMatches(pending: PendingTheme, expectedEpoch: number, requireTime = true): boolean {
  if (epoch() !== expectedEpoch || (requireTime && Date.now() >= pending.deadline)) return false;
  const raw = localStorage.getItem(keys.pending);
  if (raw === null) return false;
  try {
    const stored = parsePending(raw);
    return themeKey(stored) === themeKey(pending) && stored.deadline === pending.deadline;
  } catch {
    return false;
  }
}

export function resetStorage(): Reset {
  advanceEpoch();
  let prior: string | null = null;
  let failed = false;
  try {
    prior = localStorage.getItem(keys.id);
    const raw = localStorage.getItem(keys.pending);
    // themeId written during a Confirm that still has pending state is never proof.
    if (raw !== null) {
      try {
        if (prior === themeKey(parsePending(raw))) prior = null;
      } catch {
        prior = null;
      }
    }
  } catch {
    failed = true;
  }
  try {
    localStorage.setItem(keys.id, "default");
  } catch {
    try {
      localStorage.removeItem(keys.id);
    } catch {
      failed = true;
    }
  }
  try {
    localStorage.removeItem(keys.cache);
  } catch {
    failed = true;
  }
  // Leave the crash marker in place if writing Default failed.
  if (!failed) {
    try {
      localStorage.removeItem(keys.pending);
    } catch {
      failed = true;
    }
  }
  return { prior, failed };
}

export function installResetChord(reset: () => void) {
  window.addEventListener("keydown", (event) => {
    if (!event.ctrlKey || !event.altKey || !event.shiftKey || event.metaKey ||
        (event.code !== "KeyR" && event.code !== "Digit0")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    reset();
  }, true);
}
