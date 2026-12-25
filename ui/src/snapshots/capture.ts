/** The app as it stands, as a saved layout: IDs, paths and names, and what tells each from another that takes its name later. */
import { listedPast } from "../components/HistoryView";
import { connectionName } from "../connections";
import { featuresFor, type FeatureId } from "../features";
import { guarded } from "../plugins/guarded";
import { UI_PLUGINS } from "../plugins/registry";
import { connectionClient, isShown, layoutIn, projectOf, readWorkspace, useApp, type AppState, type ViewOwner } from "../store";
import { AREAS, type Group, type TabContent } from "../tabs";
import { addressOf, cleanLabel, MAX_SERVICES, MAX_VIEWS, SNAPSHOT_VERSION, type SavedArea, type SavedService, type SavedView, type Snapshot } from "./format";
import { askProjects, awayNow, type ProjectFact } from "./look";

export interface Captured {
  fresh: Omit<Snapshot, "id" | "rev" | "name">;
  /** What is not in it, and why. */
  left: string[];
}

/** Each feature of a service as this window shows it, with the project picked there. */
export function ownersOn(state: AppState, connection: string): ViewOwner[] {
  const at = { ...state, activeId: connection };
  return featuresFor(state.connectionViews.get(connection)?.plugins ?? []).slice(0, MAX_VIEWS)
    .map(({ id }) => ({ connection, feature: id, project: projectOf(at, id) }));
}

/** The services a save covers: those this window is connected to. The rest have tabs it hasn't seen. */
export function covered(state: AppState): { in: string[]; out: { id: string; why: string }[] } {
  const all = state.connections.map(({ id }) => ({ id, why: awayNow(id) }));
  return { in: all.filter((c) => !c.why).map((c) => c.id).slice(0, MAX_SERVICES), out: all.filter((c) => c.why) };
}

const projectOfFile = (content: TabContent) => (content.kind === "file" && content.file.source === "project" ? content.file.sessionId : undefined);

/** One service's part. `projects`: when each project was created, as the service just said. */
export function captureService(state: AppState, owners: ViewOwner[], serviceName: string, projects: Record<string, ProjectFact>): { service: SavedService; left: string[] } {
  const [{ connection }] = owners;
  const { sessions, plugins, history } = state.connectionViews.get(connection)!;
  const url = state.connections.find((c) => c.id === connection)!.url;
  const left: string[] = [];
  const kept: SavedService = {
    connection, ...addressOf(url), name: cleanLabel(serviceName), feature: "sessions", projects: {}, sessions: {}, views: [],
  };

  const useProject = (name: string): boolean => {
    if (name === "default") return true;
    const at = projects[name];
    if (typeof at !== "number") return false;
    kept.projects[name] = at;
    return true;
  };
  const useSession = (id: string): boolean => {
    const live = Object.hasOwn(sessions, id) ? sessions[id] : undefined;
    if (live && live.created_at === null) return false;
    const name = live?.display_name ?? listedPast(history.projects, id)?.name ?? history.lookups[id]?.item?.name ?? history.names[id]?.name ?? "";
    kept.sessions[id] = { name: cleanLabel(name), at: live ? live.created_at : null };
    return true;
  };
  /** Null when the tab can be kept, else what is wrong with it. */
  const refuse = (content: TabContent): string | null => {
    switch (content.kind) {
      case "session":
        return Object.hasOwn(sessions, content.sessionId) && useSession(content.sessionId) ? null : "a session that is gone";
      case "past":
        return useSession(content.historyId) ? null : "a past session";
      case "file": {
        const project = projectOfFile(content);
        if (project) return useProject(project) ? null : `a file of ${project}, a project the service said nothing of`;
        return useSession(content.file.sessionId) ? null : "a file of a session that is gone";
      }
      case "plugin": {
        const saved = UI_PLUGINS[content.plugin]?.feature?.views[content.view]?.saved;
        if (!saved) return `a tab of the ${plugins.find((p) => p.id === content.plugin)?.name ?? content.plugin} plugin that doesn't allow it`;
        const project = content.key ? guarded(content.plugin, "project of a view", () => saved.project?.(content.key!), "") : undefined;
        return project === undefined || (project && useProject(project)) ? null : `a tab of ${project || "a project"}, which the service said nothing of`;
      }
      default:
        return null;
    }
  };
  const area = (group: Group | null, label: string): SavedArea | null => {
    if (!group) return null;
    const allowed = group.tabs.map((tab) => {
      const why = refuse(tab.content);
      if (why) left.push(`${label}: ${why}`);
      return !why;
    });
    const tabs = group.tabs.filter((_, i) => allowed[i]).map(({ id, content }) => ({ id, content }));
    if (!tabs.length) return null;
    const at = Math.max(0, group.tabs.findIndex((tab) => tab.id === group.active));
    const near = [...group.tabs.keys()].filter((i) => allowed[i]).sort((a, b) => Math.abs(a - at) - Math.abs(b - at) || b - a)[0];
    return { open: !group.hidden, tabs, active: group.tabs[near].id };
  };

  const labels = new Map(featuresFor(plugins).map((f) => [f.id, f.label]));
  for (const { owner, view, selected } of readWorkspace(state, owners).views) {
    const label = `${labels.get(owner.feature) ?? owner.feature} on ${serviceName}`;
    if (owner.project && !useProject(owner.project)) {
      left.push(`${label}: the project ${owner.project}, which the service said nothing of`);
      continue;
    }
    const layout = layoutIn(state, owner);
    const [leftArea, rightArea] = AREAS.map((side) => area(layout[side], label));
    const { leftOpen, rightOpen, leftWidth, rightWidth, split } = view;
    const saved: SavedView = {
      feature: owner.feature, project: owner.project ?? null, leftOpen, rightOpen, leftWidth, rightWidth, split,
      left: leftArea, right: rightArea, focused: layout.focused,
      ...(selected && Object.hasOwn(sessions, selected) && useSession(selected) ? { selected } : {}),
    };
    kept.views.push(saved);
  }
  const shown: FeatureId = state.features[connection] ?? "sessions";
  if (labels.has(shown)) kept.feature = shown;
  return { service: kept, left };
}

/** Read what a save needs and this window may not have: the layouts of projects picked in features not shown, and when each project was made. */
export async function capture(names: Record<string, string>, signal: AbortSignal): Promise<Captured> {
  const app = useApp.getState;
  const { in: connections, out } = covered(app());
  const left = out.map(({ id, why }) => `${names[id]}, which ${why}`);
  const services: SavedService[] = [];
  const asked = await Promise.all(connections.map(async (id) => {
    const owners = ownersOn(app(), id);
    const client = connectionClient(app().connections.find((c) => c.id === id)!);
    const unread = new Set<string>();
    const wanted = new Set<string>();
    await Promise.all(owners.map(async (owner) => {
      if (!owner.project) return;
      const ready = app().projectViews[id]?.[owner.project]?.ready;
      if (!(ready && isShown(app(), owner)) && !(await app().loadLayout(id, owner.project))) unread.add(owner.project);
    }));
    for (const owner of owners) {
      if (owner.project) wanted.add(owner.project);
      for (const side of AREAS) {
        for (const { content } of layoutIn(app(), owner)[side]?.tabs ?? []) {
          const project = projectOfFile(content)
            ?? (content.kind === "plugin" && content.key ? guarded(content.plugin, "project of a view", () => UI_PLUGINS[content.plugin]?.feature?.views[content.view]?.saved?.project?.(content.key!), undefined) : undefined);
          if (project) wanted.add(project);
        }
      }
    }
    wanted.delete("default");
    return { id, owners, unread, projects: await askProjects(client, [...wanted], signal) };
  }));
  const state = app();
  for (const { id, owners, unread, projects } of asked) {
    const why = awayNow(id);
    // Picked or forgotten meanwhile: what is saved is one moment, and only what was asked about.
    const still = why ? [] : owners.filter((o) => projectOf({ ...state, activeId: id }, o.feature) === o.project && !(o.project && unread.has(o.project)));
    if (why) left.push(`${names[id]}, which ${why}`);
    else for (const project of unread) left.push(`${project === "default" ? "Sessions" : project} on ${names[id]}, whose layout couldn't be read`);
    if (!still.length) continue;
    const { service, left: more } = captureService(state, still, names[id] ?? connectionName(state.connections.find((c) => c.id === id)!), projects);
    services.push(service);
    left.push(...more);
  }
  const { panels } = readWorkspace(state, []);
  return {
    fresh: {
      version: SNAPSHOT_VERSION, savedAt: Date.now(),
      active: services.some((s) => s.connection === state.activeId) ? state.activeId : (services[0]?.connection ?? state.activeId),
      panels: panels!, services,
    },
    left,
  };
}
