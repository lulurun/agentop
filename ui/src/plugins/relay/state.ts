/** Relay's shared state: its listing, opening a project, and the creation buffer. */
import { create } from "zustand";
import type { Session } from "../../api/client";
import { layoutIn, refreshSessionRegistry, useApp, type ViewOwner } from "../../store";
import type { TabContent } from "../../tabs";
import type { PluginContext } from "../types";

export interface Project {
  name: string;
  owner: string;
  folder: string;
  created_at: number | null;
}

export const PLUGIN_ID = "relay";
/** The role the owner talks to: its tab is fixed in every Relay project. */
export const ROLE = "Paxton";
export const FEATURE = `plugin:${PLUGIN_ID}` as const;
export const CREATOR: TabContent = { kind: "plugin", plugin: PLUGIN_ID, view: "new" };
export const isCreator = (content: TabContent) => content.kind === "plugin" && content.plugin === PLUGIN_ID && content.view === "new";

/** The project names the service takes (projects.py). */
export const NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,95}$/;

/** The plugin's projects, refreshed by every component that asks. */
export const listing = (() => {
  const listeners = new Set<() => void>();
  const byService = new Map<string, Project[]>();
  const requests = new Map<string, number>();
  const applied = new Map<string, number>();
  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    snapshot: (service: string) => byService.get(service) ?? null,
    async load(plugin: PluginContext, service = useApp.getState().activeId) {
      const request = (requests.get(service) ?? 0) + 1;
      requests.set(service, request);
      const projects = await plugin.client.get<Project[]>("/projects");
      if (request > (applied.get(service) ?? 0)) {
        applied.set(service, request);
        byService.set(service, projects);
        listeners.forEach((l) => l());
        refreshSessionRegistry();
      }
      return projects;
    },
  };
})();

export function registerSessions(hostId: string, sessions: Record<string, Session>) {
  const projects = new Set(listing.snapshot(hostId)?.map((project) => project.name));
  return Object.values(sessions)
    .filter((session) => session.managed && session.attachable && !!session.project && projects.has(session.project))
    .map((session) => ({ hostId, sessionId: session.id, name: session.display_name,
      where: "Relay", project: session.project! }));
}

export const paxtonTab = (project: string): TabContent => ({ kind: "plugin", plugin: PLUGIN_ID, view: "paxton", key: project });

const paxtons = new WeakMap<Record<string, Session>, Map<string, string | undefined>>();

/** The session a project's Paxton tab shows: its newest running or starting Paxton, else its newest one at all. */
export function paxtonOf(project: string, sessions: Record<string, Session>): string | undefined {
  let byProject = paxtons.get(sessions);
  if (!byProject) paxtons.set(sessions, (byProject = new Map()));
  if (byProject.has(project)) return byProject.get(project);
  const live = (s: Session) => (s.status === "running" || s.status === "starting" ? 1 : 0);
  const found = Object.values(sessions)
    .filter((s) => s.managed && s.project === project && s.display_name === ROLE)
    .sort((a, b) => live(b) - live(a) || (b.created_at ?? 0) - (a.created_at ?? 0) || b.id.localeCompare(a.id))[0]?.id;
  byProject.set(project, found);
  return found;
}

/**
 * Show a project as it was left, its areas shown; asked for, with its Paxton tab active. The owner is captured
 * before any await, so the tab is activated in this project's own tabs on this service, whatever is shown later.
 */
export async function openProject(service: string, name: string, paxton = false): Promise<void> {
  const app = useApp.getState;
  if (app().activeId !== service) return;
  const owner: ViewOwner = { connection: service, feature: FEATURE, project: name };
  await app().setProject(FEATURE, name);
  if (paxton) app().openTabIn(owner, paxtonTab(name), "left");
}

/** What the creation buffer holds on one service, kept while its tab is away or the request is out. */
interface Draft {
  name: string;
  error: string;
  busy: boolean;
  reopening?: string;
}

export const EMPTY_DRAFT: Draft = { name: "", error: "", busy: false };

export const useDrafts = create<{ drafts: Record<string, Draft>; focusAsked: number }>(() => ({ drafts: {}, focusAsked: 0 }));

export function updateDraft(connection: string, change: Partial<Draft>): void {
  useDrafts.setState((s) => ({ drafts: { ...s.drafts, [connection]: { ...(s.drafts[connection] ?? EMPTY_DRAFT), ...change } } }));
}

const narrow = () => window.innerWidth < 900;

/** Show the one creation buffer in the left area of Relay with none picked, opening that area if shut, and focus its name. */
export async function openCreator(): Promise<void> {
  const app = useApp.getState;
  const service = app().activeId;
  app().setFeature(FEATURE);
  await app().setProject(FEATURE, null);
  if (app().activeId !== service) return;
  const owner: ViewOwner = { connection: service, feature: FEATURE };
  const right = layoutIn(app(), owner).right?.tabs.find((t) => isCreator(t.content));
  if (right) app().moveTab(FEATURE, "right", right.id);
  else app().openTabIn(owner, CREATOR, "left");
  app().focusAreaIn(owner, "left");
  // On a narrow screen the left panel covers the buffer.
  if (narrow() && app().leftOpen) app().toggleLeft();
  useDrafts.setState((s) => ({ focusAsked: s.focusAsked + 1 }));
}

/** The tool a role starts on when the owner picks none: Codex, then Claude, then any installed one. */
export function preferredTool(installed: string[]): string {
  return ["codex", "claude"].find((t) => installed.includes(t)) ?? installed[0] ?? "";
}
