/** Which page of the Saved layouts dialog shows, and the notice after a restore. */
import { create } from "zustand";
import { landHere } from "../palette/go";
import { serviceNames } from "../serviceNames";
import { useApp } from "../store";
import { undo, useUndo } from "./restore";

export type LayoutsPage = { show: "list" } | { show: "save" } | { show: "preview"; id: string } | { show: "undo"; since: string[] };

export interface Notice {
  text: string;
  notes: string[];
}

export const useLayouts = create<{ page: LayoutsPage; notice: Notice | null; undoing: boolean }>(() => {
  const { record } = useUndo.getState();
  // After a reload in this window it can still be undone.
  return { page: { show: "list" }, notice: record ? { text: `Restored “${record.name}”.`, notes: [] } : null, undoing: false };
});

export function openLayouts(page: LayoutsPage = { show: "list" }) {
  useLayouts.setState({ page });
  useApp.getState().setDialog("layouts");
}

/** With nothing left to do or read, the notice goes by itself. */
const DONE_MS = 8000;

/** Undo at once, unless tabs opened since would close: then ask. */
export async function runUndo(confirmed = false) {
  if (useLayouts.getState().undoing) return;
  useLayouts.setState({ undoing: true });
  try {
    const result = await undo(confirmed, serviceNames(useApp.getState()), new AbortController().signal);
    if (result.kind === "ask") {
      openLayouts({ show: "undo", since: result.since });
      return;
    }
    if (useApp.getState().dialog === "layouts") useApp.getState().setDialog(null);
    const notice = { text: result.rest ? "Undone in part." : "Undone.", notes: result.notes };
    useLayouts.setState({ notice });
    if (!notice.notes.length) setTimeout(() => useLayouts.getState().notice === notice && useLayouts.setState({ notice: null }), DONE_MS);
    landHere();
  } catch (error) {
    useLayouts.setState({ notice: { text: "It couldn't be undone.", notes: [error instanceof Error ? error.message : String(error)] } });
  } finally {
    useLayouts.setState({ undoing: false });
  }
}
