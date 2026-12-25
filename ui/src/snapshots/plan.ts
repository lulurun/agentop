/** What restoring a saved layout would do, from the layout and what the services say (`look.ts`); and that as one change of the store. */
import { pluginTabLabel } from "../components/Workbench";
import { featuresFor, isProjectFeature, pluginOf, type FeatureId } from "../features";
import { pluginsFor, UI_PLUGINS } from "../plugins/registry";
import { layoutIn, type AppState, type ViewOwner, type ViewState, type Workspace } from "../store";
import { AREAS, areasOf, newTabId, sameContent, settle, type Area, type Group, type Layout, type TabContent } from "../tabs";
import type { SavedArea, SavedService, SavedTab, SavedView, Snapshot } from "./format";
import { fileKey, isSame, nothingKnown, type Facts, type ServiceFacts } from "./look";

/** `out`: not opened. `unsure`: opened, though it couldn't be checked, and its tab says what it finds. */
export type Verdict = "opens" | "past" | "unsure" | "out";

export interface PlanTab {
  area: Area;
  kind: string;
  name: string;
  verdict: Verdict;
  why: string;
  /** What to open; none for `out`. */
  content?: TabContent;
  active: boolean;
}

export interface PlanView {
  feature: FeatureId;
  label: string;
  project: string | null;
  /** Why this view stays as it is now. */
  out?: string;
  tabs: PlanTab[];
  hidden: Area[];
}

export interface PlanService {
  connection: string;
  /** With its address when another in the snapshot has the same name. */
  name: string;
  /** Why everything on this service stays as it is now. */
  out?: string;
  feature: FeatureId;
  views: PlanView[];
}

export interface Plan {
  services: PlanService[];
  /** The service shown afterwards; undefined for the one shown now. */
  active?: string;
  counts: Record<Verdict, number>;
  /** Tabs in views that are left as they are. */
  untouched: number;
}

const baseName = (path: string) => path.split("/").filter(Boolean).pop() ?? path;

function describe(service: SavedService, { content }: SavedTab): { kind: string; name: string } {
  const named = (id: string) => service.sessions[id]?.name || id;
  switch (content.kind) {
    case "session": return { kind: "Session", name: named(content.sessionId) };
    case "past": return { kind: "Past session", name: named(content.historyId) };
    case "file": {
      const from = content.file.source === "project" ? content.file.sessionId : named(content.file.sessionId);
      return { kind: content.file.view === "diff" ? "Changes" : "File", name: `${baseName(content.file.path)} (${from})` };
    }
    case "status": return { kind: "Page", name: "Status" };
    case "new-session": return { kind: "Page", name: "New session" };
    case "plugin": return { kind: "View", name: UI_PLUGINS[content.plugin]?.feature?.views[content.view] ? pluginTabLabel(content.plugin, content.view, content.key).label : `${content.plugin} ${content.view}` };
    default: return { kind: "Tab", name: `“${content.was}”` };
  }
}

function pluginOff(id: string, facts: ServiceFacts): string {
  const info = facts.plugins.find((p) => p.id === id);
  if (!info) return `The service has no ${id} plugin now.`;
  return info.state === "enabled" ? "" : `The ${info.name} plugin is off.`;
}

/** Why a project isn't the one saved, or can't be told to be. */
function projectOut(name: string, service: SavedService, facts: ServiceFacts): string {
  if (name === "default") return "";
  const saved = Object.hasOwn(service.projects, name) ? service.projects[name] : undefined;
  const now = facts.projects[name];
  if (now === "gone") return `The project ${name} was closed or deleted.`;
  if (now === undefined || now === "unknown" || saved === undefined) return `It isn't known whether ${name} is still the same project: the service didn't say.`;
  return now === saved ? "" : `Another project is called ${name} now.`;
}

type Outcome = Pick<PlanTab, "verdict" | "why" | "content">;
const out = (why: string): Outcome => ({ verdict: "out", why });

function judge(content: SavedTab["content"], service: SavedService, facts: ServiceFacts): Outcome {
  switch (content.kind) {
    case "unknown":
      return out("This version of the app has no such kind of tab, or can't read this one.");
    case "status":
    case "new-session":
      return { verdict: "opens", why: "", content };
    case "session": {
      const id = content.sessionId;
      if (isSame(service, id, facts.sessions)) {
        const { status } = facts.sessions[id];
        return { verdict: "opens", why: status === "exited" ? "Its agent has quit." : status === "failed" ? "It failed to start." : "", content };
      }
      if (Object.hasOwn(facts.sessions, id)) return out("Another session has its ID now.");
      const past: TabContent = { kind: "past", historyId: id };
      if (!facts.past) return { verdict: "unsure", why: "It has ended. Whether a past session is kept isn't known: the service didn't say. Its tab will.", content: past };
      if (!Object.hasOwn(facts.past, id)) return out("It has ended, and the service has no record of it.");
      return { verdict: "past", why: "It has ended: opens as a past session, with Resume there for you.", content: past };
    }
    case "past":
      if (Object.hasOwn(facts.sessions, content.historyId)) return out("A running session has its ID now.");
      if (!facts.past) return { verdict: "unsure", why: "Whether it is still kept isn't known: the service didn't say. Its tab will.", content };
      return Object.hasOwn(facts.past, content.historyId) ? { verdict: "opens", why: "", content } : out("It was deleted: the service has no record of it.");
    case "file": {
      const { file } = content;
      if (!pluginsFor("file-viewer", facts.plugins).length) return out("The File viewer plugin is off.");
      if (file.source === "project") {
        const gone = projectOut(file.sessionId, service, facts);
        if (gone) return out(gone);
      } else if (!isSame(service, file.sessionId, facts.sessions)) {
        if (Object.hasOwn(facts.sessions, file.sessionId)) return out("Another session has the ID of the one it was read through.");
        if (facts.past && !Object.hasOwn(facts.past, file.sessionId)) return out("The session it was read through is gone.");
      }
      if (file.view === "diff") return { verdict: "opens", why: "Shows the changes as they are now.", content };
      const fact = facts.files[fileKey(file)] ?? "unknown";
      if (fact === "gone") return out("The file is gone.");
      return fact === "there" ? { verdict: "opens", why: "", content } : { verdict: "unsure", why: "Whether the file is still there isn't known. Its tab will say.", content };
    }
    case "plugin": {
      const off = pluginOff(content.plugin, facts);
      if (off) return out(off);
      const view = UI_PLUGINS[content.plugin]?.feature?.views[content.view];
      if (!view) return out("This version of the app no longer has this view.");
      const project = content.key ? view.saved?.project?.(content.key) : undefined;
      const gone = project ? projectOut(project, service, facts) : "";
      return gone ? out(gone) : { verdict: "opens", why: "", content };
    }
  }
}

function viewOut(view: SavedView, service: SavedService, facts: ServiceFacts): string {
  const plugin = pluginOf(view.feature);
  if (plugin) {
    const off = pluginOff(plugin, facts);
    if (off) return off;
    if (!featuresFor(facts.plugins).some((f) => f.id === view.feature)) return "This version of the app no longer has this feature.";
  }
  if (view.feature === "sessions" ? view.project !== "default" : !!view.project && !isProjectFeature(view.feature)) return "It names a project this feature can't show.";
  const gone = view.project ? projectOut(view.project, service, facts) : "";
  if (gone) return gone;
  return view.project && facts.unreadable.includes(view.project) ? "Its layout as it is now couldn't be read, so it could not be put back by Undo." : "";
}

function planView(view: SavedView, service: SavedService, facts: ServiceFacts): PlanView {
  const plugin = pluginOf(view.feature);
  const reason = viewOut(view, service, facts);
  const tabs = AREAS.flatMap((area) => (view[area]?.tabs ?? []).map((tab): PlanTab => ({
    area, ...describe(service, tab), ...(reason ? out("") : judge(tab.content, service, facts)), active: view[area]!.active === tab.id,
  })));
  return {
    feature: view.feature,
    label: plugin ? featuresFor(facts.plugins).find((f) => f.id === view.feature)?.label ?? (UI_PLUGINS[plugin]?.feature?.label || plugin) : "Sessions",
    project: view.project,
    ...(reason ? { out: reason } : {}),
    tabs,
    hidden: AREAS.filter((area) => view[area] && !view[area].open),
  };
}

export function plan(snapshot: Snapshot, facts: Facts): Plan {
  const hosts = snapshot.services.map((service) => `${service.name} (${service.origin.replace(/^https?:\/\//, "")})`);
  const services = snapshot.services.map((service, at): PlanService => {
    const alone = snapshot.services.every((other) => other === service || other.name !== service.name);
    const twin = hosts.filter((host) => host === hosts[at]).length > 1 ? `, ${at + 1}` : "";
    const known = facts[service.connection] ?? nothingKnown("hasn't been asked");
    return {
      connection: service.connection, name: alone ? service.name : `${hosts[at]}${twin}`, feature: service.feature,
      ...(known.away ? { out: known.away } : {}),
      views: service.views.map((view) => planView(view, service, known)),
    };
  });
  const counts: Plan["counts"] = { opens: 0, past: 0, unsure: 0, out: 0 };
  let untouched = 0;
  for (const service of services) {
    for (const view of service.views) {
      if (service.out || view.out) untouched += view.tabs.length;
      else for (const tab of view.tabs) counts[tab.verdict]++;
    }
  }
  return { services, active: services.find((s) => s.connection === snapshot.active && !s.out)?.connection, counts, untouched };
}

/** Views the plan changes. */
export const plannedOwners = (made: Plan): ViewOwner[] => made.services.flatMap((service) => (service.out ? [] : service.views
  .filter((view) => !view.out)
  .map((view) => ({ connection: service.connection, feature: view.feature, project: view.project ?? undefined }))));

/** What the preview promised of each thing, to compare a later look with. */
function promises(made: Plan): Map<string, { what: string; words: string }> {
  const lines = new Map<string, { what: string; words: string }>();
  for (const service of made.services) {
    lines.set(service.connection, { what: service.name, words: service.out ?? "can be used again" });
    if (service.out) continue;
    for (const [at, view] of service.views.entries()) {
      const key = `${service.connection} ${at}`;
      lines.set(key, { what: `${view.label}${view.project && view.project !== "default" ? `, ${view.project}` : ""} on ${service.name}`, words: `: ${view.out ?? "It can be restored again."}` });
      if (view.out) continue;
      view.tabs.forEach((tab, i) => lines.set(`${key} ${i}`, { what: tab.name, words: `: ${tab.why || "It can be opened."}` }));
    }
  }
  return lines;
}

/** What a later look found otherwise, in words. What is new only because its service or view came back is not repeated. */
export function changesSince(before: Plan, now: Plan): string[] {
  const old = promises(before);
  return [...promises(now)].filter(([key, { words }]) => old.has(key) && old.get(key)!.words !== words)
    .map(([, { what, words }]) => `${what}${words.startsWith(":") ? "" : " "}${words}`);
}

/** Whether a later look would do anything else than this plan. */
export const samePlan = (a: Plan, b: Plan) => JSON.stringify([...promises(a)]) === JSON.stringify([...promises(b)]);

/** How many tabs now open where the plan puts others would close. */
export function closing(made: Plan, state: AppState): number {
  return made.services.flatMap((service) => (service.out ? [] : service.views.filter((view) => !view.out).map((view) => {
    const now = areasOf(layoutIn(state, { connection: service.connection, feature: view.feature, project: view.project ?? undefined }));
    return now.flatMap(([, group]) => group.tabs).filter((tab) => !tab.pinned && !view.tabs.some((t) => t.content && sameContent(t.content, tab.content))).length;
  }))).reduce((sum, n) => sum + n, 0);
}

/** The area with its tabs that open; when the one shown doesn't, its neighbour shows, as when a tab is closed. */
function groupOf(area: SavedArea | null, planned: PlanTab[], idFor: (content: TabContent) => string): Group | null {
  if (!area) return null;
  const at = planned.findIndex((tab) => tab.active);
  const tabs: Group["tabs"] = [];
  const kept = new Map<PlanTab, string>();
  for (const tab of planned) {
    if (!tab.content) continue;
    // Two tabs can have become one, as a session's and its past session's.
    const twin = tabs.find((t) => sameContent(t.content, tab.content!));
    const id = twin?.id ?? idFor(tab.content);
    if (!twin) tabs.push({ id, content: tab.content });
    kept.set(tab, id);
  }
  if (!tabs.length) return null;
  const shown = [...planned.slice(at), ...planned.slice(0, at).reverse()].find((tab) => kept.has(tab))!;
  return { tabs, active: kept.get(shown)!, ...(area.open ? {} : { hidden: true }) };
}

/** The plan as one change of the store. A tab already open there keeps its ID, and so its terminal. */
export function toWorkspace(snapshot: Snapshot, made: Plan, state: AppState, facts: Facts, current: (owner: ViewOwner) => Layout): Workspace {
  const change: Workspace = { ...(made.active && made.active !== state.activeId ? { activeId: made.active } : {}), panels: snapshot.panels, features: {}, scopes: {}, views: [] };
  for (const service of made.services) {
    if (service.out) continue;
    const saved = snapshot.services.find((s) => s.connection === service.connection)!;
    for (const [at, view] of service.views.entries()) {
      if (view.out) continue;
      const from = saved.views[at];
      const owner: ViewOwner = { connection: service.connection, feature: view.feature, project: view.project ?? undefined };
      const open = areasOf(current(owner)).flatMap(([, group]) => group.tabs);
      const used = new Set<string>();
      const idFor = (content: TabContent) => {
        const id = open.find((tab) => !used.has(tab.id) && sameContent(tab.content, content))?.id ?? newTabId();
        used.add(id);
        return id;
      };
      const left = groupOf(from.left, view.tabs.filter((tab) => tab.area === "left"), idFor);
      const right = groupOf(from.right, view.tabs.filter((tab) => tab.area === "right"), idFor);
      const layout = settle({ left, right, focused: from.focused });
      const { leftOpen, rightOpen, leftWidth, rightWidth, split } = from;
      const selected = from.selected && isSame(saved, from.selected, facts[service.connection].sessions) ? from.selected : undefined;
      const next: ViewState = { owner, view: { layout, leftOpen, rightOpen, leftWidth, rightWidth, split }, selected };
      change.views.push(next);
      if (isProjectFeature(view.feature) && view.feature !== "sessions") {
        change.scopes[service.connection] = { ...change.scopes[service.connection], [view.feature]: view.project };
      }
    }
    if (service.views.some((view) => view.feature === service.feature && !view.out)) change.features[service.connection] = service.feature;
  }
  return change;
}
