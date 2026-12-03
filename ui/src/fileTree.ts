import { create } from "zustand";

const KEY = "agentop.open-folders";

function load(): Set<string> {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(KEY) ?? "[]");
    return new Set(Array.isArray(saved) ? saved.filter((key): key is string => typeof key === "string") : []);
  } catch {
    return new Set();
  }
}

export const useFileTree = create<{ open: ReadonlySet<string>; toggle(key: string): void }>((set, get) => ({
  open: load(),
  toggle(key) {
    const open = new Set(get().open);
    if (open.has(key)) open.delete(key);
    else open.add(key);
    set({ open });
    try {
      localStorage.setItem(KEY, JSON.stringify([...open]));
    } catch {
      // The tree still keeps its state when browser storage is unavailable.
    }
  },
}));
