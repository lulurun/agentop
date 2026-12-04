/** Each service's start settings, shared by the Start view and Settings (docs/0_04_start.md section 7). */
import { useCallback, useEffect, useMemo } from "react";
import { create } from "zustand";
import type { ServiceClient, StartSettings, StartSettingsPatch } from "./api/client";

interface Entry {
  saved: StartSettings | null;
  /** Saves not answered yet, oldest first. */
  queue: StartSettingsPatch[];
  loading: boolean;
  loadError: string;
  saveError: string;
}

const EMPTY: Entry = { saved: null, queue: [], loading: false, loadError: "", saveError: "" };

export const useStartSettingsStore = create<{ entries: Map<ServiceClient, Entry> }>()(() => ({ entries: new Map() }));

const entry = (client: ServiceClient) => useStartSettingsStore.getState().entries.get(client) ?? EMPTY;

function update(client: ServiceClient, change: (e: Entry) => Partial<Entry>) {
  useStartSettingsStore.setState((s) => {
    const current = s.entries.get(client) ?? EMPTY;
    return { entries: new Map(s.entries).set(client, { ...current, ...change(current) }) };
  });
}

interface Order {
  chain: Promise<void>;
  loads: number;
  saves: number;
}
const orders = new WeakMap<ServiceClient, Order>();
function order(client: ServiceClient): Order {
  let found = orders.get(client);
  if (!found) orders.set(client, (found = { chain: Promise.resolve(), loads: 0, saves: 0 }));
  return found;
}

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));

export function loadStartSettings(client: ServiceClient) {
  const o = order(client);
  const load = ++o.loads;
  const saves = o.saves;
  const saving = entry(client).queue.length > 0;
  update(client, () => ({ loading: true, loadError: "" }));
  client.startSettings().then(
    (row) => {
      if (load !== o.loads) return;
      // Read while a save was on its way, the answer may predate it.
      const stale = saving || saves !== o.saves;
      update(client, (e) => ({ loading: false, saved: stale && e.saved ? e.saved : row }));
    },
    (error: unknown) => load === o.loads && update(client, () => ({ loading: false, loadError: message(error) })),
  );
}

/** One at a time: the service merges each patch into what it holds, and answers arrive in order. */
export function saveStartSettings(client: ServiceClient, patch: StartSettingsPatch) {
  const o = order(client);
  o.saves++;
  update(client, (e) => ({ queue: [...e.queue, patch], saveError: "" }));
  o.chain = o.chain.then(() =>
    client.saveStartSettings(patch).then(
      (saved) => update(client, (e) => ({ saved, queue: e.queue.slice(1) })),
      (error: unknown) => update(client, (e) => ({ queue: e.queue.slice(1), saveError: message(error) })),
    ),
  );
}

function apply(settings: StartSettings, patch: StartSettingsPatch): StartSettings {
  return { ...settings, ...patch, default_models: { ...settings.default_models, ...patch.default_models } } as StartSettings;
}

/** The settings of `client`'s service, read again on mount, with unanswered saves already shown. */
export function useStartSettings(client: ServiceClient) {
  const found = useStartSettingsStore((s) => s.entries.get(client)) ?? EMPTY;
  useEffect(() => loadStartSettings(client), [client]);
  const settings = useMemo(() => (found.saved ? found.queue.reduce(apply, found.saved) : null), [found.saved, found.queue]);
  return {
    settings,
    loading: found.loading,
    loadError: found.loadError,
    saveError: found.saveError,
    saving: found.queue.length > 0,
    reload: useCallback(() => loadStartSettings(client), [client]),
    save: useCallback((patch: StartSettingsPatch) => saveStartSettings(client, patch), [client]),
  };
}
