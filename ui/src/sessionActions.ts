/** What the buttons for a session, a past one or a dialogue run, with the words they ask with, shared with the command palette. */
import { create } from "zustand";
import type { HistoryItem } from "./api/client";
import { activeCount, maxActive, useApp, type AppState } from "./store";

/** Actions now out, by what they act on: a second one waits for no answer, it isn't started. */
const useBusy = create<{ keys: ReadonlySet<string> }>(() => ({ keys: new Set() }));

export const busyKey = (kind: string, id: string, connection = useApp.getState().activeId) => JSON.stringify([kind, connection, id]);
export const isBusy = (key: string) => useBusy.getState().keys.has(key);
export const useIsBusy = (key: string) => useBusy((s) => s.keys.has(key));
export const onBusy = useBusy.subscribe;

/** Run it unless the same one is still out. */
export async function once<T>(key: string, run: () => Promise<T>): Promise<T | undefined> {
  if (isBusy(key)) return undefined;
  useBusy.setState((s) => ({ keys: new Set(s.keys).add(key) }));
  try {
    return await run();
  } finally {
    useBusy.setState((s) => ({ keys: new Set([...s.keys].filter((k) => k !== key)) }));
  }
}

export const stopKey = (id: string, connection?: string) => busyKey("stop", id, connection);

export const stopWords = (name: string) =>
  `Stop ${name}? Anything typed in its input is cleared, then the agent is asked to exit. If it's still running after 10 seconds, its terminal is closed.`;

/** Stop a session of the service shown, which its owner has confirmed. */
export async function stopSession(id: string, name: string): Promise<void> {
  await once(stopKey(id), async () => {
    const { act, setError } = useApp.getState();
    const result = (await act((client) => client.stop(id))) as { forced?: boolean } | undefined;
    if (result?.forced) setError(`${name} didn't exit within 10 seconds, so its terminal was closed.`);
  });
}

/** Take a session whose agent has quit off the list, on the service shown. */
export const closeSession = (id: string) => useApp.getState().act((client) => client.close(id));

export const LIMIT_MESSAGE = "Active sessions are at the limit. Close a session to resume this one.";

/** Why a past session can't be resumed now, or null. */
export function resumeRefusal(item: Pick<HistoryItem, "cwd">, state: Pick<AppState, "sessions" | "link">): string | null {
  if (!item.cwd) return "Its directory isn't known, so it can't be resumed";
  const max = maxActive(state);
  return activeCount(state.sessions) >= max ? `${LIMIT_MESSAGE} (at most ${max})` : null;
}

export const deleteWords = (item: Pick<HistoryItem, "tool">) => `Delete its transcript from ${item.tool}? It can't be resumed afterwards.`;

export const pastKey = (id: string, connection?: string) => busyKey("past", id, connection);
export const resumePast = (item: HistoryItem) => once(pastKey(item.id), () => useApp.getState().resumeHistory(item));
export const removePast = (item: HistoryItem) => once(pastKey(item.id), () => useApp.getState().removeHistory(item));
