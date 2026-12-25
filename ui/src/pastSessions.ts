/** Past sessions, loaded per connection and project, only while a list or a tab shows them. */
import { ApiError, RECENT_PAST, type HistoryItem, type HistoryStats, type ServiceClient } from "./api/client";

export { RECENT_PAST };

export interface ProjectHistory {
  /** The newest ones, newest first. Null until first loaded. */
  items: HistoryItem[] | null;
  loading: boolean;
  error: string | null;
}

/** One past session asked for by its ID, for a tab: it needn't be among the recent ones. */
export interface PastLookup {
  state: "loading" | "found" | "gone" | "error";
  item?: HistoryItem;
  stats?: HistoryStats;
  error?: string;
}

export interface HistoryState {
  projects: Record<string, ProjectHistory>;
  lookups: Record<string, PastLookup>;
}

export const NO_HISTORY: HistoryState = { projects: {}, lookups: {} };

/** A list that has just appeared waits this long, so passing through a project asks nothing. */
export const SHOWN_DELAY_MS = 150;
export const CHANGED_DELAY_MS = 1500;
const ANSWER_MS = 60_000;
export const KEEP_PROJECTS = 8;
// More than the tabs that can be on the page: fewer, and tabs would evict and ask for each other endlessly.
const KEEP_LOOKUPS = 300;

export interface HistoryHost {
  client(connection: string): ServiceClient;
  isCurrent(connection: string, client: ServiceClient): boolean;
  read(connection: string): HistoryState;
  write(connection: string, history: HistoryState): void;
  unauthorized(connection: string, client: ServiceClient, token: string): void;
}

interface Watch {
  connection: string;
  project: string;
  watchers: number;
  timer?: { id: ReturnType<typeof setTimeout>; due: number };
  flight?: { controller: AbortController; again: boolean };
}

/** `record` with `key` set, as its newest, and only the newest `keep`. */
function bounded<T>(record: Record<string, T>, key: string, value: T, keep: number): Record<string, T> {
  const { [key]: _old, ...rest } = record;
  return Object.fromEntries([...Object.entries(rest).slice(1 - keep), [key, value]]);
}

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));

export function createHistoryLoader(host: HistoryHost) {
  const watches = new Map<string, Watch>();
  const lookups = new Map<string, AbortController>();
  const keyOf = (connection: string, part: string) => `${connection}\n${part}`;

  function setProject(connection: string, project: string, change: Partial<ProjectHistory>) {
    const history = host.read(connection);
    const before = history.projects[project] ?? { items: null, loading: false, error: null };
    host.write(connection, { ...history, projects: bounded(history.projects, project, { ...before, ...change }, KEEP_PROJECTS) });
  }

  function setLookup(connection: string, id: string, lookup: PastLookup) {
    const history = host.read(connection);
    host.write(connection, { ...history, lookups: bounded(history.lookups, id, lookup, KEEP_LOOKUPS) });
  }

  /** Load after `delay`; while one is in flight, once more after it. */
  function schedule(watch: Watch, delay: number) {
    if (watch.flight) {
      watch.flight.again = true;
      return;
    }
    const due = Date.now() + delay;
    if (watch.timer && watch.timer.due <= due) return;
    clearTimeout(watch.timer?.id);
    watch.timer = { due, id: setTimeout(() => void load(watch), delay) };
  }

  async function load(watch: Watch) {
    const { connection, project } = watch;
    watch.timer = undefined;
    const client = host.client(connection);
    const token = client.token;
    const flight = (watch.flight = { controller: new AbortController(), again: false });
    const { signal } = flight.controller;
    const late = setTimeout(() => flight.controller.abort(), ANSWER_MS);
    setProject(connection, project, { loading: true });
    // Left, or replaced, while waiting: nothing of this reply is used.
    const current = () => watch.flight === flight && host.isCurrent(connection, client);
    try {
      const items = await client.pastSessions(project, signal);
      if (current()) setProject(connection, project, { items, loading: false, error: null });
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiError && error.status === 401) host.unauthorized(connection, client, token);
      setProject(connection, project, { loading: false, error: signal.aborted ? "The service did not answer in time" : message(error) });
    } finally {
      clearTimeout(late);
      if (watch.flight === flight) {
        watch.flight = undefined;
        if (flight.again) schedule(watch, CHANGED_DELAY_MS);
      }
    }
  }

  function stop(watch: Watch) {
    clearTimeout(watch.timer?.id);
    watch.timer = undefined;
    const flight = watch.flight;
    watch.flight = undefined;
    flight?.controller.abort();
  }

  return {
    /** A list of the project's past sessions is on screen, until the returned function is called. */
    watch(connection: string, project: string): () => void {
      const key = keyOf(connection, project);
      let watch = watches.get(key);
      if (!watch) watches.set(key, (watch = { connection, project, watchers: 0 }));
      const held = watch;
      if (held.watchers++ === 0) schedule(held, SHOWN_DELAY_MS);
      let released = false;
      return () => {
        if (released) return;
        released = true;
        if (--held.watchers > 0 || watches.get(key) !== held) return;
        watches.delete(key);
        const loading = !!held.flight;
        stop(held);
        if (loading) setProject(connection, project, { loading: false });
      };
    },
    /** The project's sessions changed, or the owner asked again. Nothing while no list of it is shown. */
    changed(connection: string, project: string, delay = CHANGED_DELAY_MS) {
      const watch = watches.get(keyOf(connection, project));
      if (watch) schedule(watch, delay);
    },
    /** Ask the service about one past session. One request at a time for each. */
    async look(connection: string, id: string) {
      const key = keyOf(connection, id);
      if (lookups.has(key)) return;
      const controller = new AbortController();
      lookups.set(key, controller);
      const client = host.client(connection);
      const token = client.token;
      const before = host.read(connection).lookups[id];
      setLookup(connection, id, { ...before, state: "loading", error: undefined });
      const current = () => lookups.get(key) === controller && host.isCurrent(connection, client);
      const late = setTimeout(() => controller.abort(), ANSWER_MS);
      try {
        const { item, stats } = await client.pastSession(id, controller.signal);
        if (current()) setLookup(connection, id, { state: "found", item, stats });
      } catch (error) {
        if (!current()) return;
        if (error instanceof ApiError && error.status === 401) host.unauthorized(connection, client, token);
        const gone = error instanceof ApiError && error.status === 404;
        setLookup(connection, id, gone ? { state: "gone" }
          : { ...before, state: "error", error: controller.signal.aborted ? "The service did not answer in time" : message(error) });
      } finally {
        clearTimeout(late);
        if (lookups.get(key) === controller) lookups.delete(key);
      }
    },
    /** A resumed or deleted session leaves every list shown or kept. */
    forget(connection: string, id: string) {
      const history = host.read(connection);
      const projects = Object.fromEntries(Object.entries(history.projects).map(([name, entry]) =>
        [name, { ...entry, items: entry.items && entry.items.filter((item) => item.id !== id) }]));
      const { [id]: _gone, ...rest } = history.lookups;
      host.write(connection, { projects, lookups: rest });
    },
    /** The connection's client is replaced: its requests are no one's. */
    drop(connection: string) {
      for (const [key, watch] of watches) {
        if (watch.connection !== connection) continue;
        watches.delete(key);
        stop(watch);
      }
      for (const [key, controller] of lookups) {
        if (!key.startsWith(`${connection}\n`)) continue;
        lookups.delete(key);
        controller.abort();
      }
    },
  };
}
