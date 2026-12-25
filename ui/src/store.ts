import { createTerminalInput } from "./terminal/input";
import { closeTerminals, InputError, reconcileTerminals } from "./terminal/transport";
import { forgetTabs, tabTag } from "./terminal/pool";
import { useMemo } from "react";
import { create } from "zustand";
import { ApiError, ServiceClient, type ClientToken, type HistoryConversation, type HistoryItem, type PastPage, type PluginInfo, type Session, type ServiceInfo } from "./api/client";
import {
  checkConnection,
  mergeCredentials,
  credentialsFrom,
  EXPIRED,
  needsRenewal,
  RENEW_CHECK_MS,
  SIGNED_OUT,
  type ConnectFailure,
  type Connection,
} from "./connections";
import { platform } from "./platform";
import { loadSettings, saveSettings, type Settings } from "./settings";
import { createHistoryLoader, NO_HISTORY, type HistoryState } from "./pastSessions";
import { themeRuntime } from "./theme/runtime";
import * as tabs from "./tabs";
import type { Area, Layout, OpenMode, Tab, TabContent } from "./tabs";
import { guarded } from "./plugins/guarded";
import { UI_PLUGINS } from "./plugins/registry";
import { saveKey } from "./recovery";
import { FEATURE_KEY, FOLDED_KEY, LAYOUT_KEY, NO_PROJECT_KEY, SCOPES_KEY, SELECTED_KEY, SPLITS_KEY, TABS_KEY } from "./storageKeys";
import { FIXED_PROJECT, isKnownFeature, isProjectFeature, isStaleTab, pluginOf, featuresFor, type FeatureId } from "./features";
import { defaultView, fromFile, LayoutSync, sameView, toFile, withoutSizes, type ProjectView } from "./layoutfile";
import { createAgentop, type SessionRef, type SessionView, type Snapshot, type SnapshotState } from "./sdk";
import { TmuxSessionRegistry } from "./sessionRegistry";
import { clampSide, clampSplit, readSide, readSplit } from "./sizes";

const DEFAULT_PROJECT = "default";

/** A project's view, and whether its file has been read yet (or failed to be) since the page opened. */
export interface ProjectEntry extends ProjectView {
  ready: boolean;
}

export type LinkState =
  | { state: "connecting" }
  | { state: "connected"; service: ServiceInfo }
  | { state: "reconnecting"; service: ServiceInfo; socketBlocked?: boolean }
  | { state: "failed"; failure: ConnectFailure };

type Dialog = "add-service" | "settings" | "layouts" | null;

/** A view as it stands: its tabs, panels and sizes, and the session selected there. */
export interface ViewState {
  owner: ViewOwner;
  view: ProjectView;
  selected?: string;
}

/** Which service, features, projects, tabs and panels to show, set in one step (`applyWorkspace`) or read as they are (`readWorkspace`). */
export interface Workspace {
  /** Left as it is when not given. */
  activeId?: string;
  /** This browser's side panels, for a feature without a project. */
  panels?: BrowserPanels;
  /** The feature each service shows; null for its default. */
  features: Record<string, FeatureId | null>;
  /** The project a service's project features show; null for none. */
  scopes: Record<string, Partial<Record<FeatureId, string | null>>>;
  views: ViewState[];
}

interface ConnectionView {
  link: LinkState;
  sessions: Record<string, Session>;
  sessionState: SnapshotState;
  updatedAt: number | null;
  plugins: PluginInfo[];
  pluginsLoaded: boolean;
  history: HistoryState;
}

const EMPTY_VIEW: ConnectionView = {
  link: { state: "connecting" },
  sessions: {},
  sessionState: "disconnected",
  updatedAt: null,
  plugins: [],
  pluginsLoaded: false,
  history: NO_HISTORY,
};

function activeFields(view: ConnectionView) {
  const { link, sessions, sessionState, plugins, pluginsLoaded, history } = view;
  return { link, sessions, sessionsLoaded: sessionState === "ready", plugins, pluginsLoaded, history };
}

function sessionsFor(state: AppState, connection: string) {
  return connection === state.activeId ? state.sessions : state.connectionViews.get(connection)?.sessions ?? EMPTY_VIEW.sessions;
}

interface ConnectionRun {
  socket?: WebSocket;
  retry?: ReturnType<typeof setTimeout>;
  expiry?: ReturnType<typeof setTimeout>;
  batch?: ReturnType<typeof setTimeout>;
  events: Event[];
  pluginLoad?: object;
}

/** How many sessions the service lets be active at once. */
export function maxActive(state: Pick<AppState, "link">): number {
  const { link } = state;
  return (link.state === "connected" || link.state === "reconnecting" ? link.service.max_active_sessions : undefined) ?? 20;
}

/** The sessions that count towards the limit: the ones agentop started, unless their plugin says otherwise. */
/** Sessions counted against the service's limit, all of them or one project's. */
export function activeCount(sessions: Record<string, Session>, project?: string): number {
  return Object.values(sessions).filter(
    (s) => s.managed && s.counted !== false && (project === undefined || (s.project ?? "default") === project),
  ).length;
}

export interface AppState {
  connections: Connection[];
  activeId: string;
  connectionViews: ReadonlyMap<string, ConnectionView>;
  /** The feature shown, per connection. */
  features: Record<string, FeatureId>;
  settings: Settings;
  link: LinkState;
  sessions: Record<string, Session>;
  /** The connected service's plugins. Plugins differ by service, so this is reset on every switch. */
  plugins: PluginInfo[];
  /** The plugin list has come in since connecting, so a missing plugin feature is really missing. */
  pluginsLoaded: boolean;
  history: HistoryState;
  /** Selected session per connection: the focused tab's session. Session IDs are only unique within one service. */
  selected: Record<string, string>;
  /** The main area's tabs per connection, one layout per feature that isn't a project's, as Memory's. */
  layouts: Record<string, Partial<Record<FeatureId, Layout>>>;
  /** Per connection, the project each project feature shows; Sessions always shows `default`. */
  scopes: Record<string, Partial<Record<FeatureId, string>>>;
  /** Per connection and project: its tabs and panels, from its layout.json (docs/0_10_ui.md, Project layouts). */
  projectViews: Record<string, Record<string, ProjectEntry>>;
  /** The sessions' snapshot has come in since connecting, so a session missing from it is gone. */
  sessionsLoaded: boolean;
  leftOpen: boolean;
  rightOpen: boolean;
  /** This browser's side panel widths, for a feature without a project; undefined for the default. */
  leftWidth?: number;
  rightWidth?: number;
  /** The middle panel's split per connection, for each feature whose layout isn't a project's. */
  splits: Record<string, Partial<Record<FeatureId, number>>>;
  /** The panels' sections folded shut, by `Section` id. */
  folded: string[];
  switcherOpen: boolean;
  dialog: Dialog;
  /** The project New session starts its session in. */
  error: string | null;

  init(): Promise<void>;
  switchTo(id: string): void;
  retry(): void;
  /** Sign in with the service token. */
  setToken(token: string): void;
  /** Take a client token another way of signing in got (a login plugin), and connect with it. */
  signIn(token: ClientToken, client: ServiceClient, connection: string): void;
  /** Sign this app out of the active service, and revoke its client there. */
  signOut(): Promise<void>;
  setFeature(feature: FeatureId): void;
  /** Show a project in a project feature, its layout read again from its file; null for none. */
  setProject(feature: FeatureId, project: string | null): Promise<void>;
  setPluginEnabled(id: string, enabled: boolean): Promise<void>;
  updateSettings(changes: Partial<Settings>): void;
  /** The service was stopped on purpose, so don't keep trying to reach it. */
  markStopped(connection: string, client: ServiceClient): void;
  addConnection(connection: Connection): void;
  updateConnection(id: string, fields: Partial<Connection>): void;
  removeConnection(id: string): void;
  /** Show a session in Sessions, by default in the left area in place of the session shown. */
  select(sessionId: string, mode?: OpenMode, area?: Area): void;
  /** Open a tab in an area (docs/0_10_ui.md, Where tabs open) of the feature shown; a default-project session's tab always opens in Sessions. */
  openTab(content: TabContent, area: Area, mode?: OpenMode): void;
  /** Open a tab in one captured view (`ownerOf`), shown or not, for an action that awaited first; it never switches what is shown. */
  openTabIn(owner: ViewOwner, content: TabContent, area: Area, mode?: OpenMode): void;
  focusAreaIn(owner: ViewOwner, area: Area): void;
  /** Save a view's tabs as they now are: its fixed tabs in, and no second tab of a session one of them shows. */
  tidyIn(owner: ViewOwner): void;
  closeTabsIn(owner: ViewOwner, matches: (content: TabContent) => boolean): void;
  /** Close the tabs of a feature whose content matches. */
  closeTabs(feature: FeatureId, matches: (content: TabContent) => boolean): void;
  activateTab(feature: FeatureId, area: Area, tabId: string): void;
  closeTab(feature: FeatureId, area: Area, tabId: string): void;
  moveTab(feature: FeatureId, area: Area, tabId: string): void;
  focusArea(feature: FeatureId, area: Area): void;
  /** The feature shown: pick the active area's tab at a position. */
  activateTabAt(index: number): void;
  /** The feature shown: close the active area's tab. */
  closeActiveTab(): void;
  /** A list of the project's past sessions is on screen, until the returned function is called. */
  watchHistory(project: string): () => void;
  /** Load the shown project's list again: its sessions changed, or (`now`) the owner asked. */
  reloadHistory(project: string, now?: boolean): void;
  olderHistory(project: string): void;
  searchHistory(project: string, query: string, more?: boolean): void;
  clearHistorySearch(project: string): void;
  /** Ask the service about one past session, as a tab of it needs. */
  lookPast(id: string): void;
  /** A past session is on screen, until the returned function is called. */
  showPast(id: string): () => void;
  pastName(id: string): () => void;
  pastConversation(id: string, signal: AbortSignal): Promise<HistoryConversation>;
  /** A page of a search of a project's past sessions, for a view of its own (`HistorySection`'s stays as it is). */
  findPast(connection: string, project: string, query: string, cursor: string | null, signal: AbortSignal): Promise<PastPage>;
  /** Resume a past session; its tab becomes the new session's. */
  resumeHistory(item: HistoryItem): Promise<void>;
  /** Delete a past session's transcript from its tool, and close its tab. */
  removeHistory(item: HistoryItem): Promise<void>;
  toggleLeft(): void;
  toggleRight(): void;
  /** Shut or open an area of the shown feature's middle panel, keeping its tabs. */
  toggleArea(area: Area): void;
  /** The shown view's side panel width, in pixels. */
  setPanelWidth(side: "left" | "right", width: number): void;
  /** A feature's split: the left area's share of its middle panel. */
  setSplit(feature: FeatureId, share: number): void;
  setFolded(section: string, folded: boolean): void;
  setSwitcherOpen(open: boolean): void;
  setDialog(dialog: Dialog, project?: string): void;
  /** Connect to a service not visited yet, without showing it. */
  wake(id: string): void;
  /** Read a project's layout again without showing it. False when it couldn't be, or a save of it wouldn't be kept. */
  loadLayout(connection: string, project: string): Promise<boolean>;
  /** Show all of this at once. Starts, stops and closes no session. */
  applyWorkspace(change: Workspace): void;
  /** Open a service's Status tab in the feature shown, switching to that service first. */
  openStatus(id: string): void;
  setError(error: string | null): void;
  rememberSession(connection: string, client: ServiceClient, session: Session): boolean;
  pinRequest(source: SessionRef, destination: SessionRef, sourceClient: ServiceClient): RequestContext;
  /** Run an action against the service, showing any failure instead of throwing. */
  act<T>(action: (client: ServiceClient) => Promise<T>): Promise<T | undefined>;
}


/** A saved value that is an object, else empty: a hand-edited or damaged value loses only itself. */
function asObject(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function loadFolded(): string[] {
  try {
    const saved = JSON.parse(localStorage.getItem(FOLDED_KEY) ?? "[]");
    return Array.isArray(saved) ? saved.filter((s) => typeof s === "string") : [];
  } catch {
    return [];
  }
}
/** The chosen project per connection and feature. */
export function loadScopes(storage: Pick<Storage, "getItem"> = localStorage): AppState["scopes"] {
  try {
    const scopes: AppState["scopes"] = {};
    for (const [connection, byFeature] of Object.entries(asObject(JSON.parse(storage.getItem(SCOPES_KEY) ?? "null")))) {
      const kept = Object.fromEntries(Object.entries(asObject(byFeature)).filter(([, project]) => typeof project === "string"));
      if (Object.keys(kept).length) scopes[connection] = kept as AppState["scopes"][string];
    }
    return scopes;
  } catch {
    return {};
  }
}

type Layouts = AppState["layouts"];

/**
 * Saved tabs, per connection and feature. Tabs saved before features were
 * one layout per connection: those become the Sessions layout. Sessions' are read only
 * to move into the default project's layout.json; another project feature's held every
 * project's tabs at once, so they are dropped rather than given to any one project.
 */
export function parseLayouts(saved: Record<string, unknown>): Layouts {
  const result: Layouts = {};
  for (const [id, value] of Object.entries(saved ?? {})) {
    if (!value || typeof value !== "object") continue;
    if (Array.isArray((value as { groups?: unknown }).groups)) {
      const layout = tabs.parseLayout(value);
      if (layout) result[id] = { sessions: layout };
      continue;
    }
    const byFeature: Partial<Record<FeatureId, Layout>> = {};
    for (const [feature, layout] of Object.entries(value as Record<string, unknown>)) {
      if (!isKnownFeature(feature) || (feature !== "sessions" && isProjectFeature(feature))) continue;
      const parsed = tabs.parseLayout(layout);
      if (parsed) byFeature[feature as FeatureId] = tabs.closeWhere(parsed, isStaleTab);
    }
    result[id] = byFeature;
  }
  return result;
}

/** A project feature's tabs while it shows no project, as Status or the New dialogue wizard; kept apart from the old mixed ones. */

function loadLayouts(): Layouts {
  const read = (key: string) => {
    try {
      return JSON.parse(localStorage.getItem(key) ?? "{}");
    } catch {
      return {};
    }
  };
  const layouts = parseLayouts(read(TABS_KEY));
  for (const [id, byFeature] of Object.entries(asObject(read(NO_PROJECT_KEY)))) {
    for (const [feature, value] of Object.entries(asObject(byFeature))) {
      const layout = isKnownFeature(feature) && isProjectFeature(feature) && feature !== "sessions" ? tabs.parseLayout(value) : null;
      if (layout) layouts[id] = { ...layouts[id], [feature]: tabs.closeWhere(layout, isStaleTab) };
    }
  }
  return layouts;
}

function loadFeatures(): Record<string, FeatureId> {
  try {
    const saved = asObject(JSON.parse(localStorage.getItem(FEATURE_KEY) ?? "{}"));
    return Object.fromEntries(Object.entries(saved).filter(([, feature]) => typeof feature === "string")) as Record<string, FeatureId>;
  } catch {
    return {};
  }
}

/**
 * The feature shown for the active connection. One whose plugin is off, or
 * isn't on this service, falls back to Sessions once the plugin list is in.
 */
export function currentFeature(state: Pick<AppState, "features" | "activeId" | "plugins" | "pluginsLoaded">): FeatureId {
  const saved = state.features[state.activeId];
  const wanted = saved && isKnownFeature(saved) ? saved : "sessions";
  if (!pluginOf(wanted) || !state.pluginsLoaded) return wanted;
  return featuresFor(state.plugins).some((w) => w.id === wanted) ? wanted : "sessions";
}

/** The project a feature shows on the active connection: `default` for Sessions, the one picked for another project feature. */
export function projectOf(state: Pick<AppState, "scopes" | "activeId">, feature: FeatureId): string | undefined {
  return FIXED_PROJECT[feature] ?? (isProjectFeature(feature) ? state.scopes[state.activeId]?.[feature] : undefined);
}

/**
 * Where `selected` keeps a feature's selected session: Sessions' under the connection's ID, as before projects;
 * another project feature's per project, so one project's right panel never shows another's session.
 */
export function selectionKey(activeId: string, feature: FeatureId, project?: string): string {
  if (feature === "sessions") return activeId;
  if (project) return `${activeId}|${feature}|${project}`;
  // A project feature with none shown has a key of its own, not the one it once shared across its projects.
  return isProjectFeature(feature) ? `${activeId}|${feature}|` : `${activeId}|${feature}`;
}

/** The session a tab shows: its own, its file's, or the one a plugin's view stands for, as a Relay project's Paxton. */
export function tabSession(sessions: Record<string, Session>, content: TabContent): string | undefined {
  const own = tabs.sessionOf(content);
  if (own || content.kind !== "plugin" || !content.key) return own;
  const standsFor = UI_PLUGINS[content.plugin]?.feature?.views[content.view]?.session;
  return standsFor && guarded(content.plugin, "session of a view", () => standsFor(content.key!, sessions), undefined);
}

/**
 * The session the feature shown has selected: the one its right panel shows. A focused tab that stands
 * for a session selects whichever that is by now, or none.
 */
export function selectedId(state: Pick<AppState, "selected" | "activeId" | "features" | "plugins" | "pluginsLoaded" | "scopes"> & Partial<Pick<AppState, "sessions" | "layouts" | "projectViews">>): string | undefined {
  const feature = currentFeature(state);
  const project = projectOf(state, feature);
  if (project && state.sessions && state.projectViews && state.layouts) {
    const focused = tabs.focusedTab(layoutIn({ layouts: state.layouts, projectViews: state.projectViews }, { connection: state.activeId, feature, project }));
    const content = focused?.content;
    if (content?.kind === "plugin" && UI_PLUGINS[content.plugin]?.feature?.views[content.view]?.session) return tabSession(state.sessions, content);
  }
  return state.selected[selectionKey(state.activeId, feature, project)];
}

const narrow = () => typeof window !== "undefined" && window.innerWidth < 900;

/**
 * Whether the side panels are open: the shown project's, or this browser's own for a feature without one.
 * On a narrow screen they are overlays that start shut, so a project's file doesn't open them there.
 */
export function panelsOf(state: Pick<AppState, "scopes" | "activeId" | "projectViews" | "leftOpen" | "rightOpen" | "features" | "plugins" | "pluginsLoaded">): { leftOpen: boolean; rightOpen: boolean } {
  const project = projectOf(state, currentFeature(state));
  const view = project ? state.projectViews[state.activeId]?.[project] : undefined;
  return view?.ready && !narrow() ? view : state;
}

type PanelState = Pick<AppState, "scopes" | "activeId" | "projectViews" | "leftWidth" | "rightWidth" | "features" | "plugins" | "pluginsLoaded">;

/** The side panels' widths set for the view shown, the shown project's or this browser's; undefined for the default. */
export function widthsOf(state: PanelState): { leftWidth?: number; rightWidth?: number } {
  const project = projectOf(state, currentFeature(state));
  const view = project ? state.projectViews[state.activeId]?.[project] : undefined;
  return view?.ready ? view : state;
}

/** A feature's split on the active connection: its project's, or this browser's for a layout that isn't a project's. */
export function splitOf(state: Pick<AppState, "scopes" | "activeId" | "projectViews" | "splits">, feature: FeatureId): number | undefined {
  const project = projectOf(state, feature);
  if (project) return state.projectViews[state.activeId]?.[project]?.split;
  return state.splits[state.activeId]?.[feature];
}

/** One view: a feature on a connection, and the project it shows, if any. */
export interface ViewOwner {
  connection: string;
  feature: FeatureId;
  project?: string;
}

/** The view a feature shows now, by default the feature shown; captured before an await, so what follows lands there. */
export function ownerOf(state: Pick<AppState, "scopes" | "activeId" | "features" | "plugins" | "pluginsLoaded">, feature: FeatureId = currentFeature(state)): ViewOwner {
  return { connection: state.activeId, feature, project: projectOf(state, feature) };
}

/** What a view's tabs belong to: its project, or else its feature. */
export function viewOf({ feature, project }: ViewOwner): string {
  return project ? `project:${project}` : `feature:${feature}`;
}

/** The tabs of `before` that `after` no longer has, as their terminals know them. */
function closedTabs(connection: string, view: string, before: Layout | undefined, after: Layout | undefined): string[] {
  if (!before || before === after) return [];
  const ids = (layout: Layout) => tabs.areasOf(layout).flatMap(([, group]) => group.tabs.map((tab) => tab.id));
  const kept = new Set(after ? ids(after) : []);
  return ids(before).filter((id) => !kept.has(id)).map((id) => tabTag(connection, view, id));
}

/** That view is the one on screen. */
export function isShown(state: Pick<AppState, "scopes" | "activeId" | "features" | "plugins" | "pluginsLoaded">, owner: ViewOwner): boolean {
  return state.activeId === owner.connection && currentFeature(state) === owner.feature && projectOf(state, owner.feature) === owner.project;
}

/** A view's tabs, whether or not it is shown. */
export function layoutIn(state: Pick<AppState, "layouts" | "projectViews">, { connection, feature, project }: ViewOwner): Layout {
  const saved = project ? state.projectViews[connection]?.[project]?.layout : state.layouts[connection]?.[feature];
  return withFeaturePinned(saved, feature, project);
}

/** The feature's layout has been read, or there is none to read: until then its middle panel shows nothing. */
export function layoutReady(state: Pick<AppState, "scopes" | "activeId" | "projectViews">, feature: FeatureId): boolean {
  const project = projectOf(state, feature);
  return !project || !!state.projectViews[state.activeId]?.[project]?.ready;
}

/**
 * The feature a project's session opens in: Sessions for the default project's,
 * and the feature shown for another project's, which only its own feature lists.
 */
export function featureForProject(state: Pick<AppState, "features" | "activeId" | "plugins" | "pluginsLoaded">, project?: string | null): FeatureId {
  if (!project || project === "default") return "sessions";
  return currentFeature(state);
}

const EMPTY_LAYOUT = tabs.emptyLayout();

type LayoutState = Pick<AppState, "layouts" | "selected" | "activeId" | "features" | "plugins" | "pluginsLoaded" | "scopes" | "projectViews">;

/** A saved layout, or its default, with a plugin's required tabs restored. */
function withFeaturePinned(saved: Layout | undefined, feature: FeatureId, project?: string): Layout {
  if (feature === "sessions") return saved ?? EMPTY_LAYOUT;
  const layout = saved ?? EMPTY_LAYOUT;
  const home = homeTab(feature);
  let next = home ? withPinned(layout, home) : layout;
  for (const [area, tab] of project ? fixedTabs(feature, project) : []) next = withFixed(next, tab, area);
  return next;
}

const fixedSets = new Map<string, [Area, Tab][]>();

/** A plugin feature's fixed tabs for one project, from its UI's `fixed` views; the same objects each time. */
export function fixedTabs(feature: FeatureId, project: string): [Area, Tab][] {
  const plugin = pluginOf(feature);
  const fixed = plugin ? UI_PLUGINS[plugin]?.feature?.fixed : undefined;
  if (!plugin || !fixed) return [];
  const key = `${feature}\n${project}`;
  let found = fixedSets.get(key);
  if (!found) {
    found = tabs.AREAS.flatMap((area) => {
      const view = fixed[area];
      return view ? [[area, { id: `fixed-${view}`, content: { kind: "plugin", plugin, view, key: project }, pinned: true, fixed: true }] as [Area, Tab]] : [];
    });
    fixedSets.set(key, found);
  }
  return found;
}

/** The fixed tab of a view that stands for this session, so the session opens there rather than in a second tab. */
function fixedFor(owner: ViewOwner, sessions: Record<string, Session>, sessionId: string): [Area, Tab] | undefined {
  if (!owner.project) return undefined;
  return fixedTabs(owner.feature, owner.project).find(([, tab]) => tabSession(sessions, tab.content) === sessionId);
}

/** A layout less the session tabs its fixed tabs stand for, such as a Paxton's from before; the fixed tab takes their focus. */
function foldIntoFixed(layout: Layout, owner: ViewOwner, sessions: Record<string, Session>): Layout {
  let next = layout;
  for (const [area, tab] of owner.project ? fixedTabs(owner.feature, owner.project) : []) {
    const id = tabSession(sessions, tab.content);
    if (!id) continue;
    const shadow = (c: TabContent) => c.kind === "session" && c.sessionId === id;
    if (!tabs.areasOf(next).some(([, g]) => g.tabs.some((t) => shadow(t.content)))) continue;
    const focused = tabs.focusedTab(next);
    const wasShown = !!focused && shadow(focused.content);
    next = tabs.closeWhere(next, shadow);
    const kept = next[area]?.tabs.find((t) => tabs.sameContent(t.content, tab.content));
    if (!wasShown || !kept) continue;
    // Folding is the app's own doing: it opens no area the person hid.
    const group = next[area]!;
    next = group.hidden ? { ...next, [area]: { ...group, active: kept.id } } : tabs.activate(next, area, kept.id);
  }
  return next;
}

const fixedAdded = new WeakMap<Layout, WeakMap<Tab, Layout>>();

function withFixed(layout: Layout, fixed: Tab, area: Area): Layout {
  let byTab = fixedAdded.get(layout);
  if (!byTab) fixedAdded.set(layout, (byTab = new WeakMap()));
  let found = byTab.get(fixed);
  if (!found) byTab.set(fixed, (found = tabs.withFixedTab(layout, fixed, area)));
  return found;
}

/** These views as they stand, with the features, projects and panels around them: what `applyWorkspace` would put back. */
export function readWorkspace(state: AppState, owners: ViewOwner[]): Workspace {
  const connections = [...new Set(owners.map((o) => o.connection))];
  const { leftWidth, rightWidth } = state;
  // On a narrow screen the panels are overlays: what is saved is how they stand on a wide one.
  const { leftOpen, rightOpen } = narrow() ? savedPanels() ?? { leftOpen: true, rightOpen: true } : state;
  return {
    activeId: state.activeId,
    panels: { leftOpen, rightOpen, leftWidth, rightWidth },
    features: Object.fromEntries(connections.map((id) => [id, state.features[id] ?? null])),
    scopes: Object.fromEntries(connections.map((id) => [id, Object.fromEntries(owners
      .filter((o) => o.connection === id && !FIXED_PROJECT[o.feature] && isProjectFeature(o.feature))
      .map((o) => [o.feature, state.scopes[id]?.[o.feature] ?? null]))])),
    views: owners.map((owner) => {
      const { connection, feature, project } = owner;
      const entry = project ? state.projectViews[connection]?.[project] : undefined;
      const view: ProjectView = entry ?? { ...defaultView(), layout: state.layouts[connection]?.[feature] ?? EMPTY_LAYOUT, split: state.splits[connection]?.[feature] };
      return { owner, view, selected: state.selected[selectionKey(connection, feature, project)] };
    }),
  };
}

/** A feature's tabs on the active connection, by default the one shown: those of the project it shows, if it shows one. */
export function layoutOf(state: LayoutState, feature: FeatureId = currentFeature(state)): Layout {
  return layoutIn(state, ownerOf(state, feature));
}

const homeTabs = new Map<string, Tab>();

/** A plugin feature's pinned tab, from its UI's `home` view; the same object each time. */
function homeTab(feature: FeatureId): Tab | undefined {
  const plugin = pluginOf(feature);
  const view = plugin && UI_PLUGINS[plugin]?.feature?.home;
  if (!plugin || !view) return undefined;
  const key = `${plugin}:${view}`;
  if (!homeTabs.has(key)) homeTabs.set(key, { id: "home", content: { kind: "plugin", plugin, view }, pinned: true });
  return homeTabs.get(key);
}

const pinnedAdded = new WeakMap<Layout, WeakMap<Tab, Layout>>();

/** A layout with its pinned tab, the same object each time for the same layout, as selectors need. */
function withPinned(layout: Layout, pinned: Tab): Layout {
  let byTab = pinnedAdded.get(layout);
  if (!byTab) pinnedAdded.set(layout, (byTab = new WeakMap()));
  let found = byTab.get(pinned);
  if (!found) byTab.set(pinned, (found = tabs.withPinnedTab(layout, pinned)));
  return found;
}

/** The past session whose tab has focus in the feature shown, if one does. */
export function focusedPastId(state: LayoutState): string | undefined {
  const content = tabs.visibleTab(layoutOf(state))?.content;
  return content?.kind === "past" ? content.historyId : undefined;
}

function loadSelected(): Record<string, string> {
  try {
    const saved = asObject(JSON.parse(localStorage.getItem(SELECTED_KEY) ?? "{}"));
    return Object.fromEntries(Object.entries(saved).filter(([, id]) => typeof id === "string")) as Record<string, string>;
  } catch {
    return {};
  }
}

/** The side panels as this browser saved them, whatever the screen's width. */
function savedPanels(): { leftOpen: boolean; rightOpen: boolean } | null {
  try {
    const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) ?? "null");
    const panels = asObject(saved);
    return typeof panels.leftOpen === "boolean" && typeof panels.rightOpen === "boolean" ? { leftOpen: panels.leftOpen, rightOpen: panels.rightOpen } : null;
  } catch {
    return null;
  }
}

interface BrowserPanels {
  leftOpen: boolean;
  rightOpen: boolean;
  leftWidth?: number;
  rightWidth?: number;
}

function loadLayout(): BrowserPanels {
  const open = savedPanels();
  let widths: { leftWidth?: number; rightWidth?: number } = {};
  try {
    const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) ?? "null");
    widths = { leftWidth: readSide(asObject(saved).leftWidth), rightWidth: readSide(asObject(saved).rightWidth) };
  } catch {
    // The defaults.
  }
  return { ...(open && !narrow() ? open : { leftOpen: !narrow(), rightOpen: !narrow() }), ...widths };
}

function saveLayout({ leftOpen, rightOpen, leftWidth, rightWidth }: BrowserPanels) {
  try {
    saveKey(LAYOUT_KEY, JSON.stringify({ leftOpen, rightOpen, leftWidth, rightWidth }));
  } catch {
    // Only a convenience.
  }
}

function loadSplits(): AppState["splits"] {
  try {
    const saved = JSON.parse(localStorage.getItem(SPLITS_KEY) ?? "{}");
    const splits: AppState["splits"] = {};
    for (const [connection, features] of Object.entries(asObject(saved))) {
      for (const [feature, share] of Object.entries(asObject(features))) {
        const split = readSplit(share);
        if (split !== undefined) splits[connection] = { ...splits[connection], [feature]: split };
      }
    }
    return splits;
  } catch {
    return {};
  }
}

/** The service token is never saved: it only signs in, and is dropped once it has. */
function persist(connections: Connection[]) {
  platform.saveConnections(
    connections.filter((c) => !c.isHome || c.token || c.clientId).map(({ serviceToken: _, ...saved }) => saved),
  );
}

type Event =
  | { type: "snapshot"; sessions: Session[] }
  | { type: "session.upserted"; session: Session }
  | { type: "session.removed"; id: string }
  | { type: "plugins" }
  | { type: "plugin"; id: string; data: unknown };

const pluginListeners = new Map<string, Set<(data: unknown) => void>>();

/** Listen for one plugin's events from the active service. Returns a function that stops listening. */
export function onPluginEvent(id: string, listener: (data: unknown) => void): () => void {
  if (!pluginListeners.has(id)) pluginListeners.set(id, new Set());
  pluginListeners.get(id)!.add(listener);
  return () => pluginListeners.get(id)?.delete(listener);
}

function dispatchPluginEvent(id: string, data: unknown) {
  for (const listener of pluginListeners.get(id) ?? []) {
    try {
      listener(data);
    } catch (error) {
      console.error(`Plugin ${id} event listener failed`, error);
    }
  }
}

/** Events that aren't about sessions, including ones from a newer service, leave the list as it is. */
export function applyEvent(sessions: Record<string, Session>, event: Event): Record<string, Session> {
  switch (event.type) {
    case "snapshot":
      return Object.fromEntries(event.sessions.map((s) => [s.id, s]));
    case "session.upserted":
      return { ...sessions, [event.session.id]: event.session };
    case "session.removed": {
      const { [event.id]: _removed, ...rest } = sessions;
      return rest;
    }
    default:
      return sessions;
  }
}

const idKeys = new WeakMap<Record<string, Session>, string>();

/** The sessions' ids, sorted and joined: it changes only when a session comes or goes. Computed once per change. */
export function sessionIdsKey(sessions: Record<string, Session>): string {
  let key = idKeys.get(sessions);
  if (key === undefined) {
    key = Object.keys(sessions).sort().join("\n");
    idKeys.set(sessions, key);
  }
  return key;
}

export function sortedSessions(sessions: Record<string, Session>): Session[] {
  return Object.values(sessions).sort(
    (a, b) => (b.created_at ?? 0) - (a.created_at ?? 0) || a.id.localeCompare(b.id),
  );
}

/** External agents have no name of their own, so their conversation title is the best label. */
export function sessionTitle(session: Session): string {
  return session.managed ? session.display_name : (session.ai_title ?? session.display_name);
}

/**
 * What the session is about: the user's description, or else the agent's own
 * summary of the conversation, unless that is already the title.
 */
export function sessionSummary(session: Session): string | null {
  const description = session.description.trim();
  if (description) return description;
  const summary = session.ai_title?.trim();
  return summary && summary !== sessionTitle(session) ? summary : null;
}

export function activeConnection(state: Pick<AppState, "connections" | "activeId">): Connection {
  return state.connections.find((c) => c.id === state.activeId)!;
}

const clients = new Map<string, ServiceClient>();

export function connectionClient(connection: Connection): ServiceClient {
  const existing = clients.get(connection.id);
  if (existing) return existing;
  const client = new ServiceClient(connection.url, () => {
    if (clients.get(connection.id) !== client) return "";
    return useApp.getState().connections.find((c) => c.id === connection.id)?.token ?? "";
  });
  clients.set(connection.id, client);
  return client;
}

export function activeClient(state: Pick<AppState, "connections" | "activeId">): ServiceClient {
  return connectionClient(activeConnection(state));
}

export function useActiveClient(): ServiceClient {
  const connection = useApp(activeConnection);
  return useMemo(() => connection ? connectionClient(connection) : new ServiceClient("", ""), [connection]);
}

export interface RequestContext {
  readonly source: SessionRef;
  readonly destination: SessionRef;
  assertCurrent(): void;
}

const RETRY_MS = { first: 500, max: 10_000 };
/** How long session events are gathered before they are applied in one store change. */
const EVENT_BATCH_MS = 30;
/** The service answered but its socket refused this many times: something between them is blocking it. */
const BLOCKED_AFTER = 3;

export const useApp = create<AppState>((set, get) => {
  const runs = new Map<string, ConnectionRun>();

  function viewFor(id: string): ConnectionView {
    return get().connectionViews.get(id) ?? EMPTY_VIEW;
  }

  function updateView(id: string, changes: Partial<ConnectionView>) {
    const view = { ...viewFor(id), ...changes };
    set((state) => ({
      connectionViews: new Map(state.connectionViews).set(id, view),
      ...(id === state.activeId ? activeFields(view) : {}),
    }));
  }

  function clientFor(id: string): ServiceClient {
    const found = get().connections.find((c) => c.id === id);
    if (!found) throw new Error(`No connection ${id}`);
    return connectionClient(found);
  }

  const sync = new LayoutSync({
    read: (connection, project, signal) => clientFor(connection).projectLayout(project, signal),
    write: async (connection, project, file, keepalive) => {
      const client = clientFor(connection);
      try {
        await client.saveProjectLayout(project, file, keepalive);
      } catch (error) {
        const plain = error instanceof ApiError && error.status === 422 ? withoutSizes(file) : null;
        if (!plain || clients.get(connection) !== client) throw error;
        await client.saveProjectLayout(project, plain, keepalive);
      }
    },
  });
  /** Each project's first load since the page opened; an edit made before it is done waits for it. */
  const firstLoads = new Map<string, Promise<unknown>>();
  /** Projects whose file was read at least once, so what is shown came from it. */
  const everLoaded = new Set<string>();
  /** Each project's newest load: an earlier one that lands after it was asked for no longer decides anything. */
  const latestLoads = new Map<string, object>();
  /** Projects gone to whose file is still to be entered. */
  const toEnter = new Map<string, ViewOwner>();

  function setView(connection: string, project: string, view: ProjectEntry, edited: boolean) {
    const before = get().projectViews[connection]?.[project]?.layout;
    forgetTabs(closedTabs(connection, `project:${project}`, before, view.layout));
    set((s) => ({ projectViews: { ...s.projectViews, [connection]: { ...s.projectViews[connection], [project]: view } } }));
    if (edited) sync.edited(connection, project, toFile(view));
  }

  /** The view less tabs that can't show: a plugin's view it no longer has or that is off, a session that has gone. */
  function cleanView<V extends ProjectView>(view: V, connection: string): V {
    const app = get();
    const state = connection === app.activeId ? app : activeFields(viewFor(connection));
    const on = new Set(state.plugins.filter((p) => p.state === "enabled").map((p) => p.id));
    const gone = (content: TabContent) =>
      isStaleTab(content) ||
      (state.pluginsLoaded && content.kind === "plugin" && !on.has(content.plugin)) ||
      (state.sessionsLoaded && content.kind === "session" && !state.sessions[content.sessionId]);
    const layout = tabs.closeWhere(view.layout, gone);
    return layout === view.layout ? view : { ...view, layout };
  }

  /** Sessions' tabs and the panels as this browser kept them before layout.json, for the default project's first file. */
  function legacyView(connection: string): ProjectView | null {
    const state = get();
    const selected = state.selected[connection];
    const layout = state.layouts[connection]?.sessions ?? (selected ? tabs.open(tabs.emptyLayout(), { kind: "session", sessionId: selected }, "left") : null);
    if (!layout) return null;
    const panels = savedPanels() ?? { leftOpen: true, rightOpen: true };
    return { ...panels, layout };
  }

  function dropLegacy(connection: string) {
    const { sessions: _moved, ...rest } = get().layouts[connection] ?? {};
    saveLayouts({ ...get().layouts, [connection]: rest });
  }

  /** Read a project's layout.json and show it, unless changed here meanwhile; it lands on that connection's project only. False when it couldn't be read. */
  function loadProject(connection: string, project: string): Promise<boolean> {
    const key = `${connection}\n${project}`;
    const existing = get().projectViews[connection]?.[project];
    const client = clientFor(connection);
    const defaults = defaultView();
    const request = {};
    latestLoads.set(key, request);
    if (!existing) setView(connection, project, { ...defaults, ready: false }, false);
    const run = (async (): Promise<boolean> => {
      // Edits made while the file couldn't be read were made on the defaults, not on it: the file wins.
      if (!everLoaded.has(key)) sync.discard(connection, project);
      const result = await sync.load(connection, project);
      if (clients.get(connection) !== client) return false;
      const latest = latestLoads.get(key) === request;
      const now = get().projectViews[connection]?.[project] ?? { ...defaults, ready: false };
      /** Enter it, if the user is still in it: for good with what the newest load read, else only what is shown. */
      const arrive = (read: boolean) => {
        const owner = toEnter.get(key);
        if (!owner) return;
        if (latest) toEnter.delete(key);
        if (get().activeId !== connection || projectOf(get(), owner.feature) !== project) return;
        if (read && latest) enter(owner);
        else showEntered(owner);
      };
      if (result.kind === "failed") {
        // The service is away, or older and without the route: show what there is and save nothing.
        if (latest && !now.ready) setView(connection, project, { ...((project === DEFAULT_PROJECT && legacyView(connection)) || now), ready: true }, false);
        arrive(false);
        return false;
      }
      everLoaded.add(key);
      // A later load is on its way, so this one only fills a view that has nothing yet.
      const superseded = !latest && now.ready;
      if (result.kind === "stale") {
        sync.allowWrites(connection, project);
        if (!now.ready) {
          setView(connection, project, { ...now, ready: true }, false);
          arrive(true);
        } else if (latest) toEnter.delete(key);
        return true;
      }
      const parsed = fromFile(result.file);
      if (parsed === "newer") {
        sync.forbidWrites(connection, project);
        if (superseded) return false;
        setView(connection, project, { ...defaults, ready: true }, false);
        arrive(false);
        return false;
      }
      sync.allowWrites(connection, project);
      if (superseded) return true;
      const legacy = !parsed && result.file === null && project === DEFAULT_PROJECT ? legacyView(connection) : null;
      const read = parsed ?? legacy ?? defaults;
      const view = cleanView(read, connection);
      // Only the latest load writes: a save now would make the one behind it drop its newer file.
      const save = latest && (!!legacy || view !== read);
      if (!now.ready || save || !sameView(now, view)) setView(connection, project, { ...view, ready: true }, save);
      if (legacy && latest) dropLegacy(connection);
      arrive(true);
      return true;
    })();
    if (!existing?.ready) {
      firstLoads.set(key, run);
      void run.finally(() => {
        if (firstLoads.get(key) === run) firstLoads.delete(key);
      });
    }
    return run;
  }

  /** Change a project's view and save it. Before its file has first been read, the change waits for it. */
  function updateProject(connection: string, project: string, change: (view: ProjectView) => ProjectView, after?: (view: ProjectView) => void) {
    const entry = get().projectViews[connection]?.[project];
    if (!entry?.ready) {
      const client = clientFor(connection);
      const first = firstLoads.get(`${connection}\n${project}`) ?? loadProject(connection, project);
      void first.then(() => {
        if (clients.get(connection) === client) updateProject(connection, project, change, after);
      });
      return;
    }
    const next = change(entry);
    if (next === entry) return;
    setView(connection, project, { ...next, ready: true }, true);
    after?.(next);
  }

  /** Apply a change to every project view of the active connection that is showing its file's tabs. */
  function updateReadyViews(connection: string, change: (layout: Layout) => Layout) {
    for (const [project, entry] of Object.entries(get().projectViews[connection] ?? {})) {
      if (entry.ready) updateProject(connection, project, (view) => {
        const layout = change(view.layout);
        return layout === view.layout ? view : { ...view, layout };
      });
    }
  }

  /**
   * Select the session a view's focused tab stands for, which may be new since, as a Paxton that started:
   * the right panel keeps showing it after the focus moves to a tab of no session.
   */
  function followFocus(owner: ViewOwner) {
    const key = selectionKey(owner.connection, owner.feature, owner.project);
    const focused = tabs.focusedTab(layoutIn(get(), owner));
    const session = focused && tabSession(sessionsFor(get(), owner.connection), focused.content);
    if (session && get().selected[key] !== session) saveSelected({ ...get().selected, [key]: session });
  }

  /** Projects entered since the page opened, by connection, feature and project. */
  const entered = new Set<string>();

  /** A project with fixed tabs is entered with all its areas shown; they can be shut again after. */
  function enter(owner: ViewOwner) {
    if (!owner.project || fixedTabs(owner.feature, owner.project).length === 0) return;
    entered.add(`${owner.connection}\n${owner.feature}\n${owner.project}`);
    updateLayoutIn(owner, tabs.showAll);
    followFocus(owner);
  }

  /** The same on the cached view, unsaved: going there is no edit for the file, still to be read, to lose to. */
  function showEntered(owner: ViewOwner) {
    const { connection, feature, project } = owner;
    const view = project ? get().projectViews[connection]?.[project] : undefined;
    if (!project || !view?.ready || fixedTabs(feature, project).length === 0) return;
    const layout = tabs.showAll(view.layout);
    if (layout !== view.layout) setView(connection, project, { ...view, layout }, false);
    followFocus(owner);
  }

  /** Go into a project: its cached view at once, then as its file has it. */
  function goTo(owner: ViewOwner & { project: string }): Promise<unknown> {
    toEnter.set(`${owner.connection}\n${owner.project}`, owner);
    showEntered(owner);
    return loadProject(owner.connection, owner.project);
  }

  /** Read again the layouts on screen: Sessions' (always on the page) and the project feature's shown. */
  function loadVisible() {
    const state = get();
    void loadProject(state.activeId, DEFAULT_PROJECT);
    const feature = currentFeature(state);
    const owner = ownerOf(state, feature);
    const shown = owner.project;
    if (!shown || shown === DEFAULT_PROJECT) return;
    const first = !entered.has(`${owner.connection}\n${feature}\n${shown}`);
    // Entered once per page: a reconnect leaves the areas as they are.
    if (first) void goTo({ ...owner, project: shown });
    else void loadProject(state.activeId, shown);
  }

  function saveScopes(scopes: AppState["scopes"]) {
    set({ scopes });
    try {
      saveKey(SCOPES_KEY, JSON.stringify(scopes));
    } catch {
      // Only a convenience.
    }
  }

  /**
   * The feature a session's tab opens in. For another project's session in a project feature
   * showing some other project, that feature switches to the session's project first.
   */
  function featureForSession(project?: string | null): FeatureId | null {
    const feature = featureForProject(get(), project);
    const fixed = FIXED_PROJECT[feature];
    if (fixed && project && project !== fixed) {
      console.warn(`A session of ${project} isn't opened in ${feature}`);
      return null;
    }
    if (project && project !== DEFAULT_PROJECT && isProjectFeature(feature) && projectOf(get(), feature) !== project) {
      void get().setProject(feature, project);
    }
    return feature;
  }

  async function loadPlugins(id: string, run: ConnectionRun) {
    const request = {};
    run.pluginLoad = request;
    let plugins: PluginInfo[];
    try {
      plugins = await clientFor(id).plugins();
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 404)) return;
      plugins = [];
    }
    if (runs.get(id) !== run || run.pluginLoad !== request) return;
    updateView(id, { plugins, pluginsLoaded: true });
    closePluginTabs(id, plugins);
  }

  function closePluginTabs(id: string, plugins: PluginInfo[]) {
    const on = new Set(plugins.filter((p) => p.state === "enabled").map((p) => p.id));
    const state = get();
    const mine = state.layouts[id] ?? {};
    const off = (content: TabContent) => content.kind === "plugin" && !on.has(content.plugin);
    updateReadyViews(id, (layout) => tabs.closeWhere(layout, off));
    const next: Partial<Record<FeatureId, Layout>> = {};
    let changed = false;
    for (const [feature, layout] of Object.entries(mine) as [FeatureId, Layout][]) {
      const plugin = pluginOf(feature);
      if (plugin && !on.has(plugin)) {
        changed = true;
        continue;
      }
      const closed = tabs.closeWhere(layout, off);
      if (closed !== layout) changed = true;
      next[feature] = closed;
    }
    if (changed) saveLayouts({ ...state.layouts, [id]: next });
  }

  function saveLayouts(layouts: Layouts, selected = get().selected) {
    for (const [connection, byFeature] of Object.entries(get().layouts)) {
      for (const [feature, layout] of Object.entries(byFeature ?? {})) {
        forgetTabs(closedTabs(connection, `feature:${feature}`, layout, layouts[connection]?.[feature as FeatureId]));
      }
    }
    set({ layouts, selected });
    try {
      // A project's tabs are in its layout.json; Sessions' old ones stay here until they have moved there.
      const split = (noProject: boolean) =>
        Object.fromEntries(
          Object.entries(layouts).map(([id, byFeature]) => [
            id,
            Object.fromEntries(Object.entries(byFeature ?? {}).filter(([f]) => noProject === (f !== "sessions" && isProjectFeature(f as FeatureId)))),
          ]),
        );
      saveKey(TABS_KEY, JSON.stringify(split(false)));
      saveKey(NO_PROJECT_KEY, JSON.stringify(split(true)));
      saveKey(SELECTED_KEY, JSON.stringify(selected));
    } catch {
      // Only a convenience.
    }
  }

  function showFeature(feature: FeatureId) {
    const state = get();
    if (state.features[state.activeId] === feature) return;
    const leaving = projectOf(state, currentFeature(state));
    const entering = projectOf(state, feature);
    if (leaving && leaving !== entering) void sync.flush(state.activeId, leaving);
    if (entering) void loadProject(state.activeId, entering);
    const features = { ...state.features, [state.activeId]: feature };
    set({ features });
    try {
      saveKey(FEATURE_KEY, JSON.stringify(features));
    } catch {
      // Only a convenience.
    }
  }

  function queueEvent(id: string, run: ConnectionRun, event: Event) {
    run.events.push(event);
    run.batch ??= setTimeout(() => flushEvents(id, run), EVENT_BATCH_MS);
  }

  function flushEvents(id: string, run: ConnectionRun) {
    clearTimeout(run.batch);
    run.batch = undefined;
    const events = run.events.splice(0);
    if (runs.get(id) !== run) return;
    const view = viewFor(id);
    const full = events.findIndex((event) => event.type === "snapshot");
    if (full < 0 && view.sessionState !== "ready") return;
    const applied = full < 0 ? events : events.slice(full);
    const sessions = applied.reduce(applyEvent, view.sessions);
    if (sessions === view.sessions) return;
    updateView(id, { sessions, sessionState: "ready", updatedAt: Date.now() });
    if (full >= 0) {
      updateReadyViews(id, (layout) => tabs.closeWhere(layout, (c) => c.kind === "session" && !Object.hasOwn(sessions, c.sessionId)));
    }
    if (get().activeId === id) {
      const shown = ownerOf(get());
      if (shown.project && fixedTabs(shown.feature, shown.project).length && get().projectViews[id]?.[shown.project]?.ready) {
        updateLayoutIn(shown, (layout) => layout);
        followFocus(shown);
      }
    }
    for (const event of applied) {
      if (event.type !== "session.removed" || Object.hasOwn(sessions, event.id)) continue;
      updateReadyViews(id, (layout) => tabs.closeSession(layout, event.id));
      const state = get();
      for (const feature of Object.keys(state.layouts[id] ?? {}) as FeatureId[]) {
        if (!projectOf({ ...state, activeId: id }, feature)) {
          updateLayoutIn({ connection: id, feature }, (layout) => tabs.closeSession(layout, event.id));
        }
      }
    }
  }

  function closeLink(id: string) {
    const run = runs.get(id);
    runs.delete(id);
    if (!run) return;
    clearTimeout(run.retry);
    clearTimeout(run.expiry);
    clearTimeout(run.batch);
    run.socket?.close();
  }

  async function openEvents(id: string, run: ConnectionRun, service: ServiceInfo, delay = RETRY_MS.first, socketFailures = 0) {
    const retry = (failures: number) => {
      if (runs.get(id) !== run) return;
      clearTimeout(run.batch);
      run.batch = undefined;
      run.events.length = 0;
      run.socket = undefined;
      const { updatedAt } = viewFor(id);
      updateView(id, {
        link: { state: "reconnecting", service, socketBlocked: failures >= BLOCKED_AFTER },
        sessionState: updatedAt === null ? "not_loaded" : "stale",
      });
      run.retry = setTimeout(() => {
        if (runs.get(id) === run) void openEvents(id, run, service, Math.min(delay * 2, RETRY_MS.max), failures);
      }, delay);
    };

    const client = clientFor(id);
    const token = client.token;
    let url: string;
    try {
      url = await client.eventsUrl();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) await expire(id, client, token);
      retry(0);
      return;
    }
    if (runs.get(id) !== run) return;

    let ws: WebSocket;
    try {
      ws = new WebSocket(url);
    } catch {
      retry(socketFailures + 1);
      return;
    }
    run.socket = ws;
    const isCurrent = () => runs.get(id) === run && run.socket === ws;
    ws.onopen = () => {
      if (!isCurrent()) return;
      delay = RETRY_MS.first;
      socketFailures = 0;
      updateView(id, { link: { state: "connected", service } });
      void loadPlugins(id, run);
      if (get().activeId === id) loadVisible();
      void client.service().then((fresh) => {
        if (!isCurrent()) return;
        service = fresh;
        updateView(id, { link: { state: "connected", service: fresh } });
        const connection = get().connections.find((row) => row.id === id);
        if (connection && connection.label !== fresh.name) get().updateConnection(id, { label: fresh.name });
      }).catch(() => undefined);
    };
    ws.onmessage = (message) => {
      if (!isCurrent()) return;
      const event = JSON.parse(message.data) as Event;
      if (event.type === "plugins") void loadPlugins(id, run);
      else if (event.type === "plugin") {
        if (id === get().activeId) dispatchPluginEvent(event.id, event.data);
      } else queueEvent(id, run, event);
    };
    ws.onclose = (event) => {
      if (!isCurrent()) return;
      // The service closes every socket for a revoked or expired client with 4403.
      if (event.code === 4403) get().updateConnection(id, EXPIRED);
      else retry(socketFailures + 1);
    };
  }

  /**
   * Change one feature's tabs on the active connection, by default the one shown.
   * The feature's selected session follows its focused tab.
   */
  function updateLayout(change: (layout: Layout) => Layout, feature: FeatureId = currentFeature(get())) {
    updateLayoutIn(ownerOf(get(), feature), change);
  }

  /** Change the tabs of one view, whichever is shown now: what a delayed action uses, so it lands where it began. */
  function updateLayoutIn({ connection, feature, project }: ViewOwner, change: (layout: Layout) => Layout) {
    const state = get();
    const follow = (layout: Layout, selected: Record<string, string>) => {
      const key = selectionKey(connection, feature, project);
      const focused = tabs.focusedTab(layout);
      const session = focused && tabSession(sessionsFor(get(), connection), focused.content);
      if (session) selected[key] = session;
      else if (!focused) delete selected[key];
      return selected;
    };
    if (project) {
      updateProject(
        connection,
        project,
        (view) => {
          const before = withFeaturePinned(view.layout, feature, project);
          const layout = foldIntoFixed(change(before), { connection, feature, project }, sessionsFor(get(), connection));
          return layout === before ? view : { ...view, layout };
        },
        (view) => saveSelected(follow(view.layout, { ...get().selected })),
      );
      return;
    }
    const before = withFeaturePinned(state.layouts[connection]?.[feature], feature);
    const layout = change(before);
    if (layout === before) return;
    const layouts = { ...state.layouts, [connection]: { ...state.layouts[connection], [feature]: layout } };
    saveLayouts(layouts, follow(layout, { ...state.selected }));
  }

  /** Open a tab; a session that one of the view's fixed tabs stands for shows in that tab instead. */
  function openIn(owner: ViewOwner, layout: Layout, content: TabContent, area: Area, mode: OpenMode): Layout {
    const fixed = content.kind === "session" ? fixedFor(owner, sessionsFor(get(), owner.connection), content.sessionId) : undefined;
    return fixed ? tabs.open(layout, fixed[1].content, fixed[0]) : tabs.open(layout, content, area, mode);
  }

  function saveSelected(selected: Record<string, string>) {
    set({ selected });
    try {
      saveKey(SELECTED_KEY, JSON.stringify(selected));
    } catch {
      // Only a convenience.
    }
  }

  function togglePanel(side: "left" | "right") {
    const state = get();
    const project = projectOf(state, currentFeature(state));
    if (project && state.projectViews[state.activeId]?.[project]?.ready && !narrow()) {
      updateProject(state.activeId, project, (view) => (side === "left" ? { ...view, leftOpen: !view.leftOpen } : { ...view, rightOpen: !view.rightOpen }));
      return;
    }
    const panels = side === "left" ? { leftOpen: !state.leftOpen, rightOpen: state.rightOpen } : { leftOpen: state.leftOpen, rightOpen: !state.rightOpen };
    set(panels);
    saveLayout({ ...get(), ...panels });
  }

  function setPanelWidth(side: "left" | "right", px: number) {
    const state = get();
    const width = clampSide(px);
    const key = side === "left" ? "leftWidth" : "rightWidth";
    const project = projectOf(state, currentFeature(state));
    if (project && state.projectViews[state.activeId]?.[project]?.ready) {
      updateProject(state.activeId, project, (view) => (view[key] === width ? view : { ...view, [key]: width }));
      return;
    }
    if (state[key] === width) return;
    set({ [key]: width });
    saveLayout(get());
  }

  function setSplit(feature: FeatureId, value: number) {
    const state = get();
    const share = clampSplit(value);
    const connection = state.activeId;
    const project = projectOf(state, feature);
    if (project) {
      updateProject(connection, project, (view) => (view.split === share ? view : { ...view, split: share }));
      return;
    }
    if (state.splits[connection]?.[feature] === share) return;
    const splits = { ...state.splits, [connection]: { ...state.splits[connection], [feature]: share } };
    set({ splits });
    try {
      saveKey(SPLITS_KEY, JSON.stringify(splits));
    } catch {
      // Only a convenience.
    }
  }

  function updateConnections(connections: Connection[], preserveRun?: string) {
    const state = get();
    const byId = new Map(connections.map((connection) => [connection.id, connection]));
    const views = new Map(state.connectionViews);
    for (const before of state.connections) {
      const after = byId.get(before.id);
      if (!after || before.url !== after.url || before.clientId !== after.clientId || !!before.token !== !!after.token
        || (!after.token && before.serviceToken !== after.serviceToken)) {
        const client = clients.get(before.id);
        if (client) closeTerminals(client);
        history.drop(before.id);
        clients.delete(before.id);
        for (const key of toEnter.keys()) if (key.startsWith(`${before.id}\n`)) toEnter.delete(key);
        if (before.id !== preserveRun) closeLink(before.id);
        if (!after) views.delete(before.id);
        else views.set(before.id, {
          ...EMPTY_VIEW,
          link: after.token ? EMPTY_VIEW.link : { state: "failed", failure: { kind: after.clientId ? "expired" : "no_token" } },
        });
      }
    }
    const activeView = views.get(state.activeId);
    set({
      connections,
      connectionViews: views,
      ...(activeView !== state.connectionViews.get(state.activeId) ? activeFields(activeView ?? EMPTY_VIEW) : {}),
    });
    for (const before of state.connections) {
      const after = byId.get(before.id);
      const run = runs.get(before.id);
      if (run && after && (before.token !== after.token || before.expiresAt !== after.expiresAt)) scheduleExpiry(after, run);
    }
  }

  function scheduleExpiry(connection: Connection, run: ConnectionRun) {
    clearTimeout(run.expiry);
    const { id, token, expiresAt } = connection;
    if (!token || expiresAt === undefined) return;
    const delay = Math.max(0, expiresAt - Date.now());
    run.expiry = setTimeout(() => {
      if (runs.get(id) !== run) return;
      if (Date.now() < expiresAt) scheduleExpiry(connection, run);
      else void expire(id, clientFor(id), token);
    }, Math.min(delay, 2_147_483_647));
  }

  async function expire(id: string, client: ServiceClient, token: string) {
    await syncCredentials();
    // A request can be rejected after the token it used has already been renewed.
    if (!token || clients.get(id) !== client || client.token !== token) return;
    get().updateConnection(id, EXPIRED);
  }

  /** `quiet`: only looked at, so its CLIs' models aren't asked for until it is shown. */
  async function connect(target: Connection, quiet = false) {
    const { id } = target;
    closeLink(id);
    const run: ConnectionRun = { events: [] };
    runs.set(id, run);
    const previous = viewFor(id);
    updateView(id, { link: { state: "connecting" }, sessionState: previous.updatedAt === null ? "not_loaded" : "stale" });
    await syncCredentials({ id, run });
    if (runs.get(id) !== run) return;
    const connection = get().connections.find((c) => c.id === id)!;
    const result = await checkConnection(connection);
    if (runs.get(id) !== run) return;
    const current = get().connections.find((c) => c.id === id)!;
    if (current.token !== connection.token) {
      void connect(current);
      return;
    }
    const patch = { ...result.update, ...(result.ok ? { label: result.service.name } : {}) };
    if (Object.keys(patch).length) {
      const connections = get().connections.map((c) => c.id === id ? { ...c, ...patch } : c);
      updateConnections(connections, id);
      persist(connections);
    }
    const updated = get().connections.find((c) => c.id === id)!;
    scheduleExpiry(updated, run);
    if (!result.ok) {
      if (result.kind !== "unreachable" || !updated.token) {
        closeLink(id);
        updateView(id, { ...EMPTY_VIEW, link: { state: "failed", failure: result } });
      } else {
        updateView(id, {
          link: { state: "failed", failure: result },
          sessionState: viewFor(id).updatedAt === null ? "disconnected" : "stale",
        });
      }
      return;
    }
    // At app start and sign-in, not per reconnect: the client is new only when the sign-in is.
    if (!quiet || get().activeId === id) void clientFor(id).refreshCatalogueOnce();
    void openEvents(id, run, result.service);
    // Layouts also load when the metadata socket is blocked.
    if (get().activeId === id) loadVisible();
  }

  async function syncCredentials(connecting?: { id: string; run: ConnectionRun }) {
    const starting = new Map(get().connections.map((c) => [c.id, c]));
    const saved = await platform.loadConnections().catch(() => []);
    const before = get().connections;
    // A storage read can finish after a local sign-out or renewal.
    const unchanged = new Set(before.filter((c) => {
      const start = starting.get(c.id);
      return start && start.url === c.url && start.token === c.token && start.clientId === c.clientId && start.serviceToken === c.serviceToken;
    }).map((c) => c.id));
    const merged = mergeCredentials(before, saved.filter((c) => unchanged.has(c.id)));
    if (merged === before) return;
    const preserve = connecting && runs.get(connecting.id) === connecting.run ? connecting.id : undefined;
    updateConnections(merged, preserve);
    const active = activeConnection(get());
    if (active?.token && active.id !== preserve && viewFor(active.id).link.state === "connecting" && !runs.has(active.id)) {
      void connect(active);
    }
  }

  const history = createHistoryLoader({
    client: clientFor,
    isCurrent: (id, client) => clients.get(id) === client,
    read: (id) => viewFor(id).history,
    write: (id, next) => updateView(id, { history: next }),
    unauthorized: (id, client, token) => void expire(id, client, token),
  });

  async function renewOne(id: string) {
    const run = async () => {
      await syncCredentials();
      const connection = get().connections.find((c) => c.id === id);
      if (!connection || !needsRenewal(connection)) return;
      const client = clientFor(id);
      const token = client.token;
      try {
        const body = await client.renew();
        if (clients.get(id) === client && client.token === token) get().updateConnection(id, credentialsFrom(body));
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) void expire(id, client, token);
      }
    };
    // One tab renews, and the others take the new token from storage.
    const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
    if (locks) await locks.request(`agentop-renew:${id}`, run);
    else await run();
  }

  let renewing = false;
  /** Renew every saved service's token that is due, while the app is on screen. */
  async function renewDue() {
    if (renewing || document.visibilityState === "hidden") return;
    renewing = true;
    try {
      for (const connection of get().connections) {
        if (needsRenewal(connection)) await renewOne(connection.id);
      }
    } finally {
      renewing = false;
    }
  }

  let watching = false;

  function watchCredentials() {
    if (watching) return;
    watching = true;
    setInterval(() => void renewDue(), RENEW_CHECK_MS);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") void renewDue();
    });
    window.addEventListener("focus", () => void renewDue());
    // A layout edited in the last moment before the page goes is saved on the way out.
    window.addEventListener("pagehide", () => void sync.flushAll(undefined, true));
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") void sync.flushAll(undefined, true);
    });
    window.addEventListener("storage", (event) => {
      if (event.key === null || event.key === "agentop.connections") void syncCredentials();
      themeRuntime.handleStorage(event.key);
    });
  }

  return {
    connections: [],
    features: loadFeatures(),
    settings: loadSettings(),
    activeId: "",
    connectionViews: new Map(),
    ...activeFields(EMPTY_VIEW),
    selected: loadSelected(),
    layouts: loadLayouts(),
    scopes: loadScopes(),
    projectViews: {},
    ...loadLayout(),
    splits: loadSplits(),
    folded: loadFolded(),
    switcherOpen: false,
    dialog: null,
    error: null,

    async init() {
      const saved = await platform.loadConnections();
      const home = await platform.defaultConnection();
      let connections = saved;
      if (home) {
        const known = saved.find((c) => c.id === home.id);
        // The page's #token=, or the desktop app's local service.json, is the service token.
        const merged = { ...home, ...known, url: home.url, serviceToken: home.serviceToken || undefined };
        connections = [merged, ...saved.filter((c) => c.id !== home.id)];
      }
      persist(connections);
      const wanted = platform.loadActiveId();
      const activeId = connections.find((c) => c.id === wanted)?.id ?? connections[0]?.id ?? "";
      set({ connections, activeId });
      watchCredentials();
      if (activeId) await connect(activeConnection(get()));
      void renewDue();
    },

    switchTo(id) {
      const connection = get().connections.find((row) => row.id === id);
      if (!connection) return;
      const previous = get().activeId;
      if (id !== previous) void sync.flushAll(previous);
      platform.saveActiveId(id);
      const view = viewFor(id);
      set({ activeId: id, ...activeFields(view), switcherOpen: false, error: null });
      if (view.link.state === "connected" || view.link.state === "reconnecting") {
        void clientFor(id).refreshCatalogueOnce();
        loadVisible();
      } else if (!runs.has(id) || view.link.state === "failed") void connect(connection);
    },

    retry() {
      void connect(activeConnection(get()));
    },

    setToken(token) {
      const id = get().activeId;
      get().updateConnection(id, { ...SIGNED_OUT, serviceToken: token });
      void connect(activeConnection(get()));
    },

    signIn(token, client, id) {
      if (clients.get(id) !== client) return;
      get().updateConnection(id, credentialsFrom(token));
      const connection = get().connections.find((row) => row.id === id)!;
      void connect(connection);
    },

    async signOut() {
      const connection = activeConnection(get());
      const { id, url, clientId, token } = connection;
      get().updateConnection(id, SIGNED_OUT);
      if (clientId && token) await new ServiceClient(url, token).revokeClient(clientId).catch(() => undefined);
    },

    setFeature(feature) {
      showFeature(feature);
    },

    async setProject(feature, project) {
      if (!isProjectFeature(feature) || FIXED_PROJECT[feature]) return;
      const state = get();
      const connection = state.activeId;
      const leaving = projectOf(state, feature);
      if (leaving && leaving !== project) void sync.flush(connection, leaving);
      const { [feature]: _old, ...rest } = state.scopes[connection] ?? {};
      saveScopes({ ...state.scopes, [connection]: project ? { ...rest, [feature]: project } : rest });
      if (!project) return;
      await goTo({ connection, feature, project });
    },

    async setPluginEnabled(id, enabled) {
      const connection = get().activeId;
      const client = clientFor(connection);
      const updated = await get().act((client) => client.setPluginEnabled(id, enabled));
      if (updated && clients.get(connection) === client) {
        updateView(connection, { plugins: viewFor(connection).plugins.map((p) => p.id === id ? updated : p) });
      }
    },

    updateSettings(changes) {
      const settings = { ...get().settings, ...changes };
      const persisted = saveSettings(settings);
      themeRuntime.changeAppearance(settings.theme);
      if (!persisted && changes.theme !== undefined) themeRuntime.revert("Default restored. The Appearance preference could not be saved.");
      set({ settings });
    },


    markStopped(id, client) {
      if (clients.get(id) !== client) return;
      closeLink(id);
      updateView(id, { ...EMPTY_VIEW, link: { state: "failed", failure: { kind: "stopped" } } });
    },

    addConnection(connection) {
      const connections = [...get().connections, connection];
      persist(connections);
      set({ connections, dialog: null });
      get().switchTo(connection.id);
    },

    updateConnection(id, fields) {
      const connections = get().connections.map((c) => (c.id === id ? { ...c, ...fields } : c));
      persist(connections);
      updateConnections(connections);
    },

    removeConnection(id) {
      const connections = get().connections.filter((c) => c.id !== id);
      persist(connections);
      const { [id]: _layouts, ...layouts } = get().layouts;
      const { [id]: _feature, ...features } = get().features;
      const { [id]: _views, ...projectViews } = get().projectViews;
      const { [id]: _scopes, ...scopes } = get().scopes;
      updateConnections(connections);
      set({ features, projectViews });
      saveScopes(scopes);
      saveLayouts(layouts);
      if (get().activeId === id) {
        if (connections[0]) get().switchTo(connections[0].id);
        else set({ activeId: "" });
      }
    },

    select(sessionId, mode = "replace", area = "left") {
      const feature = featureForSession(get().sessions[sessionId]?.project);
      if (!feature) return;
      updateLayout((layout) => openIn(ownerOf(get(), feature), layout, { kind: "session", sessionId }, area, mode), feature);
      showFeature(feature);
    },

    openTab(content, area, mode = "replace") {
      const feature = content.kind === "session" ? featureForSession(get().sessions[content.sessionId]?.project) : currentFeature(get());
      if (!feature) return;
      updateLayout((layout) => openIn(ownerOf(get(), feature), layout, content, area, mode), feature);
      showFeature(feature);
    },
    openTabIn(owner, content, area, mode = "replace") {
      const project = content.kind === "session" ? sessionsFor(get(), owner.connection)[content.sessionId]?.project : undefined;
      if (owner.project && project && project !== owner.project) return;
      updateLayoutIn(owner, (layout) => openIn(owner, layout, content, area, mode));
    },
    tidyIn: (owner) => updateLayoutIn(owner, (layout) => layout),
    focusAreaIn: (owner, area) => updateLayoutIn(owner, (layout) => tabs.focusArea(layout, area)),
    closeTabsIn: (owner, matches) => updateLayoutIn(owner, (layout) => tabs.closeWhere(layout, matches)),
    closeTabs: (feature, matches) => updateLayout((layout) => tabs.closeWhere(layout, matches), feature),
    activateTab: (feature, area, tabId) => updateLayout((layout) => tabs.activate(layout, area, tabId), feature),
    closeTab: (feature, area, tabId) => updateLayout((layout) => tabs.close(layout, area, tabId), feature),
    moveTab: (feature, area, tabId) => updateLayout((layout) => tabs.moveToOther(layout, area, tabId), feature),
    focusArea: (feature, area) => updateLayout((layout) => tabs.focusArea(layout, area), feature),
    activateTabAt: (index) => updateLayout((layout) => tabs.activateAt(layout, index)),
    closeActiveTab: () => updateLayout((layout) => tabs.closeActive(layout)),

    watchHistory: (project) => history.watch(get().activeId, project),
    reloadHistory: (project, now) => history.changed(get().activeId, project, now ? 0 : undefined),
    olderHistory: (project) => history.older(get().activeId, project),
    searchHistory: (project, query, more) => history.search(get().activeId, project, query, more),
    clearHistorySearch: (project) => history.clearSearch(get().activeId, project),
    lookPast: (id) => history.look(get().activeId, id),
    showPast: (id) => history.show(get().activeId, id),
    pastName: (id) => history.name(get().activeId, id),
    pastConversation: (id, signal) => history.conversation(get().activeId, id, signal),
    findPast: (connection, project, query, cursor, signal) => history.find(connection, project, query, cursor, signal),

    async resumeHistory(item) {
      // The past session's tab is in the view shown now; the reply may come after another is.
      const owner = ownerOf(get());
      const created = await get().act((client) => client.resumeHistory(item.id));
      if (!created) return;
      const past = (content: TabContent) => content.kind === "past" && content.historyId === item.id;
      const session: TabContent = { kind: "session", sessionId: created.id };
      const into = owner.project && item.project && owner.project !== item.project ? null : owner;
      if (into) updateLayoutIn(into, (layout) => tabs.open(tabs.mapContent(layout, (c) => (past(c) ? session : c)), session, "left"));
      history.forget(owner.connection, item.id);
    },

    async removeHistory(item) {
      const owner = ownerOf(get(), "sessions");
      const client = clientFor(owner.connection);
      const done = await get().act((client) => client.deleteHistory(item.id));
      if (done === undefined || clients.get(owner.connection) !== client) return;
      updateLayoutIn(owner, (layout) => tabs.closeWhere(layout, (c) => c.kind === "past" && c.historyId === item.id));
      history.forget(owner.connection, item.id);
      history.changed(owner.connection, item.project, 0);
    },

    setPanelWidth,
    setSplit,
    toggleLeft: () => togglePanel("left"),
    toggleRight: () => togglePanel("right"),
    toggleArea(area) {
      const owner = ownerOf(get());
      if (owner.project) {
        // The person's choice stands: an entry still waiting on a read, or a reconnect's, must not show every area over it.
        toEnter.delete(`${owner.connection}\n${owner.project}`);
        entered.add(`${owner.connection}\n${owner.feature}\n${owner.project}`);
      }
      updateLayoutIn(owner, (layout) => tabs.toggleArea(layout, area));
    },

    setFolded(section, shut) {
      const folded = get().folded.filter((s) => s !== section).concat(shut ? [section] : []);
      set({ folded });
      try {
        saveKey(FOLDED_KEY, JSON.stringify(folded));
      } catch {
        // Only a convenience.
      }
    },

    setSwitcherOpen: (switcherOpen) => set({ switcherOpen }),
    setDialog: (dialog) => set({ dialog, switcherOpen: false }),
    wake(id) {
      const connection = get().connections.find((c) => c.id === id);
      if (connection && (!runs.has(id) || viewFor(id).link.state === "failed")) void connect(connection, true);
    },
    loadLayout: loadProject,
    applyWorkspace({ activeId, panels, features, scopes, views }) {
      const before = get();
      const selected = { ...before.selected };
      const layouts = { ...before.layouts };
      const splits = { ...before.splits };
      for (const { owner, view, selected: session } of views) {
        const { connection, feature, project } = owner;
        const key = selectionKey(connection, feature, project);
        if (session) selected[key] = session;
        else delete selected[key];
        const home = homeTab(feature);
        const pin = (group: tabs.Group | null) => group && { ...group, tabs: group.tabs.map((t) => (home && tabs.sameContent(t.content, home.content) ? { ...t, pinned: true } : t)) };
        const layout = { ...view.layout, left: pin(view.layout.left), right: pin(view.layout.right) };
        if (project) {
          // The areas are as asked for: entering the project must not show those that are hidden.
          toEnter.delete(`${connection}\n${project}`);
          entered.add(`${connection}\n${feature}\n${project}`);
          setView(connection, project, { ...view, layout, ready: true }, true);
        } else {
          layouts[connection] = { ...layouts[connection], [feature]: layout };
          const { [feature]: _old, ...others } = splits[connection] ?? {};
          splits[connection] = view.split === undefined ? others : { ...others, [feature]: view.split };
        }
      }
      saveLayouts(layouts, selected);
      const allScopes = { ...before.scopes };
      for (const [id, byFeature] of Object.entries(scopes)) {
        allScopes[id] = Object.fromEntries(Object.entries({ ...allScopes[id], ...byFeature }).filter(([, project]) => project)) as AppState["scopes"][string];
      }
      saveScopes(allScopes);
      const allFeatures = { ...before.features };
      for (const [id, feature] of Object.entries(features)) {
        if (feature) allFeatures[id] = feature;
        else delete allFeatures[id];
      }
      set({ features: allFeatures, splits, ...(panels ? { ...panels, ...(narrow() ? { leftOpen: false, rightOpen: false } : {}) } : {}) });
      if (panels) saveLayout(panels);
      try {
        saveKey(FEATURE_KEY, JSON.stringify(allFeatures));
        saveKey(SPLITS_KEY, JSON.stringify(splits));
      } catch {
        // Only a convenience.
      }
      if (activeId && activeId !== before.activeId) get().switchTo(activeId);
    },
    openStatus(id) {
      set({ switcherOpen: false, dialog: null });
      if (id !== get().activeId) get().switchTo(id);
      updateLayout((layout) => tabs.open(layout, { kind: "status" }, "left"));
    },
    setError: (error) => set({ error }),

    rememberSession(id, client, session) {
      if (clients.get(id) !== client || !client.token) return false;
      const { sessions, sessionState } = viewFor(id);
      updateView(id, {
        sessions: { ...sessions, [session.id]: session },
        ...(sessionState === "ready" ? { updatedAt: Date.now() } : {}),
      });
      return true;
    },

    pinRequest(source, destination, sourceClient) {
      if (clients.get(source.hostId) !== sourceClient) throw new Error(`Source client for ${source.hostId} has changed`);
      const pin = ({ hostId, sessionId }: SessionRef) => {
        const ref = Object.freeze({ hostId, sessionId });
        const view = viewFor(hostId);
        const session = Object.hasOwn(view.sessions, sessionId) ? view.sessions[sessionId] : undefined;
        const client = clients.get(hostId);
        if (view.sessionState !== "ready" || !session?.managed || !client) throw new Error(`Session ${hostId}/${sessionId} is unavailable`);
        const assertCurrent = () => {
          const current = viewFor(hostId);
          if (clients.get(hostId) !== client || current.sessionState !== "ready"
            || !Object.hasOwn(current.sessions, sessionId) || !current.sessions[sessionId].managed
            || current.sessions[sessionId].created_at !== session.created_at) {
            throw new Error(`Session ${hostId}/${sessionId} is no longer available`);
          }
        };
        return { ref, assertCurrent };
      };
      const from = pin(source);
      const to = pin(destination);
      return Object.freeze({
        source: from.ref,
        destination: to.ref,
        assertCurrent() {
          from.assertCurrent();
          to.assertCurrent();
        },
      });
    },

    async act(action) {
      const id = get().activeId;
      const client = clientFor(id);
      const token = client.token;
      const isShown = () => get().activeId === id && clients.get(id) === client;
      try {
        const result = await action(client);
        if (isShown()) set({ error: null });
        return clients.get(id) === client ? result : undefined;
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) void expire(id, client, token);
        else if (isShown()) set({ error: error instanceof Error ? error.message : String(error) });
        return undefined;
      }
    },
  };
});

const tmuxSessions = new TmuxSessionRegistry();
const pluginExports = {};

export const agentop = createAgentop(
  () => {
    const { connections, connectionViews } = useApp.getState();
    return Object.freeze(connections.map(({ id, label, alias }) => {
      const link = connectionViews.get(id)?.link;
      const name = link?.state === "connected" || link?.state === "reconnecting" ? link.service.name : label;
      const visibleAlias = alias?.trim();
      return Object.freeze({ id, name, ...(visibleAlias ? { alias: visibleAlias } : {}), connected: link?.state === "connected" });
    }));
  },
  (id): Snapshot<SessionView> => {
    const view = useApp.getState().connectionViews.get(id) ?? EMPTY_VIEW;
    const items = sortedSessions(view.sessions).filter((session) => session.managed && session.attachable).map((session): SessionView => {
      const running = session.status === "running";
      return Object.freeze({
        hostId: id,
        sessionId: session.id,
        name: sessionTitle(session),
        tool: session.tool,
        running,
        writable: running && session.attachable && !session.readonly,
        project: session.project ?? null,
      });
    });
    return Object.freeze({ state: view.sessionState, updatedAt: view.updatedAt, items: Object.freeze(items) });
  },
  tmuxSessions,
  createTerminalInput((target) => {
    const state = useApp.getState();
    const client = clients.get(target.hostId);
    const view = state.connectionViews.get(target.hostId);
    const session = view?.sessions[target.sessionId];
    if (!client || !client.token || view?.sessionState !== "ready" || !session?.managed || !session.attachable
      || session.readonly || session.status !== "running") throw new InputError("rejected", "Target session is unavailable or read-only");
    const pinned = state.pinRequest(target, target, client);
    return { client, tool: session.tool, assertCurrent: () => {
      pinned.assertCurrent();
      const current = useApp.getState().connectionViews.get(target.hostId);
      const row = current?.sessions[target.sessionId];
      if (!client.token || !row?.attachable || row.readonly || row.status !== "running") throw new InputError("rejected", "Target session is unavailable or read-only");
      for (const info of current?.plugins ?? []) {
        if (info.state !== "enabled") continue;
        const reason = UI_PLUGINS[info.id]?.terminalGuard?.(row);
        if (reason) throw new InputError("rejected", reason);
      }
    } };
  }),
  pluginExports,
);

const registeredViews = new Map<string, { view: ConnectionView; dispose: (() => void)[] }>();

export function refreshSessionRegistry(force = true): void {
  const { connectionViews } = useApp.getState();
  for (const [hostId, previous] of registeredViews) {
    if (!connectionViews.has(hostId)) {
      previous.dispose.forEach((dispose) => dispose());
      registeredViews.delete(hostId);
      tmuxSessions.reconcile(hostId, { state: "disconnected", items: [], updatedAt: null });
    }
  }
  for (const [hostId, view] of connectionViews) {
    const previous = registeredViews.get(hostId);
    if (!force && previous?.view === view) continue;
    previous?.dispose.forEach((dispose) => dispose());
    const dispose: (() => void)[] = [];
    const snapshot = agentop.getSessions(hostId);
    const client = clients.get(hostId);
    if (client && (snapshot.state === "ready" || snapshot.state === "disconnected")) {
      reconcileTerminals(client, new Set(Object.values(view.sessions).filter((session) => session.attachable).map((session) => session.id)), new Map(Object.values(view.sessions).map((session) => [session.id, session.created_at])));
    }
    tmuxSessions.reconcile(hostId, snapshot, new Map(Object.values(view.sessions).map((session) => [session.id, session.created_at])));
    if (snapshot.state !== "disconnected") {
      for (const session of Object.values(view.sessions)) {
        if (session.managed && session.attachable && (session.project ?? DEFAULT_PROJECT) === DEFAULT_PROJECT) {
          dispose.push(tmuxSessions.register({ hostId, sessionId: session.id, name: session.display_name, where: "Sessions" }));
        }
      }
      for (const info of view.plugins) {
        if (info.state !== "enabled") continue;
        const pluginEntries: (() => void)[] = [];
        try {
          const registrations = UI_PLUGINS[info.id]?.registerSessions?.(hostId, view.sessions) ?? [];
          for (const entry of registrations) {
            if (entry.hostId === hostId && view.sessions[entry.sessionId]?.attachable) pluginEntries.push(tmuxSessions.register(entry));
          }
          dispose.push(...pluginEntries);
        } catch {
          pluginEntries.forEach((unregister) => unregister());
        }
      }
    }
    registeredViews.set(hostId, { view, dispose });
  }
}

useApp.subscribe((state, previous) => {
  if (state.connectionViews !== previous.connectionViews) refreshSessionRegistry(false);
});
