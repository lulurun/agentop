/** Relay's shared state: its listing, a project's status, opening a project, and the creation buffer. */
import { create } from "zustand";
import { ApiError, type Session } from "../../api/client";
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

const POLL_MS = 5000;
/** A request that never settles would otherwise end the polling that waits for it. */
const ANSWER_MS = 30_000;

function withDeadline<T>(controller: AbortController, request: Promise<T>): Promise<T> {
  const timer = setTimeout(() => controller.abort(new Error("The service did not answer in time")), ANSWER_MS);
  return request.finally(() => clearTimeout(timer));
}

/** Run `load` now and again 5 s after each run ends, until the returned function stops it. */
export function pollEvery<T>(load: (signal: AbortSignal) => Promise<T>, show?: (found: T) => void, fail?: (error: unknown) => void) {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController;
  const run = async () => {
    controller = new AbortController();
    try {
      const found = await withDeadline(controller, load(controller.signal));
      if (!stopped) show?.(found);
    } catch (error) {
      if (!stopped) fail?.(error);
    }
    if (!stopped) timer = setTimeout(() => void run(), POLL_MS);
  };
  void run();
  return () => {
    stopped = true;
    clearTimeout(timer);
    controller.abort();
  };
}

/** The plugin's projects on each service, shared by every component that asks. */
export const listing = (() => {
  type Flight = { controller: AbortController; promise: Promise<Project[]>; poll: boolean };
  const listeners = new Set<() => void>();
  const byService = new Map<string, Project[]>();
  const flights = new Map<string, Flight>();
  const watchers = new Map<string, number>();
  const applied = new Map<string, number>();
  let requests = 0;

  function dropPoll(service: string) {
    const flight = flights.get(service);
    if (!flight?.poll) return;
    flights.delete(service);
    flight.controller.abort();
  }

  function start(plugin: PluginContext, service: string, poll: boolean): Promise<Project[]> {
    const controller = new AbortController();
    const { signal } = controller;
    const request = ++requests;
    const promise = withDeadline(controller, plugin.client.get<Project[]>("/projects", { signal })).then((projects) => {
      if (!signal.aborted && request > (applied.get(service) ?? 0)) {
        applied.set(service, request);
        byService.set(service, projects);
        listeners.forEach((l) => l());
        refreshSessionRegistry();
      }
      return projects;
    }).finally(() => {
      if (flights.get(service)?.controller === controller) flights.delete(service);
    });
    flights.set(service, { controller, promise, poll });
    return promise;
  }

  return {
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    snapshot: (service: string) => byService.get(service) ?? null,
    /** The list as it is after a change just made: never an answer to a request already out. */
    load(plugin: PluginContext, service = useApp.getState().activeId): Promise<Project[]> {
      dropPoll(service);
      return start(plugin, service, false);
    },
    /** The list as a request already out will answer, or a new one. */
    poll(plugin: PluginContext, service = useApp.getState().activeId): Promise<Project[]> {
      return flights.get(service)?.promise ?? start(plugin, service, true);
    },
    /** Refresh for a component showing the list; a poll out when the last one leaves is dropped. */
    watch(plugin: PluginContext, service = useApp.getState().activeId): () => void {
      watchers.set(service, (watchers.get(service) ?? 0) + 1);
      void this.poll(plugin, service).catch(() => undefined);
      return () => {
        const left = watchers.get(service)! - 1;
        watchers.set(service, left);
        if (!left) dropPoll(service);
      };
    },
  };
})();

export interface HealthEntry {
  state: string;
  detail: string;
  sure: string;
  /** Null when nobody looked. */
  observed_at: number | null;
  since: number | null;
  resets_at?: number | null;
  evidence: { signal: string; text: string; at: number | null }[];
}

export interface Health {
  subjects: Record<string, HealthEntry>;
  attention: string[];
}

interface Status {
  /** Absent from an older service, and while nothing was looked at. */
  health?: Health;
  run_state: string;
  open_questions: number;
  roles: Record<string, { tool: string; effective_model: string }>;
  /** Names the saved provider policy; absent with none, or on an older service. */
  provider_policy?: string;
}

/** Each service without `/status/summary`, and the run of it that lacked the route: an update restarts it. */
const withoutSummary = new Map<string, string>();

function runOf(service: string): string {
  const { activeId, link } = useApp.getState();
  if (activeId !== service || !("service" in link)) return "";
  const { pid, started_at, commit, version } = link.service;
  return [pid, started_at, commit, version].join("|");
}

/** A project's run state, open questions and roles, from the full status on a service older than the summary. */
export async function readStatus(plugin: PluginContext, service: string, project: string, signal: AbortSignal): Promise<Status> {
  const path = `/projects/${encodeURIComponent(project)}/status`;
  const run = runOf(service);
  if (withoutSummary.get(service) !== run) {
    try {
      return await plugin.client.get<Status>(`${path}/summary`, { signal });
    } catch (error) {
      // An unknown route, not Relay's own "No such project".
      if (!(error instanceof ApiError && error.status === 404 && error.message === "Not Found")) throw error;
    }
  }
  const full = await plugin.client.get<Omit<Status, "open_questions"> & { decisions: { answer: string | null }[] }>(path, { signal });
  // Only now: a disabled plugin answers "Not Found" to both.
  withoutSummary.set(service, run);
  // The full status holds the policy itself under this name, not its token.
  return { ...full, provider_policy: undefined, open_questions: full.decisions.filter((q) => !q.answer).length };
}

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
