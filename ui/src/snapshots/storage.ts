/** Where saved layouts are kept: this browser's localStorage, a key each, so two windows saving at once each keep theirs. */
import { create } from "zustand";
import { MAX_CHARS, MAX_SNAPSHOTS, readSnapshot, type Refusal, type Snapshot } from "./format";

const PREFIX = "agentop.snapshot.";

/** One that was refused is listed too, to be deleted. */
export type Listed = { id: string; snapshot: Snapshot } | { id: string; refused: Refusal; name?: string };

export type SaveFailure = "name-taken" | "too-many" | "too-large" | "changed" | "blocked" | "nothing";
export type SaveResult = { ok: true } | { ok: false; reason: SaveFailure };

export const SAVE_FAILURES: Record<SaveFailure, string> = {
  "name-taken": "Another saved layout has that name.",
  "too-many": `This browser already keeps ${MAX_SNAPSHOTS} saved layouts, the most it can. Delete one first.`,
  "too-large": "There are too many tabs to save in one layout. Close some and save again.",
  changed: "It was changed or deleted in another window meanwhile. Nothing was changed here: look at the list again.",
  blocked: "This browser's storage is full or blocked, so nothing was saved.",
  nothing: "Nothing was saved: no service answered with what is needed to tell its projects apart later.",
};

export const useSaved = create<{ list: Listed[]; blocked: boolean }>(() => ({ list: [], blocked: false }));

function readAll(): Listed[] {
  const found: Listed[] = [];
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    if (!key?.startsWith(PREFIX)) continue;
    const id = key.slice(PREFIX.length);
    const read = readSnapshot(localStorage.getItem(key) ?? "");
    if (!read.ok) found.push({ id, refused: read.reason, name: read.name });
    // Its key names it: a copy under another key is not the one it says it is.
    else found.push(read.snapshot.id === id ? { id, snapshot: read.snapshot } : { id, refused: "damaged", name: read.snapshot.name });
  }
  const time = (item: Listed) => ("snapshot" in item ? item.snapshot.savedAt : -Infinity);
  return found.sort((a, b) => (time(a) === time(b) ? (a.id < b.id ? -1 : 1) : time(b) - time(a)));
}

export function refreshSaved() {
  try {
    useSaved.setState({ list: readAll(), blocked: false });
  } catch {
    useSaved.setState({ list: [], blocked: true });
  }
}

const revOf = (id: string): string | null => {
  const stored = localStorage.getItem(PREFIX + id);
  if (stored === null) return null;
  const read = readSnapshot(stored);
  return read.ok && read.snapshot.id === id ? read.snapshot.rev : "";
};

/** One window at a time: what is looked at stays so until the write. */
async function alone<T>(run: () => T): Promise<T> {
  const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
  return locks ? await locks.request("agentop.snapshots", async () => run()) : run();
}

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
const sameName = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();

async function change(id: string | null, seen: string | null, make: (id: string, rev: string) => Snapshot): Promise<SaveResult> {
  try {
    return await alone((): SaveResult => {
      const all = readAll();
      if (id !== null && revOf(id) !== seen) return { ok: false, reason: "changed" };
      if (id === null && all.length >= MAX_SNAPSHOTS) return { ok: false, reason: "too-many" };
      const target = id ?? newId();
      const snapshot = make(target, newId());
      if (all.some((item) => item.id !== target && "snapshot" in item && sameName(item.snapshot.name, snapshot.name))) return { ok: false, reason: "name-taken" };
      const stored = JSON.stringify(snapshot);
      if (stored.length > MAX_CHARS) return { ok: false, reason: "too-large" };
      const read = readSnapshot(stored);
      if (!read.ok) return { ok: false, reason: "too-large" };
      const clean = JSON.stringify(read.snapshot);
      localStorage.setItem(PREFIX + target, clean);
      return localStorage.getItem(PREFIX + target) === clean ? { ok: true } : { ok: false, reason: "changed" };
    });
  } catch {
    return { ok: false, reason: "blocked" };
  } finally {
    refreshSaved();
  }
}

type Fresh = Omit<Snapshot, "id" | "rev">;

export const saveNew = (fresh: Fresh) => change(null, null, (id, rev) => ({ ...fresh, id, rev }));
/** Write over one, only if it is still as this window last saw it. */
export const overwrite = (old: Snapshot, fresh: Fresh) => change(old.id, old.rev, (id, rev) => ({ ...fresh, name: old.name, id, rev }));
export const rename = (old: Snapshot, name: string) => change(old.id, old.rev, (_id, rev) => ({ ...old, name, rev }));

/** `seen`: its `rev`, or null for one that was refused. */
export async function remove(id: string, seen: string | null): Promise<SaveResult> {
  try {
    return await alone((): SaveResult => {
      if (localStorage.getItem(PREFIX + id) !== null && revOf(id) !== (seen ?? "")) return { ok: false, reason: "changed" };
      localStorage.removeItem(PREFIX + id);
      return { ok: true };
    });
  } catch {
    return { ok: false, reason: "blocked" };
  } finally {
    refreshSaved();
  }
}

if (typeof window !== "undefined") {
  refreshSaved();
  window.addEventListener("storage", (event) => {
    if (event.key === null || event.key.startsWith(PREFIX)) refreshSaved();
  });
}
