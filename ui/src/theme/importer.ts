import { contrastReport } from "./contrast";
import { parseTheme, readThemeFile, type ThemePackage } from "./package";

export type Inspection =
  | { ok: true; bytes: Uint8Array<ArrayBuffer>; theme: ThemePackage; inherited: string[] }
  | { ok: false; message: string; details: string[] };

export function describeError(error: unknown): string {
  if (error instanceof DOMException && error.name === "QuotaExceededError") return "The browser has no room left to store this theme.";
  if (error instanceof SyntaxError) return `The file is not valid JSON. ${error.message}`;
  if (error instanceof TypeError && /decode|utf-?8/i.test(error.message)) return "The file is not valid UTF-8 text.";
  return error instanceof Error ? error.message : "The theme could not be read.";
}

/** The reason themes cannot be kept here, or null. A write probe, because Safari-style private modes read fine and refuse writes. */
export function storageProblem(): string | null {
  try {
    if (typeof indexedDB === "undefined" || !indexedDB) return "This browser has no IndexedDB, so themes cannot be stored.";
    localStorage.setItem("agentop.themeProbe", "1");
    localStorage.removeItem("agentop.themeProbe");
  } catch {
    return "This browser refuses to save site data, so themes cannot be kept.";
  }
  return null;
}

/** The size is checked before the file is read. Nothing is stored. */
export async function inspectFile(file: File): Promise<Inspection> {
  try {
    const bytes = await readThemeFile(file);
    const theme = parseTheme(bytes);
    const { failures, exceptions } = contrastReport(theme);
    if (failures.length) {
      return {
        ok: false,
        message: `"${theme.name}" is not readable enough: ${failures.length} text or indicator pair${failures.length === 1 ? "" : "s"} fall below the floor. Each line shows the pair, its ratio and the floor.`,
        details: failures,
      };
    }
    return { ok: true, bytes, theme, inherited: exceptions };
  } catch (error) {
    return { ok: false, message: describeError(error), details: [] };
  }
}
