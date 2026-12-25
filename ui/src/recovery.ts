/** What error recovery needs, with no import of the store or the theme: either may be what failed. */
import { LAYOUT_BACKUP_KEY, LAYOUT_KEYS } from "./storageKeys";

const MAX_DETAILS = 4000;

/** An error's text for the screen and the clipboard, with anything that looks like a credential removed. */
export function redact(text: string): string {
  return text
    .replace(/\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+/gi, "$1 [redacted]")
    .replace(/([?&#;,\s"']|^)((?:access_|refresh_|service_|api_)?(?:token|secret|password|passwd|authorization|api[_-]?key)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s&"',;]+)/gi, "$1$2[redacted]")
    .replace(/\b[A-Za-z0-9_-]{32,}\b/g, "[redacted]");
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message || error.name;
  try {
    return typeof error === "string" ? error : JSON.stringify(error) ?? String(error);
  } catch {
    return String(error);
  }
}

/** The error's message alone, short and redacted, for the line a notice shows. */
export function shortMessage(error: unknown, max = 200): string {
  return redact(errorMessage(error)).slice(0, max);
}

export function describeError(error: unknown, componentStack?: string | null): string {
  const stack = error instanceof Error && error.stack ? error.stack : "";
  const head = `${error instanceof Error ? error.name : "Error"}: ${errorMessage(error)}`;
  const body = stack.includes(head) ? stack : `${head}\n${stack}`;
  const text = [body.trim(), componentStack ? `Component stack:${componentStack}` : ""].filter(Boolean).join("\n\n");
  return redact(text).slice(0, MAX_DETAILS);
}

/** A lazy chunk that did not load: drawing again can't fix it, since React keeps the failed import. */
export function isChunkError(error: unknown): boolean {
  const text = errorMessage(error);
  return /dynamically imported module|Importing a module script failed|Loading chunk|Unable to preload|error loading dynamically/i.test(text);
}

export type ResetResult = { ok: boolean; backedUp: boolean; empty?: boolean };

const KEPT_COPIES = 3;
let cleared = false;

/** Whether the saved layout was reset in this page: the store, still holding the old one in memory, must not write it back. */
export const layoutCleared = () => cleared;

/** Write a layout key unless the saved layout was just reset. */
export function saveKey(key: string, value: string): void {
  if (!cleared) localStorage.setItem(key, value);
}

function earlierCopies(storage: Pick<Storage, "getItem">): unknown[] {
  try {
    const saved = JSON.parse(storage.getItem(LAYOUT_BACKUP_KEY) ?? "null");
    if (Array.isArray(saved?.copies)) return saved.copies;
    return saved?.keys ? [saved] : [];
  } catch {
    return [];
  }
}

/**
 * Remove the saved layout from this browser, after keeping a copy (the last few are kept, newest first). With nothing saved
 * there is nothing to copy, and an earlier copy is left as it was. The service's project layouts are untouched.
 */
export function resetSavedLayout(storage: Pick<Storage, "getItem" | "setItem" | "removeItem">): ResetResult {
  try {
    const copy: Record<string, string> = {};
    for (const key of LAYOUT_KEYS) {
      const value = storage.getItem(key);
      if (value !== null) copy[key] = value;
    }
    if (!Object.keys(copy).length) {
      cleared = true;
      return { ok: true, backedUp: false, empty: true };
    }
    let backedUp = false;
    try {
      const copies = [{ at: new Date().toISOString(), keys: copy }, ...earlierCopies(storage)].slice(0, KEPT_COPIES);
      storage.setItem(LAYOUT_BACKUP_KEY, JSON.stringify({ copies }));
      backedUp = true;
    } catch {
      // Without room for a copy the reset still goes ahead, since the user asked for it, and the screen says so.
    }
    for (const key of LAYOUT_KEYS) storage.removeItem(key);
    cleared = true;
    return { ok: true, backedUp };
  } catch {
    return { ok: false, backedUp: false };
  }
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}
