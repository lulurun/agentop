/** What the services say now about what a saved layout names: asked only of them, only about that, and never for a transcript. */
import { ApiError, type PluginInfo, type ServiceClient, type Session } from "../api/client";
import { UI_PLUGINS } from "../plugins/registry";
import { linkWords } from "../serviceNames";
import { connectionClient, useApp } from "../store";
import { sessionOf, type FileRef } from "../tabs";
import { addressOf, type SavedService, type Snapshot } from "./format";

const ANSWER_MS = 10_000;
/** Folders listed and single files asked for at most, per service; the rest stay unknown. */
const MAX_FOLDERS = 20;
const MAX_FILES = 10;
const AT_ONCE = 4;
const NAMES_AT_ONCE = 100;

/** When a project was created, that there is none of its name, or that nobody could say. */
export type ProjectFact = number | "gone" | "unknown";
export type FileFact = "there" | "gone" | "unknown";

export interface ServiceFacts {
  /** Why nothing can be said about the service now; the rest is then empty. */
  away?: string;
  sessions: Record<string, Session>;
  plugins: PluginInfo[];
  projects: Record<string, ProjectFact>;
  /** The names of ended sessions the service keeps a record of, of those asked for; null when it couldn't be asked. */
  past: Record<string, string> | null;
  files: Record<string, FileFact>;
  /** Projects whose layout as it stands couldn't be read, so it could be neither kept for Undo nor written over. */
  unreadable: string[];
}

export type Facts = Record<string, ServiceFacts>;

export const nothingKnown = (away: string): ServiceFacts => ({ away, sessions: {}, plugins: [], projects: {}, past: null, files: {}, unreadable: [] });

export const fileKey = (file: FileRef) => JSON.stringify([file.source, file.sessionId, file.path]);

/** Every project a saved service's tabs and views need. */
export function projectsIn(service: SavedService): string[] {
  const names = new Set<string>();
  for (const view of service.views) {
    if (view.project) names.add(view.project);
    for (const { content } of [...(view.left?.tabs ?? []), ...(view.right?.tabs ?? [])]) {
      if (content.kind === "file" && content.file.source === "project") names.add(content.file.sessionId);
      if (content.kind === "plugin" && content.key) {
        const project = UI_PLUGINS[content.plugin]?.feature?.views[content.view]?.saved?.project?.(content.key);
        if (project) names.add(project);
      }
    }
  }
  names.delete("default");
  return [...names];
}

async function each<T>(items: T[], run: (item: T) => Promise<void>) {
  const queue = [...items];
  await Promise.all(Array.from({ length: Math.min(AT_ONCE, queue.length) }, async () => {
    for (let item = queue.shift(); item !== undefined; item = queue.shift()) await run(item);
  }));
}

/** `send` with a time to answer in; the signal ends it too. */
async function timed<T>(signal: AbortSignal, send: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  const stop = () => controller.abort();
  if (signal.aborted) stop();
  signal.addEventListener("abort", stop);
  const late = setTimeout(stop, ANSWER_MS);
  try {
    return await send(controller.signal);
  } finally {
    clearTimeout(late);
    signal.removeEventListener("abort", stop);
  }
}

/** The service itself said there is no such thing: a missing route answers a plain "Not Found", which says nothing of it. */
const saysNone = (error: unknown) => error instanceof ApiError && error.status === 404 && error.message !== "Not Found";

export async function askProjects(client: ServiceClient, names: string[], signal: AbortSignal): Promise<Record<string, ProjectFact>> {
  const found: Record<string, ProjectFact> = {};
  await each(names, async (name) => {
    try {
      const project = await timed(signal, (s) => client.request<{ created_at: number | null }>("GET", `/core/projects/${encodeURIComponent(name)}`, undefined, false, s));
      found[name] = project.created_at ?? "unknown";
    } catch (error) {
      found[name] = saysNone(error) ? "gone" : "unknown";
    }
  });
  return found;
}

async function askPast(client: ServiceClient, ids: string[], signal: AbortSignal): Promise<Record<string, string> | null> {
  const names: [string, string][] = [];
  try {
    for (let at = 0; at < ids.length; at += NAMES_AT_ONCE) {
      const found = await timed(signal, (s) => client.pastNames(ids.slice(at, at + NAMES_AT_ONCE), s));
      names.push(...found.map(({ id, name }): [string, string] => [id, name]));
    }
    return Object.fromEntries(names);
  } catch {
    return null;
  }
}

const split = (path: string): [folder: string, name: string] => {
  const at = path.lastIndexOf("/");
  return at < 0 ? ["", path] : [path.slice(0, at), path.slice(at + 1)];
};

const NO_FILE = "No such file or directory";

async function askFiles(client: ServiceClient, files: FileRef[], signal: AbortSignal): Promise<Record<string, FileFact>> {
  const facts: Record<string, FileFact> = Object.fromEntries(files.map((file) => [fileKey(file), "unknown"]));
  const root = (file: FileRef) => (file.source === "project"
    ? `project=${encodeURIComponent(file.sessionId)}`
    : `session=${encodeURIComponent(file.sessionId)}&source=${file.source}`);
  const folders = new Map<string, FileRef[]>();
  for (const file of files) {
    // A diff can be of a file that was deleted, and a transcript is in no folder that can be listed.
    if (file.view === "diff" || file.source === "transcript") continue;
    const query = `${root(file)}&path=${encodeURIComponent(split(file.path)[0])}`;
    folders.set(query, [...(folders.get(query) ?? []), file]);
  }
  const unlisted: FileRef[] = [];
  await each([...folders].slice(0, MAX_FOLDERS), async ([query, wanted]) => {
    try {
      const listing = await timed(signal, (s) => client.request<{ entries: { name: string }[] }>("GET", `/plugin/files/list?${query}`, undefined, false, s, "low"));
      const names = new Set(listing.entries.map((entry) => entry.name));
      for (const file of wanted) {
        if (names.has(split(file.path)[1])) facts[fileKey(file)] = "there";
        else unlisted.push(file);
      }
    } catch (error) {
      if (saysNone(error) && (error as ApiError).message === NO_FILE) for (const file of wanted) facts[fileKey(file)] = "gone";
    }
  });
  // A listing leaves out what git ignores, and the end of a very long folder.
  await each(unlisted.slice(0, MAX_FILES), async (file) => {
    try {
      await timed(signal, (s) => client.probe(`/plugin/files/content?${root(file)}&path=${encodeURIComponent(file.path)}`, s));
      facts[fileKey(file)] = "there";
    } catch (error) {
      if (saysNone(error) && (error as ApiError).message === NO_FILE) facts[fileKey(file)] = "gone";
    }
  });
  return facts;
}

/** Why a service can't be asked now, by what the app knows; empty when it can. */
export function awayNow(id: string): string {
  const state = useApp.getState();
  const connection = state.connections.find((c) => c.id === id);
  if (!connection) return "was removed from this app";
  const view = state.connectionViews.get(id);
  const words = linkWords(connection, view?.link);
  if (words) return words === "refused for now" || words === "can't be reached" ? words : `is ${words}`;
  return view?.sessionState === "ready" && view.pluginsLoaded ? "" : "hasn't answered yet";
}

/** Connected, with its sessions and plugins in, or why not. One not visited since the page opened is connected to. */
export async function reach(id: string, signal: AbortSignal): Promise<string> {
  const first = awayNow(id);
  if (!first) return "";
  const state = useApp.getState();
  const link = state.connectionViews.get(id)?.link.state;
  if (link === "reconnecting" || first.includes("removed") || first.includes("signed out")) return first;
  if (link !== "connected") state.wake(id);
  return new Promise((resolve) => {
    let stop = () => {};
    const end = () => {
      stop();
      clearTimeout(late);
      signal.removeEventListener("abort", end);
      resolve(awayNow(id));
    };
    const late = setTimeout(end, ANSWER_MS);
    signal.addEventListener("abort", end);
    stop = useApp.subscribe((now) => {
      const linkNow = now.connectionViews.get(id)?.link.state;
      if (!awayNow(id) || linkNow === "failed" || linkNow === "reconnecting" || !now.connections.some((c) => c.id === id)) end();
    });
  });
}

/** The saved service is still this connection, at this address. */
export function sameService(saved: Pick<SavedService, "connection" | "origin" | "path">): string {
  const connection = useApp.getState().connections.find((c) => c.id === saved.connection);
  if (!connection) return "was removed from this app (one added again counts as another)";
  const now = addressOf(connection.url);
  return now.origin === saved.origin && now.path === saved.path ? "" : "has another address now, so it may be another service";
}

/** The part the app knows by itself: as its events have it at this moment. */
export function knownNow(id: string): Pick<ServiceFacts, "sessions" | "plugins"> {
  const view = useApp.getState().connectionViews.get(id);
  return { sessions: view?.sessions ?? {}, plugins: view?.plugins ?? [] };
}

export const isSame = (service: SavedService, id: string, sessions: Record<string, Session>) => {
  const at = service.sessions[id]?.at;
  return at !== null && at !== undefined && Object.hasOwn(sessions, id) && sessions[id].created_at === at;
};

async function lookAt(service: SavedService, signal: AbortSignal): Promise<ServiceFacts> {
  const other = sameService(service);
  if (other) return nothingKnown(other);
  const away = await reach(service.connection, signal);
  if (away) return nothingKnown(away);
  const connection = useApp.getState().connections.find((c) => c.id === service.connection)!;
  const client = connectionClient(connection);
  const known = knownNow(service.connection);
  const contents = service.views.flatMap((view) => [...(view.left?.tabs ?? []), ...(view.right?.tabs ?? [])]).map((tab) => tab.content);
  const files = contents.flatMap((content) => (content.kind === "file" ? [content.file] : []));
  const ids = [...new Set(contents.flatMap((content) => {
    const id = content.kind === "past" ? content.historyId : content.kind === "unknown" ? undefined : sessionOf(content);
    return id && !isSame(service, id, known.sessions) ? [id] : [];
  }))];
  const [projects, past] = await Promise.all([
    askProjects(client, projectsIn(service), signal),
    ids.length ? askPast(client, ids, signal) : Promise.resolve<Record<string, string>>({}),
  ]);
  // Never through a name that something else has now: a file is asked for once what it is read through is known to be the same.
  const askable = files.filter((file) => (file.source === "project"
    ? file.sessionId === "default" || (projects[file.sessionId] !== undefined && projects[file.sessionId] === service.projects[file.sessionId])
    : isSame(service, file.sessionId, known.sessions) || !!past?.[file.sessionId]));
  const facts = await askFiles(client, askable, signal);
  // What Undo would put back, and what would close: from the files, since another client may have changed one.
  const unreadable: string[] = [];
  await Promise.all(service.views.map(async ({ project }) => {
    if (!project || (project !== "default" && (projects[project] === undefined || projects[project] !== service.projects[project])) || signal.aborted) return;
    if (!(await useApp.getState().loadLayout(service.connection, project))) unreadable.push(project);
  }));
  // It may have gone, or sessions ended, while it was asked.
  const after = awayNow(service.connection);
  return after ? nothingKnown(after) : { ...knownNow(service.connection), projects, past, files: facts, unreadable };
}

export async function look(snapshot: Snapshot, signal: AbortSignal): Promise<Facts> {
  const found = await Promise.all(snapshot.services.map(async (service): Promise<[string, ServiceFacts]> => [service.connection, await lookAt(service, signal)]));
  return Object.fromEntries(found);
}
