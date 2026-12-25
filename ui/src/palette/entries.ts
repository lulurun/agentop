/** What the command palette lists: the core's entries and the plugins', for every saved service, from what the app already has. */
import { create } from "zustand";
import type { Session } from "../api/client";
import type { components } from "../api/schema";
import { listedPast } from "../components/HistoryView";
import { selectedSession } from "../components/MainArea";
import type { Connection } from "../connections";
import { featuresFor, isProjectFeature, pluginOf, type FeatureId, type FeatureInfo } from "../features";
import { featureKey, keyHint } from "../hotkeys";
import { inputLocked } from "../inputLock";
import { areasKey, areaToggle, OVERLAYS, parseAreas, runLayoutAction } from "../layoutActions";
import { guarded } from "../plugins/guarded";
import { modeStore } from "../plugins/input/state";
import { pluginsFor, UI_PLUGINS } from "../plugins/registry";
import { linkWords, serviceNames } from "../serviceNames";
import { openLayouts, runUndo } from "../snapshots/state";
import { useUndo } from "../snapshots/restore";
import { useSaved } from "../snapshots/storage";
import { closeSession, deleteWords, isBusy, onBusy, pastKey, removePast, resumePast, resumeRefusal, stopKey, stopSession, stopWords } from "../sessionActions";
import {
  connectionClient, currentFeature, focusedPastId, layoutOf, panelsOf, sessionSummary, sessionTitle, sortedSessions, useApp, type AppState, type LinkState,
} from "../store";
import { visibleTab, type TabContent } from "../tabs";
import { fold, type Indexed } from "./search";
import type { Destination, PaletteItem, PaletteProject, PaletteService } from "./types";

export interface Entry extends PaletteItem {
  connection: string;
  /** What tells it apart from another of its name: its kind, project, service and state. */
  words: string;
}

type Item = PaletteItem | PaletteProject;

// ------------------------------------------------------------------ projects looked up on request

type CoreProject = components["schemas"]["CoreProject"];

/** Each service's open projects, once the person has asked for them, by the address they came from. */
const useProjects = create<{ found: Record<string, { url: string; projects: CoreProject[] }> }>(() => ({ found: {} }));

async function lookUpProjects(connection: Connection, signal: AbortSignal): Promise<CoreProject[]> {
  const all = await connectionClient(connection).request<CoreProject[]>("GET", "/core/projects", undefined, false, signal);
  const projects = all.filter((p) => p.state === "OPEN");
  if (!signal.aborted) useProjects.setState((s) => ({ found: { ...s.found, [connection.id]: { url: connection.url, projects } } }));
  return projects;
}

const projectsFound = (connection: Connection) => {
  const known = useProjects.getState().found[connection.id];
  return known?.url === connection.url ? known.projects : undefined;
};

// ------------------------------------------------------------------ recent choices

const RECENT_KEY = "agentop.paletteRecent";
const RECENT_KEPT = 30;
let recent: string[] | null = null;

function recents(): string[] {
  if (recent) return recent;
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(RECENT_KEY) ?? "[]");
    recent = Array.isArray(saved) ? saved.filter((id): id is string => typeof id === "string") : [];
  } catch {
    recent = [];
  }
  return recent;
}

/** A place gone to is listed before its equals next time. */
export function remember(id: string) {
  recent = [id, ...recents().filter((other) => other !== id)].slice(0, RECENT_KEPT);
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(recent));
  } catch {
    // Only a convenience.
  }
}

// ------------------------------------------------------------------ services

const isLinked = (link: LinkState | undefined) => link?.state === "connected" || link?.state === "reconnecting";

// ------------------------------------------------------------------ one service's sessions, projects and places

const STATUS_WORDS: Record<Session["status"], string> = { starting: "starting", running: "running", exited: "agent exited", failed: "failed" };

function sessionItems(connection: Connection, sessions: Record<string, Session>, features: FeatureInfo[], owners: Map<string, FeatureId>): Item[] {
  const items: Item[] = [];
  for (const session of sortedSessions(sessions)) {
    const project = session.project ?? "default";
    // As in the lists: only agentop's own, and a dialogue's two agents show in their dialogue.
    if (!session.managed || (session.readonly && project !== "default")) continue;
    const feature = project === "default" ? "sessions" : owners.get(project);
    const there = (feature: FeatureId): Destination => ({
      connection: connection.id, feature, project, content: { kind: "session", sessionId: session.id },
    });
    items.push({
      id: `session/${session.id}`,
      kind: "Session",
      name: sessionTitle(session),
      project: project === "default" ? "Sessions" : project,
      state: `${STATUS_WORDS[session.status] ?? session.status}${session.tool ? `, ${session.tool}` : ""}`,
      keywords: `${session.id} ${session.cwd} ${sessionSummary(session) ?? ""}`,
      stamp: String(session.created_at),
      ...(feature ? { to: there(feature) } : {
        // Nothing the app has says which feature the project is in.
        find: async (signal: AbortSignal) => {
          const owner = (await lookUpProjects(connection, signal)).find((p) => p.name === project)?.owner;
          const found = features.find((f) => f.plugin && f.plugin === owner && isProjectFeature(f.id));
          return found ? there(found.id) : `The project ${project} isn't open in any feature of this service, so its session can't be shown.`;
        },
      }),
    });
  }
  return items;
}

function placeItems(connection: Connection, features: FeatureInfo[], current: boolean, shown: FeatureId): Item[] {
  const id = connection.id;
  const places: Item[] = features.map((feature, index) => ({
    id: `feature/${feature.id}`,
    kind: "Feature",
    name: feature.label,
    state: current && feature.id === shown ? "shown now" : current ? featureKey(index) : undefined,
    to: { connection: id, feature: feature.id },
  }));
  places.push(
    { id: "new-session", kind: "Action", name: "New session", keywords: "start create agent", to: { connection: id, feature: "sessions", content: { kind: "new-session" } } },
    {
      id: "status", kind: "Page", name: "Status", keywords: "service restart stop update forget sign out clients default models plugins version",
      to: { connection: id, enter: () => useApp.getState().openStatus(id) },
    },
  );
  if (features.some((f) => f.plugin && isProjectFeature(f.id))) {
    const known = projectsFound(connection)?.length;
    places.push({
      id: "projects", kind: "Look up", name: "Look up all projects", keywords: "find load relay dialogues list",
      state: known === undefined ? "asks the service" : `${known} found, asks the service again`,
      find: async (signal) => void (await lookUpProjects(connection, signal)),
    });
  }
  return places;
}

// ------------------------------------------------------------------ what the buttons on screen do now

const baseName = (path: string) => path.split("/").filter(Boolean).pop() ?? path;

function tabWords(state: AppState, content: TabContent): string {
  if (content.kind === "session") return state.sessions[content.sessionId] ? sessionTitle(state.sessions[content.sessionId]) : "a session that is gone";
  if (content.kind === "file") return baseName(content.file.path);
  if (content.kind === "past") return listedPast(state.history.projects, content.historyId)?.name ?? "a past session";
  return content.kind === "plugin" ? "this view" : content.kind === "status" ? "Status" : "New session";
}

/** `docked`: the window is wide enough for both side panels beside the middle one. */
function shownActions(state: AppState, features: FeatureInfo[], docked: boolean): Item[] {
  const items: Item[] = [];
  const feature = currentFeature(state);
  const here = features.find((f) => f.id === feature);
  const panels = panelsOf(state);
  const action = (id: string, name: string, act: () => unknown, more: Partial<Item> = {}) => items.push({ id, kind: "Action", name, act, ...more });

  for (const side of ["left", "right"] as const) {
    const open = side === "left" ? panels.leftOpen : panels.rightOpen;
    const key = keyHint(side === "left" ? "1" : "0");
    if (here?.[side]) action(`${side}-panel`, `${open ? "Hide" : "Show"} the ${side} panel`, () => runLayoutAction({ do: `toggle-${side}` }), { state: key, stamp: String(open), keywords: "toggle" });
  }
  for (const area of ["left", "right"] as const) {
    const { showing, disabled } = areaToggle(parseAreas(areasKey(state)), area, docked, true);
    if (!disabled) {
      action(`${area}-area`, `${showing ? "Hide" : "Show"} the ${area} area`, () => runLayoutAction({ do: "toggle-area", area }), {
        state: keyHint(area === "left" ? "8" : "9"), stamp: String(showing), keywords: "toggle",
      });
    }
  }
  const tab = visibleTab(layoutOf(state));
  if (tab && !tab.pinned) {
    const name = tabWords(state, tab.content);
    action(`close-tab/${tab.id}`, `Close the tab of ${name}`, () => runLayoutAction({ do: "close-tab" }), {
      state: `${keyHint("L")}, a session keeps running`, stamp: JSON.stringify(tab.content),
    });
  }

  const pastId = focusedPastId(state);
  if (pastId) {
    const past = state.history.lookups[pastId]?.state === "gone" ? undefined : (listedPast(state.history.projects, pastId) ?? state.history.lookups[pastId]?.item);
    if (past) {
      const busy = isBusy(pastKey(past.id)) ? `${past.name} is being resumed or deleted already.` : undefined;
      const project = past.project === "default" ? "Sessions" : past.project;
      action(`resume/${past.id}`, `Resume ${past.name}`, () => resumePast(past), { project, state: "past session", stamp: String(past.last_active), off: busy ?? resumeRefusal(past, state) ?? undefined });
      action(`delete/${past.id}`, `Delete ${past.name}`, () => removePast(past), {
        project, state: "past session, asks first", stamp: String(past.last_active), off: busy, ask: { text: deleteWords(past), yes: "Delete for good", no: "Keep" },
      });
    }
    return items;
  }

  const session = selectedSession(state);
  if (!session?.managed) return items;
  const name = session.display_name;
  const project = session.project && session.project !== "default" ? session.project : "Sessions";
  const stamp = `${session.created_at} ${session.status}`;
  if (session.status === "running") {
    action(`stop/${session.id}`, `Stop ${name}`, () => stopSession(session.id, name), {
      project, state: "session, asks first", stamp, off: isBusy(stopKey(session.id)) ? `${name} is stopping already.` : undefined,
      ask: { text: stopWords(name), yes: `Stop ${name}`, no: "Cancel" },
    });
    const input = pluginsFor("terminal-input", state.plugins).some(({ info }) => info.id === "input");
    if (input && !session.readonly && !inputLocked(state.activeId, session)) {
      const bar = modeStore.snapshot() === "bar";
      action("input-bar", bar ? "Hide the input bar, to type in the terminal" : "Show the input bar", () => runLayoutAction({ do: "toggle-input" }), { state: keyHint("M"), stamp: String(bar) });
    }
  } else if (session.status === "exited" || session.status === "failed") {
    action(`close/${session.id}`, `Close ${name}`, () => closeSession(session.id), {
      project, state: "session, asks first", stamp,
      ask: { text: `Close ${name}? Its agent is no longer running. This removes its terminal.`, yes: `Close ${name}`, no: "Cancel" },
    });
  }
  return items;
}

/** The app's own, whatever the service. */
function appItems(state: AppState): Item[] {
  const items: Item[] = [
    { id: "settings", kind: "Page", name: "Settings", state: keyHint("7"), keywords: "appearance theme dark light font size terminal key preferences", act: () => useApp.getState().setDialog("settings") },
    { id: "add-service", kind: "Action", name: "Connect to a service", keywords: "add connection host", act: () => useApp.getState().setDialog("add-service") },
  ];
  items.push({ id: "layouts", kind: "Page", name: "Saved layouts", keywords: "restore rename delete snapshot workspace tabs", act: () => openLayouts() });
  if (isLinked(state.link)) items.push({ id: "save-layout", kind: "Action", name: "Save this layout…", keywords: "snapshot workspace tabs keep", act: () => openLayouts({ show: "save" }) });
  for (const item of useSaved.getState().list) {
    if (!("snapshot" in item)) continue;
    const { id, rev, name, savedAt } = item.snapshot;
    items.push({ id: `layout/${id}`, kind: "Saved layout", name: `Restore ${name}…`, state: `saved ${new Date(savedAt).toLocaleString()}, shows what it would do first`, keywords: "snapshot workspace tabs", stamp: rev, act: () => openLayouts({ show: "preview", id }) });
  }
  const { record } = useUndo.getState();
  if (record) items.push({ id: "undo-layout", kind: "Action", name: `Undo restoring ${record.name}`, keywords: "layout back revert", stamp: String(record.at), act: () => void runUndo() });
  const { link } = state;
  if (link.state === "failed" && ["unreachable", "stopped", "not_agentop"].includes(link.failure.kind)) {
    items.push({ id: "retry", kind: "Action", name: "Try to connect again", act: () => useApp.getState().retry() });
  }
  return items;
}

// ------------------------------------------------------------------ all of them

const PROJECT = 20, PLACE = 30, SESSION = 10, ACTION = 40, OTHER_SERVICE = 5;

function weight(item: Item): number {
  if (item.id.startsWith("session/")) return SESSION;
  if ("projectName" in item) return PROJECT;
  return item.act || item.ask ? ACTION : PLACE;
}

export interface Collected {
  entries: Indexed<Entry>[];
  byId: ReadonlyMap<string, Entry>;
}

export function collect(state: AppState = useApp.getState(), docked = window.innerWidth >= OVERLAYS): Collected {
  const names = serviceNames(state);
  const several = state.connections.length > 1;
  const entries: Indexed<Entry>[] = [];
  const ranks = new Map(recents().map((id, at) => [id, at]));

  const add = (connection: string, source: string, item: Item, off?: string, link = "") => {
    const id = JSON.stringify([connection, source, item.id]);
    const service = connection ? names[connection] : "";
    const words = [item.kind, item.project && `in ${item.project}`, several && service && item.kind !== "Service" && `on ${service}`, item.state, link && `service ${link}`].filter(Boolean).join(" · ");
    const entry: Entry = { ...item, id, connection, words, off: off || item.off };
    entries.push({
      entry,
      name: fold(entry.name),
      rest: fold(`${words} ${service} ${item.keywords ?? ""}`),
      order: ranks.has(id) ? ranks.get(id)! - RECENT_KEPT : weight(item) + (connection === state.activeId ? 0 : OTHER_SERVICE),
    });
  };

  for (const connection of state.connections) {
    const view = state.connectionViews.get(connection.id);
    const link = view?.link;
    const current = connection.id === state.activeId;
    const linked = isLinked(link);
    const words = linkWords(connection, link);
    // One not visited since the page opened connects when gone to, so what is known of it can be chosen.
    const reachable = linked || words === "not connected yet";
    const off = reachable ? undefined : `${names[connection.id]} is ${words}, so this can't be opened. Go to the service itself first.`;
    const sessions = view?.sessions ?? {};
    const features = linked ? featuresFor(view!.plugins) : [];
    const projects = projectsFound(connection) ?? [];
    const service: Omit<PaletteService, "projects"> = { connection: connection.id, sessions, current, linked };

    add(connection.id, "", {
      id: "service", kind: "Service", name: names[connection.id], state: [current && "shown now", words || "connected"].filter(Boolean).join(", "),
      keywords: `${connection.url} switch`, to: { connection: connection.id },
    });

    const owners = new Map<string, FeatureId>();
    const enabled = view?.pluginsLoaded ? new Set(view.plugins.filter((p) => p.state === "enabled").map((p) => p.id)) : null;
    for (const [plugin, ui] of Object.entries(UI_PLUGINS)) {
      if (!ui.palette || (enabled && !enabled.has(plugin))) continue;
      const source = ui.palette;
      const mine = projects.filter((p) => p.owner === plugin).map((p) => p.name);
      for (const item of guarded(plugin, "palette entries", () => source.items({ ...service, projects: mine }), [])) {
        if ("projectName" in item) owners.set(item.projectName, `plugin:${plugin}`);
        // An action is for the service shown, and not while it is out of touch.
        if (item.act && (!current || !linked)) continue;
        add(connection.id, plugin, item, off ?? (item.act && link?.state === "reconnecting" ? `${names[connection.id]} is reconnecting.` : undefined), words);
      }
    }
    for (const [feature, project] of Object.entries((state.scopes[connection.id] ?? {}) as Record<string, string>)) {
      if (pluginOf(feature as FeatureId) && !owners.has(project)) owners.set(project, feature as FeatureId);
    }
    for (const item of sessionItems(connection, sessions, features, owners)) add(connection.id, "", item, off, words);
    if (!linked) continue;
    for (const item of placeItems(connection, features, current, currentFeature(state))) add(connection.id, "", item);
    if (!current) continue;
    for (const item of shownActions(state, features, docked)) {
      const asks = !!item.ask || item.id.startsWith("resume/");
      add(connection.id, "", item, asks && link?.state === "reconnecting" ? `${names[connection.id]} is reconnecting.` : undefined);
    }
  }
  for (const item of appItems(state)) add("", "", item);

  // Two that every word leaves the same are told apart by their IDs.
  const same = new Map<string, Entry[]>();
  for (const { entry } of entries) {
    const key = `${entry.name}\n${entry.words}`;
    const twins = same.get(key);
    if (twins) twins.push(entry);
    else same.set(key, [entry]);
  }
  for (const twins of same.values()) {
    if (twins.length > 1) for (const entry of twins) entry.words += ` · ID ${(JSON.parse(entry.id) as string[])[2].replace(/^[a-z-]+\//, "")}`;
  }
  return { entries, byId: new Map(entries.map(({ entry }) => [entry.id, entry])) };
}

/** Tell when any of what `collect` reads may have changed. */
export function watchEntries(changed: () => void): () => void {
  const stops = [useApp.subscribe(changed), useProjects.subscribe(changed), useSaved.subscribe(changed), useUndo.subscribe(changed), onBusy(changed), modeStore.subscribe(changed)];
  for (const [plugin, ui] of Object.entries(UI_PLUGINS)) {
    const stop = guarded(plugin, "palette changes", () => ui.palette?.subscribe?.(changed), undefined);
    if (stop) stops.push(stop);
  }
  return () => stops.forEach((stop) => stop());
}
