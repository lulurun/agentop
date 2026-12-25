/** Past sessions, loaded per connection and project, only while a list or a tab shows them. */
import { terminalsSettled } from "./terminal/settled";
import {
  ApiError,
  OLDER_PAST_KEPT,
  PagingUnsupported,
  RECENT_PAST,
  type HistoryItem,
  type HistoryStats,
  type PastPage,
  type ServiceClient,
} from "./api/client";

export { OLDER_PAST_KEPT, RECENT_PAST };

/** Pages the user asked for, after the latest ones; `cursor` is where the next starts, null at the end. */
export interface PastList {
  items: HistoryItem[];
  cursor: string | null;
  loading: boolean;
  error: string | null;
  /** The most that is kept was reached: the rest is for a search. */
  capped?: boolean;
}

/** A search over everything retained, started by the user. */
export interface PastSearch extends PastList {
  query: string;
}

export interface ProjectHistory {
  /** The newest ones, newest first. Null until first loaded. */
  items: HistoryItem[] | null;
  loading: boolean;
  error: string | null;
  /** Whether the service has older pages and search: null until it has answered, false for an older service. */
  paged?: boolean | null;
  /** Where the page after the latest ones starts, null when there is none. */
  next?: string | null;
  older?: PastList | null;
  search?: PastSearch | null;
}

/** The list's order: last used first, equal times by ID, as the service orders it. */
export function newestFirst(a: HistoryItem, b: HistoryItem): number {
  return b.last_active - a.last_active || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
}

/** Every row a project's history holds: the latest, the opened older pages and the search results. */
export function projectRows(entry: ProjectHistory | undefined): HistoryItem[] {
  return [...(entry?.items ?? []), ...(entry?.older?.items ?? []), ...(entry?.search?.items ?? [])];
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
  /** What tabs are called: from the records alone. */
  names: Record<string, { name: string; cwd: string }>;
}

export const NO_HISTORY: HistoryState = { projects: {}, lookups: {}, names: {} };

/** A list that has just appeared waits this long, so passing through a project asks nothing. */
export const SHOWN_DELAY_MS = 150;
export const CHANGED_DELAY_MS = 1500;
const ANSWER_MS = 60_000;
/** A listing refused as busy is asked again on its own this many times, `Retry-After` apart (at most the cap). */
export const BUSY_RETRIES = 3;
const BUSY_DELAY_MAX_MS = 10_000;
export const KEEP_PROJECTS = 8;
const KEEP_LOOKUPS = 20;
const KEEP_NAMES = 500;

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
  older?: AbortController;
  searching?: AbortController;
  /** Refusals (503) answered by asking again on its own since the last answer or the owner's own ask. */
  busy: number;
}

/** `record` with `key` set, as its newest, and only the newest `keep`. */
function bounded<T>(record: Record<string, T>, key: string, value: T, keep: number): Record<string, T> {
  const { [key]: _old, ...rest } = record;
  return Object.fromEntries([...Object.entries(rest).slice(1 - keep), [key, value]]);
}

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));

export function createHistoryLoader(host: HistoryHost) {
  const watches = new Map<string, Watch>();
  /** Connections whose service has no older pages or search. */
  const unpaged = new Set<string>();
  const keyOf = (connection: string, part: string) => `${connection}\n${part}`;

  const shownPasts = new Map<string, { connection: string; id: string; watchers: number; controller?: AbortController; timer?: ReturnType<typeof setTimeout> }>();
  const wantedNames = new Map<string, Map<string, number>>();
  const namings = new Map<string, { controller: AbortController; timer?: ReturnType<typeof setTimeout> }>();
  let lastTurn: Promise<unknown> = Promise.resolve();

  /** Transcript reads go one at a time, each once the terminals are connected. */
  function inTurn<T>(signal: AbortSignal, run: () => Promise<T>): Promise<T> {
    const turn = lastTurn.then(async () => {
      await terminalsSettled(signal);
      return run();
    });
    lastTurn = turn.catch(() => undefined);
    return turn;
  }

  /** `send`, its request given up on if there is no answer in time. */
  async function inTime<T>(controller: AbortController, send: () => Promise<T>): Promise<T> {
    const late = setTimeout(() => controller.abort(), ANSWER_MS);
    try {
      return await send();
    } finally {
      clearTimeout(late);
    }
  }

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
    let retryIn: number | undefined;
    try {
      let page: { items: HistoryItem[]; next: string | null } | undefined;
      if (!unpaged.has(connection)) {
        try {
          page = await client.pastPage(project, {}, signal);
        } catch (error) {
          if (!(error instanceof PagingUnsupported)) throw error;
          unpaged.add(connection);
        }
      }
      const paged = !!page;
      const items = page ? page.items : await client.pastSessions(project, signal);
      if (current()) {
        watch.busy = 0;
        const before = host.read(connection).projects[project];
        setProject(connection, project, { ...refreshed(before, items, page?.next ?? null), paged, loading: false, error: null });
      }
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiError && error.status === 401) host.unauthorized(connection, client, token);
      if (error instanceof ApiError && error.status === 503 && watch.busy < BUSY_RETRIES) {
        // Refused for now, not failed: ask again shortly, and show nothing unless it keeps being refused.
        watch.busy++;
        retryIn = Math.min((error.retryAfter ?? 2) * 1000, BUSY_DELAY_MAX_MS);
        setProject(connection, project, { loading: false });
      } else {
        setProject(connection, project, { loading: false, error: signal.aborted ? "The service did not answer in time" : message(error) });
      }
    } finally {
      clearTimeout(late);
      if (watch.flight === flight) {
        watch.flight = undefined;
        if (retryIn !== undefined) schedule(watch, retryIn);
        else if (flight.again) schedule(watch, CHANGED_DELAY_MS);
      }
    }
  }

  function stop(watch: Watch) {
    clearTimeout(watch.timer?.id);
    watch.timer = undefined;
    const flight = watch.flight;
    watch.flight = undefined;
    flight?.controller.abort();
    watch.older?.abort();
    watch.older = undefined;
    watch.searching?.abort();
    watch.searching = undefined;
  }

  /** The list asked for after the user left: nothing of a search stays, and no page is left loading. */
  function settle(connection: string, project: string) {
    const before = host.read(connection).projects[project];
    if (!before) return;
    setProject(connection, project, {
      loading: false,
      search: null,
      older: before.older && { ...before.older, loading: false },
    });
  }

  /**
   * The latest ones as just answered, with the older pages the user opened kept: sessions that new ones pushed
   * past the 20th stay in the older rows, so none falls between the two.
   */
  function refreshed(before: ProjectHistory | undefined, items: HistoryItem[], next: string | null): Partial<ProjectHistory> {
    const older = before?.older;
    if (!older || (older.items.length === 0 && !older.loading)) return { items, next, older: older && { ...older, cursor: next } };
    const last = items[items.length - 1];
    const now = new Set(items.map((i) => i.id));
    const pushed = last && items.length >= RECENT_PAST ? (before?.items ?? []).filter((i) => !now.has(i.id) && newestFirst(last, i) < 0) : [];
    const kept = new Map<string, HistoryItem>();
    for (const item of [...pushed, ...older.items]) if (!now.has(item.id)) kept.set(item.id, item);
    return { items, next, older: { ...older, items: [...kept.values()].sort(newestFirst) } };
  }

  /** `send` for a view with a signal of its own, given up on in time, its refusal of the sign-in noted. */
  async function forView<T>(connection: string, signal: AbortSignal, send: (client: ServiceClient, signal: AbortSignal) => Promise<T>): Promise<T> {
    const client = host.client(connection);
    const token = client.token;
    const controller = new AbortController();
    const leaving = () => controller.abort();
    signal.addEventListener("abort", leaving);
    try {
      return await inTime(controller, () => send(client, controller.signal));
    } catch (error) {
      if (error instanceof ApiError && error.status === 401 && host.isCurrent(connection, client)) host.unauthorized(connection, client, token);
      throw controller.signal.aborted && !signal.aborted ? new Error("The service did not answer in time") : error;
    } finally {
      signal.removeEventListener("abort", leaving);
    }
  }

  async function pageFlight<T>(
    watch: Watch,
    slot: "older" | "searching",
    send: (client: ServiceClient, signal: AbortSignal) => Promise<T>,
    apply: (found: T) => void,
    fail: (message: string) => void,
  ) {
    const { connection } = watch;
    const client = host.client(connection);
    const token = client.token;
    const controller = (watch[slot] = new AbortController());
    const late = setTimeout(() => controller.abort(), ANSWER_MS);
    const current = () => watch[slot] === controller && host.isCurrent(connection, client);
    try {
      const found = await send(client, controller.signal);
      if (current()) apply(found);
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiError && error.status === 401) host.unauthorized(connection, client, token);
      fail(controller.signal.aborted ? "The service did not answer in time" : message(error));
    } finally {
      clearTimeout(late);
      if (watch[slot] === controller) watch[slot] = undefined;
    }
  }

  function grown(list: PastList, found: { items: HistoryItem[]; next: string | null }, shown: Set<string>): PastList {
    const have = new Set([...list.items.map((i) => i.id), ...shown]);
    const items = [...list.items, ...found.items.filter((i) => !have.has(i.id))];
    const capped = items.length >= OLDER_PAST_KEPT && found.next !== null;
    return { items: items.slice(0, OLDER_PAST_KEPT), cursor: capped ? null : found.next, loading: false, error: null, capped };
  }

  function leave(shown: { connection: string; id: string; controller?: AbortController; timer?: ReturnType<typeof setTimeout> }) {
    clearTimeout(shown.timer);
    const controller = shown.controller;
    shown.controller = undefined;
    if (!controller) return;
    controller.abort();
    const lookup = host.read(shown.connection).lookups[shown.id];
    // What was known before stays; a first question left unanswered leaves nothing.
    if (lookup?.state !== "loading") return;
    if (lookup.item) setLookup(shown.connection, shown.id, { ...lookup, state: "found" });
    else {
      const history = host.read(shown.connection);
      const { [shown.id]: _left, ...lookups } = history.lookups;
      host.write(shown.connection, { ...history, lookups });
    }
  }

  async function look(shown: { connection: string; id: string; controller?: AbortController }) {
    const { connection, id } = shown;
    if (shown.controller) return;
    const controller = (shown.controller = new AbortController());
    const client = host.client(connection);
    const token = client.token;
    const before = host.read(connection).lookups[id];
    setLookup(connection, id, { ...before, state: "loading", error: undefined });
    const current = () => shown.controller === controller && host.isCurrent(connection, client);
    try {
      const { item, stats } = await inTurn(controller.signal, () => inTime(controller, () => client.pastSession(id, controller.signal)));
      if (current()) setLookup(connection, id, { state: "found", item, stats });
    } catch (error) {
      if (!current()) return;
      if (error instanceof ApiError && error.status === 401) host.unauthorized(connection, client, token);
      const gone = error instanceof ApiError && error.status === 404;
      setLookup(connection, id, gone ? { state: "gone" }
        : { ...before, state: "error", error: controller.signal.aborted ? "The service did not answer in time" : message(error) });
    } finally {
      if (shown.controller === controller) shown.controller = undefined;
    }
  }

  /** One request for every name wanted and not yet known. */
  function askNames(connection: string) {
    if (namings.has(connection)) return;
    const naming: { controller: AbortController; timer?: ReturnType<typeof setTimeout> } = { controller: new AbortController() };
    namings.set(connection, naming);
    const asked = new Set<string>();
    const unasked = () => [...(wantedNames.get(connection)?.keys() ?? [])]
      .filter((id) => !asked.has(id) && !host.read(connection).names[id]).slice(0, 100);
    const run = async () => {
      const client = host.client(connection);
      const { signal } = naming.controller;
      try {
        await terminalsSettled(signal);
        for (let ids = unasked(); ids.length; ids = unasked()) {
          ids.forEach((id) => asked.add(id));
          const found = await inTime(naming.controller, () => client.pastNames(ids, signal));
          if (signal.aborted || !host.isCurrent(connection, client)) return;
          const history = host.read(connection);
          let names = history.names;
          for (const { id, name, cwd } of found) names = bounded(names, id, { name, cwd }, KEEP_NAMES);
          host.write(connection, { ...history, names });
        }
      } catch {
        // An older service, or none: the tab has its name once it is shown.
      } finally {
        if (namings.get(connection) === naming) namings.delete(connection);
      }
    };
    naming.timer = setTimeout(() => void run(), SHOWN_DELAY_MS);
  }

  function stopNames(connection: string) {
    const naming = namings.get(connection);
    if (!naming) return;
    namings.delete(connection);
    clearTimeout(naming.timer);
    naming.controller.abort();
  }

  return {
    /** A list of the project's past sessions is on screen, until the returned function is called. */
    watch(connection: string, project: string): () => void {
      const key = keyOf(connection, project);
      let watch = watches.get(key);
      if (!watch) watches.set(key, (watch = { connection, project, watchers: 0, busy: 0 }));
      const held = watch;
      if (held.watchers++ === 0) schedule(held, SHOWN_DELAY_MS);
      let released = false;
      return () => {
        if (released) return;
        released = true;
        if (--held.watchers > 0 || watches.get(key) !== held) return;
        watches.delete(key);
        stop(held);
        settle(connection, project);
      };
    },
    /** The next page of older sessions, asked for by the user. Nothing unless the list is shown and the service has pages. */
    older(connection: string, project: string) {
      const watch = watches.get(keyOf(connection, project));
      const entry = host.read(connection).projects[project];
      const cursor = entry?.older ? entry.older.cursor : entry?.next;
      if (!watch || !entry?.paged || !cursor || watch.older || entry.older?.loading) return;
      const base: PastList = entry.older ?? { items: [], cursor, loading: false, error: null };
      setProject(connection, project, { older: { ...base, loading: true, error: null } });
      const shown = () => new Set((host.read(connection).projects[project]?.items ?? []).map((i) => i.id));
      void pageFlight(
        watch,
        "older",
        (client, signal) => client.pastPage(project, { cursor }, signal),
        (found) => {
          const now = host.read(connection).projects[project];
          setProject(connection, project, { older: grown(now?.older ?? base, found, shown()) });
        },
        (error) => {
          const now = host.read(connection).projects[project];
          setProject(connection, project, { older: { ...(now?.older ?? base), loading: false, error } });
        },
      );
    },
    /** Search everything retained, started by the user; a search before it is given up on. `more` asks for the next results. */
    search(connection: string, project: string, query: string, more = false) {
      const watch = watches.get(keyOf(connection, project));
      const entry = host.read(connection).projects[project];
      const text = query.trim();
      if (!watch || !entry?.paged || !text) return;
      const previous = entry.search;
      const cursor = more && previous?.query === text ? previous.cursor : null;
      if (more && !cursor) return;
      watch.searching?.abort();
      watch.searching = undefined;
      const base: PastSearch = more && previous?.query === text ? previous : { query: text, items: [], cursor: null, loading: false, error: null };
      setProject(connection, project, { search: { ...base, loading: true, error: null } });
      const stillThis = () => host.read(connection).projects[project]?.search?.query === text;
      void pageFlight(
        watch,
        "searching",
        (client, signal) => client.pastPage(project, { cursor, query: text }, signal),
        (found) => {
          if (stillThis()) setProject(connection, project, { search: { query: text, ...grown(base, found, new Set()), capped: undefined } });
        },
        (error) => {
          if (stillThis()) setProject(connection, project, { search: { ...base, loading: false, error } });
        },
      );
    },
    /** The search is over: its results leave, and what was asked for is given up on. */
    clearSearch(connection: string, project: string) {
      const watch = watches.get(keyOf(connection, project));
      watch?.searching?.abort();
      if (watch) watch.searching = undefined;
      if (host.read(connection).projects[project]?.search) setProject(connection, project, { search: null });
    },
    /** The project's sessions changed, or the owner asked again. Nothing while no list of it is shown. */
    changed(connection: string, project: string, delay = CHANGED_DELAY_MS) {
      const watch = watches.get(keyOf(connection, project));
      if (!watch) return;
      watch.busy = 0;
      schedule(watch, delay);
    },
    /** A past session is on screen, until the returned function is called: ask the service about it. */
    show(connection: string, id: string): () => void {
      const key = keyOf(connection, id);
      let shown = shownPasts.get(key);
      if (!shown) shownPasts.set(key, (shown = { connection, id, watchers: 0 }));
      const held = shown;
      if (held.watchers++ === 0) held.timer = setTimeout(() => void look(held), SHOWN_DELAY_MS);
      let released = false;
      return () => {
        if (released) return;
        released = true;
        if (--held.watchers > 0 || shownPasts.get(key) !== held) return;
        shownPasts.delete(key);
        leave(held);
      };
    },
    /** Ask again about one that is shown. */
    look(connection: string, id: string) {
      const shown = shownPasts.get(keyOf(connection, id));
      if (!shown) return;
      clearTimeout(shown.timer);
      void look(shown);
    },
    /** A shown session's conversation, read in turn after the rest. */
    conversation: (connection: string, id: string, signal: AbortSignal) =>
      inTurn(signal, () => forView(connection, signal, (client, signal) => client.historyConversation(id, signal))),
    /** One page of a search of everything retained, for a view of its own: no project's list is loaded or changed by it. */
    async find(connection: string, project: string, query: string, cursor: string | null, signal: AbortSignal): Promise<PastPage> {
      try {
        return await forView(connection, signal, (client, signal) => client.pastPage(project, { cursor, query }, signal));
      } catch (error) {
        if (error instanceof PagingUnsupported) throw new Error("This service is too old to search its past sessions");
        throw error;
      }
    },
    /** A tab needs this session's name, until the returned function is called. Reads no transcript. */
    name(connection: string, id: string): () => void {
      let wanted = wantedNames.get(connection);
      if (!wanted) wantedNames.set(connection, (wanted = new Map()));
      wanted.set(id, (wanted.get(id) ?? 0) + 1);
      askNames(connection);
      let released = false;
      return () => {
        if (released || wantedNames.get(connection) !== wanted) return;
        released = true;
        const left = wanted.get(id)! - 1;
        if (left) wanted.set(id, left);
        else wanted.delete(id);
        if (wanted.size) return;
        wantedNames.delete(connection);
        stopNames(connection);
      };
    },
    /** A resumed or deleted session leaves every list shown or kept. */
    forget(connection: string, id: string) {
      const history = host.read(connection);
      const projects = Object.fromEntries(Object.entries(history.projects).map(([name, entry]) =>
        [name, {
          ...entry,
          items: entry.items && entry.items.filter((item) => item.id !== id),
          older: entry.older && { ...entry.older, items: entry.older.items.filter((item) => item.id !== id) },
          search: entry.search && { ...entry.search, items: entry.search.items.filter((item) => item.id !== id) },
        }]));
      const { [id]: _forgotten, ...lookups } = history.lookups;
      // A view of it on screen, wherever it was resumed or deleted from, must offer neither again.
      if (shownPasts.has(keyOf(connection, id))) lookups[id] = { state: "gone" };
      const { [id]: _unnamed, ...names } = history.names;
      host.write(connection, { projects, lookups, names });
    },
    /** The connection's client is replaced: its requests are no one's. */
    drop(connection: string) {
      unpaged.delete(connection);
      const history = host.read(connection);
      if (Object.keys(history.projects).length) {
        const projects = Object.fromEntries(Object.entries(history.projects).map(([name, entry]) =>
          [name, { ...entry, paged: null, next: null, older: null, search: null }]));
        host.write(connection, { ...history, projects });
      }
      for (const [key, watch] of watches) {
        if (watch.connection !== connection) continue;
        watches.delete(key);
        stop(watch);
      }
      for (const [key, shown] of shownPasts) {
        if (shown.connection !== connection) continue;
        shownPasts.delete(key);
        leave(shown);
      }
      wantedNames.delete(connection);
      stopNames(connection);
    },
  };
}
