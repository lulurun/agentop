/** The Projects feature's shared state: its listing, opening a project, and the Project creation buffer. */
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

export function projectState(PLUGIN_ID: string, roleName: string) {
  const FEATURE = `plugin:${PLUGIN_ID}` as const;
  const CREATOR: TabContent = { kind: "plugin", plugin: PLUGIN_ID, view: "new" };
  const isCreator = (content: TabContent) => content.kind === "plugin" && content.plugin === PLUGIN_ID && content.view === "new";

  /** The project names the service takes (projects.py). */
  const NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,95}$/;

  /** The plugin's projects, refreshed by every component that asks. */
  const listing = (() => {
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

  function registerSessions(hostId: string, sessions: Record<string, Session>) {
    const projects = new Set(listing.snapshot(hostId)?.map((project) => project.name));
    return Object.values(sessions)
      .filter((session) => session.managed && session.attachable && !!session.project && projects.has(session.project))
      .map((session) => ({ hostId, sessionId: session.id, name: session.display_name,
        where: PLUGIN_ID === "projects" ? "Projects" : "Project Relay", project: session.project! }));
  }

  const coordinatorTab = (project: string): TabContent => ({ kind: "plugin", plugin: PLUGIN_ID, view: "coordinator", key: project });

  const coordinators = new WeakMap<Record<string, Session>, Map<string, string | undefined>>();

  /** The session a project's Coordinator tab shows: its newest running or starting Coordinator, else its newest one at all. */
  function coordinatorOf(project: string, sessions: Record<string, Session>): string | undefined {
    let byProject = coordinators.get(sessions);
    if (!byProject) coordinators.set(sessions, (byProject = new Map()));
    if (byProject.has(project)) return byProject.get(project);
    const live = (s: Session) => (s.status === "running" || s.status === "starting" ? 1 : 0);
    const found = Object.values(sessions)
      .filter((s) => s.managed && s.project === project && s.display_name === roleName)
      .sort((a, b) => live(b) - live(a) || (b.created_at ?? 0) - (a.created_at ?? 0) || b.id.localeCompare(a.id))[0]?.id;
    byProject.set(project, found);
    return found;
  }

  /**
   * Show a project as it was left, its areas shown; asked for, with its Coordinator tab active. The owner is captured
   * before any await, so the tab is activated in this project's own tabs on this service, whatever is shown later.
   */
  async function openProject(service: string, name: string, coordinator = false): Promise<void> {
    const app = useApp.getState;
    if (app().activeId !== service) return;
    const owner: ViewOwner = { connection: service, feature: FEATURE, project: name };
    await app().setProject(FEATURE, name);
    if (coordinator) app().openTabIn(owner, coordinatorTab(name), "left");
  }

  /** What the creation buffer holds on one service, kept while its tab is away or the request is out. */
  interface Draft {
    name: string;
    tool: string;
    error: string;
    busy: boolean;
    reopening?: string;
  }

  const EMPTY_DRAFT: Draft = { name: "", tool: "", error: "", busy: false };

  const useDrafts = create<{ drafts: Record<string, Draft>; focusAsked: number }>(() => ({ drafts: {}, focusAsked: 0 }));

  function updateDraft(connection: string, change: Partial<Draft>): void {
    useDrafts.setState((s) => ({ drafts: { ...s.drafts, [connection]: { ...(s.drafts[connection] ?? EMPTY_DRAFT), ...change } } }));
  }

  const narrow = () => window.innerWidth < 900;

  /** Show the one creation buffer in the left area of Projects with none picked, opening that area if shut, and focus its name. */
  async function openCreator(): Promise<void> {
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

  /** Projects' default Coordinator tool, as the service picks one when none is chosen (coordinator.py). */
  function preferredTool(installed: string[]): string {
    return ["codex", "claude"].find((t) => installed.includes(t)) ?? installed[0] ?? "";
  }

  return { registerSessions, FEATURE, PLUGIN_ID, CREATOR, isCreator, NAME_PATTERN, listing, coordinatorTab, coordinatorOf, openProject, EMPTY_DRAFT, useDrafts, updateDraft, openCreator, preferredTool };
}

export const { registerSessions, FEATURE, PLUGIN_ID, CREATOR, isCreator, NAME_PATTERN, listing, coordinatorTab, coordinatorOf, openProject, EMPTY_DRAFT, useDrafts, updateDraft, openCreator, preferredTool } = projectState("projects", "Coordinator");
