/** Restoring a saved layout and taking that back: every request first, then one change of the store. */
import { create } from "zustand";
import { defaultView, fromFile, toFile, type LayoutFile, type ProjectView } from "../layoutfile";
import { isKnownFeature, type FeatureId } from "../features";
import {
  connectionClient, fixedTabs, layoutIn, readWorkspace, sessionTitle, useApp, type ViewOwner, type Workspace,
} from "../store";
import { areasOf, closeWhere, type TabContent } from "../tabs";
import type { Snapshot } from "./format";
import { askProjects, awayNow, knownNow, look, reach, sameService, type Facts } from "./look";
import { plan, plannedOwners, samePlan, toWorkspace, type Plan } from "./plan";

const UNDO_KEY = "agentop.undoRestore";
const UNDO_VERSION = 1;

/** What stood before a restore, in this window: the same allowed fields as a project's `layout.json`, for each view that was changed. */
export interface UndoRecord {
  version: typeof UNDO_VERSION;
  /** The restored layout's name. */
  name: string;
  at: number;
  activeId?: string;
  panels?: Workspace["panels"];
  features: Workspace["features"];
  scopes: Workspace["scopes"];
  views: { owner: ViewOwner; file: LayoutFile; selected?: string }[];
  /** The tabs of each view before and right after, to tell those opened since. */
  known: string[][];
  services: { connection: string; origin: string; path: string; projects: Record<string, number> }[];
}

interface UndoState {
  record: UndoRecord | null;
  /** Kept in this page only: the browser refused to store it. */
  fragile: boolean;
}

const isObject = (value: unknown): value is Record<string, unknown> => !!value && typeof value === "object" && !Array.isArray(value);

function readUndo(): UndoState {
  try {
    const raw: unknown = JSON.parse(sessionStorage.getItem(UNDO_KEY) ?? "null");
    if (!isObject(raw) || raw.version !== UNDO_VERSION || typeof raw.name !== "string" || typeof raw.at !== "number") return { record: null, fragile: false };
    if (!isObject(raw.features) || !isObject(raw.scopes) || !Array.isArray(raw.views) || !Array.isArray(raw.known) || !Array.isArray(raw.services)) return { record: null, fragile: false };
    const usable = raw.known.length === raw.views.length && raw.known.every(Array.isArray)
      && raw.views.every((v) => isObject(v) && isObject(v.owner) && typeof v.owner.connection === "string" && typeof v.owner.feature === "string" && isKnownFeature(v.owner.feature) && isObject(fromFile(v.file)))
      && raw.services.every((s) => isObject(s) && typeof s.connection === "string" && isObject(s.projects));
    return { record: usable ? (raw as unknown as UndoRecord) : null, fragile: false };
  } catch {
    return { record: null, fragile: false };
  }
}

export const useUndo = create<UndoState>(readUndo);

function keepUndo(record: UndoRecord | null) {
  let fragile = false;
  try {
    // First, so a record that doesn't fit leaves none of an earlier restore behind.
    sessionStorage.removeItem(UNDO_KEY);
    if (record) sessionStorage.setItem(UNDO_KEY, JSON.stringify(record));
  } catch {
    fragile = !!record;
  }
  useUndo.setState({ record, fragile });
}

export const contentKey = (content: TabContent): string => {
  if (content.kind === "session") return JSON.stringify(["session", content.sessionId]);
  if (content.kind === "past") return JSON.stringify(["past", content.historyId]);
  if (content.kind === "plugin") return JSON.stringify(["plugin", content.plugin, content.view, content.key ?? null]);
  if (content.kind === "file") return JSON.stringify(["file", content.file.source, content.file.sessionId, content.file.path, content.file.view ?? null, content.file.repo ?? null, content.file.stage ?? null]);
  return JSON.stringify([content.kind]);
};
export const contentsOf = (view: Pick<ProjectView, "layout">) => areasOf(view.layout).flatMap(([, group]) => group.tabs.map((tab) => tab.content));

export type RestoreResult = { done: true } | { done: false; facts: Facts; plan: Plan } | { done: false; cancelled: true };

/** The facts with the part the app knows by itself brought up to this moment. */
const upToDate = (facts: Facts): Facts => Object.fromEntries(Object.entries(facts).map(([id, known]) => {
  if (known.away) return [id, known];
  const away = awayNow(id);
  return [id, away ? { ...known, away } : { ...known, ...knownNow(id) }];
}));

/**
 * Do what the preview said, or, when that is no longer so, nothing: the plan as it is now comes back to be looked at.
 * What stands now is kept for Undo before anything changes.
 */
export async function restore(snapshot: Snapshot, shown: Plan, signal: AbortSignal): Promise<RestoreResult> {
  const facts = await look(snapshot, signal);
  if (signal.aborted) return { done: false, cancelled: true };
  let now = plan(snapshot, facts);
  if (!samePlan(shown, now)) return { done: false, facts, plan: now };
  const app = useApp.getState;
  const owners = plannedOwners(now);
  const earlier = await earlierProjects(snapshot, owners, signal);
  if (signal.aborted) return { done: false, cancelled: true };
  const latest = upToDate(facts);
  now = plan(snapshot, latest);
  if (!samePlan(shown, now)) return { done: false, facts: latest, plan: now };

  const state = app();
  const change = toWorkspace(snapshot, now, state, latest, (owner) => layoutIn(state, owner));
  const before = readWorkspace(state, owners);
  keepUndo({
    version: UNDO_VERSION, name: snapshot.name, at: Date.now(),
    activeId: before.activeId, panels: before.panels, features: before.features, scopes: before.scopes,
    views: before.views.map(({ owner, view, selected }) => ({ owner, file: fileOf(view), selected })),
    known: change.views.map(({ view }, i) => [...new Set([...contentsOf(view), ...contentsOf(before.views[i].view)].map(contentKey))]),
    services: now.services.filter((s) => !s.out).map(({ connection }) => {
      const { origin, path, projects } = snapshot.services.find((s) => s.connection === connection)!;
      return { connection, origin, path, projects: { ...earlier[connection], ...projects } };
    }),
  });
  app().applyWorkspace(change);
  return { done: true };
}

/** When the projects shown now were made, where others will be: Undo goes back to them, not to others of their names. */
async function earlierProjects(snapshot: Snapshot, owners: ViewOwner[], signal: AbortSignal): Promise<Record<string, Record<string, number>>> {
  const { scopes } = readWorkspace(useApp.getState(), owners);
  return Object.fromEntries(await Promise.all(Object.entries(scopes).map(async ([connection, byFeature]) => {
    const saved = snapshot.services.find((s) => s.connection === connection)!.projects;
    const wanted = Object.values(byFeature).filter((project): project is string => !!project && !Object.hasOwn(saved, project));
    const found = await askProjects(connectionClient(useApp.getState().connections.find((c) => c.id === connection)!), wanted, signal);
    return [connection, Object.fromEntries(Object.entries(found).filter(([, at]) => typeof at === "number"))] as [string, Record<string, number>];
  })));
}

/** Read back once, so only `layout.json`'s own fields are in it. */
function fileOf(view: ProjectView): LayoutFile {
  const read = fromFile(toFile(view));
  return toFile(read && read !== "newer" ? read : defaultView());
}

export type UndoResult =
  /** Tabs opened since would close: asked first. */
  | { kind: "ask"; since: string[] }
  | { kind: "done"; notes: string[]; rest: boolean };

function nameOf(connection: string, content: TabContent): string {
  const session = content.kind === "session" ? knownNow(connection).sessions[content.sessionId] : undefined;
  if (session) return sessionTitle(session);
  if (content.kind === "file") return content.file.path.split("/").pop()!;
  return content.kind === "status" ? "Status" : content.kind === "new-session" ? "New session" : content.kind === "past" ? "a past session" : content.kind === "plugin" ? content.view : "a session";
}

/** Put back what stood before the last restore, on every service that can be reached. The rest waits for another Undo. */
export async function undo(confirmed: boolean, names: Record<string, string>, signal: AbortSignal): Promise<UndoResult> {
  const { record } = useUndo.getState();
  if (!record) return { kind: "done", notes: ["There is nothing to undo."], rest: false };
  const app = useApp.getState;
  const notes: string[] = [];
  const later = new Set<string>();
  const gone = new Set<string>();
  const skip = new Set<string>();
  const scopes = { ...record.scopes };
  const viewKey = (o: ViewOwner) => JSON.stringify([o.connection, o.feature, o.project ?? null]);
  await Promise.all(record.services.map(async (service) => {
    const { connection } = service;
    const name = names[connection] ?? "A service";
    const other = sameService(service);
    if (other) {
      gone.add(connection);
      notes.push(`${name} ${other}, so nothing was put back there.`);
      return;
    }
    const wait = (why: string) => {
      later.add(connection);
      notes.push(`${name} ${why}: undo again later for what was there.`);
    };
    const away = await reach(connection, signal);
    if (away) return wait(away);
    const views = record.views.filter((v) => v.owner.connection === connection && v.owner.project);
    const earlier = Object.entries(record.scopes[connection] ?? {}) as [FeatureId, string | null][];
    const wanted = [...new Set([...views.map((v) => v.owner.project!), ...earlier.flatMap(([, project]) => project ?? [])])].filter((project) => project !== "default");
    const client = connectionClient(app().connections.find((c) => c.id === connection)!);
    const facts = await askProjects(client, wanted, signal);
    if (wanted.some((project) => facts[project] === "unknown")) return wait("didn't say whether its projects are still the same");
    for (const { owner } of views) {
      if (owner.project !== "default" && facts[owner.project!] !== service.projects[owner.project!]) {
        skip.add(viewKey(owner));
        notes.push(`The project ${owner.project} on ${name} is gone or another now, so its tabs weren't put back.`);
      }
    }
    for (const [feature, project] of earlier) {
      if (!project || facts[project] === service.projects[project]) continue;
      scopes[connection] = { ...scopes[connection], [feature]: null };
      if (!views.some((v) => v.owner.project === project)) notes.push(`The project ${project} on ${name}, shown before, is gone or another now.`);
    }
    const read = await Promise.all(views.filter((v) => !skip.has(viewKey(v.owner))).map((v) => app().loadLayout(connection, v.owner.project!)));
    if (read.includes(false)) wait("couldn't give its layouts as they are now");
  }));
  if (signal.aborted) return { kind: "done", notes: [], rest: true };

  const state = app();
  const here = (connection: string) => !later.has(connection) && !gone.has(connection);
  const doable = record.views.map((v, i) => ({ ...v, known: record.known[i] })).filter((v) => here(v.owner.connection) && !skip.has(viewKey(v.owner)));
  const since = doable.flatMap(({ owner, known }) => {
    const own = owner.project ? fixedTabs(owner.feature, owner.project).map(([, tab]) => contentKey(tab.content)) : [];
    return areasOf(layoutIn(state, owner)).flatMap(([, group]) => group.tabs)
      .filter((tab) => !tab.pinned && !known.includes(contentKey(tab.content)) && !own.includes(contentKey(tab.content))).map((tab) => nameOf(owner.connection, tab.content));
  });
  if (since.length && !confirmed) return { kind: "ask", since };

  let ended = 0;
  const only = <T,>(byConnection: Record<string, T>, wanted: (id: string) => boolean) => Object.fromEntries(Object.entries(byConnection).filter(([id]) => wanted(id)));
  const change: Workspace = {
    ...(record.activeId && record.activeId !== state.activeId && here(record.activeId) && state.connections.some((c) => c.id === record.activeId) ? { activeId: record.activeId } : {}),
    panels: record.panels,
    features: only(record.features, here) as Record<string, FeatureId | null>,
    scopes: only(scopes, here),
    views: doable.map(({ owner, file, selected }) => {
      const view = fromFile(file) as ProjectView;
      const { sessions } = knownNow(owner.connection);
      // The app closes the tab of a session that ends; one that ended since is not brought back.
      const layout = closeWhere(view.layout, (c) => {
        const lost = c.kind === "session" && !Object.hasOwn(sessions, c.sessionId);
        if (lost) ended++;
        return lost;
      });
      return { owner, view: { ...view, layout }, selected: selected && Object.hasOwn(sessions, selected) ? selected : undefined };
    }),
  };
  if (ended) notes.push(`${ended === 1 ? "A session has" : `${ended} sessions have`} ended since: look in History.`);
  const rest = record.views.map((v, i) => ({ v, known: record.known[i] })).filter(({ v }) => later.has(v.owner.connection));
  app().applyWorkspace(change);
  keepUndo(rest.length ? {
    ...record,
    panels: undefined,
    activeId: record.activeId && later.has(record.activeId) ? record.activeId : undefined,
    features: only(record.features, (id) => later.has(id)) as UndoRecord["features"],
    scopes: only(record.scopes, (id) => later.has(id)),
    views: rest.map(({ v }) => v),
    known: rest.map(({ known }) => known),
    services: record.services.filter((s) => later.has(s.connection)),
  } : null);
  return { kind: "done", notes, rest: rest.length > 0 };
}
