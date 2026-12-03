import { create } from "zustand";

const KEY = "agentop.open-folders";
/** Open folders kept across reloads, least recently toggled dropped first, so ended sessions' folders don't pile up. */
export const MAX_OPEN_FOLDERS = 500;

function load(): Set<string> {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(KEY) ?? "[]");
    const keys = Array.isArray(saved) ? saved.filter((key): key is string => typeof key === "string") : [];
    return new Set(keys.slice(-MAX_OPEN_FOLDERS));
  } catch {
    return new Set();
  }
}

/** A folder in the right panel's Files tree: one connection's session, tree and root, so none share expansion. */
export function folderKey(connection: string, sessionId: string, tree: string, root: string, path: string): string {
  return JSON.stringify([connection, sessionId, tree, root, path]);
}

export const useFileTree = create<{ open: ReadonlySet<string>; toggle(key: string): void }>((set, get) => ({
  open: load(),
  toggle(key) {
    const open = new Set(get().open);
    if (open.has(key)) open.delete(key);
    else open.add(key);
    for (const old of open) {
      if (open.size <= MAX_OPEN_FOLDERS) break;
      open.delete(old);
    }
    set({ open });
    try {
      localStorage.setItem(KEY, JSON.stringify([...open]));
    } catch {
      // The tree still keeps its state when browser storage is unavailable.
    }
  },
}));
