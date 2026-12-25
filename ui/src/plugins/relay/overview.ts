/** The overview's data: one poll per service, kept by connection, and the ways from it into a project and back. */
import { create } from "zustand";
import { ApiError, NetworkError } from "../../api/client";
import { hasLiveToken, type Connection } from "../../connections";
import { connectionClient, currentFeature, isShown, projectOf, useApp, type ViewOwner } from "../../store";
import type { TabContent } from "../../tabs";
import { FEATURE, openProject, PLUGIN_ID } from "./state";

export { serviceNames } from "../../serviceNames";

export interface Wait {
  kind: string;
  needs: string;
  text: string;
  since: number | null;
  detail?: string;
  worker?: string;
  action?: string | null;
  role?: string;
  question?: string;
  until?: number | null;
  owner_only?: boolean;
  seen_at?: number | null;
  resets_at?: number | null;
  /** A question which can be answered here. Absent on a service from before that. */
  ask?: Ask;
}

/** What an answer is given to: the service refuses it once any of these differs. */
export interface Seen {
  revision: number;
  recommendation: number;
  answers: number;
  stale: boolean;
}

/** What happens without an answer (decisions.rule). */
export type Rule = "owner" | "stale" | "taken" | "check" | "closing" | "replaced";

export interface Ask {
  service: string | null;
  seen: Seen;
  rule: Rule;
  /** When the recommendation is taken, or can be at the earliest, by the service's clock. */
  at: number | null;
  recommend: string;
  close_as: string | null;
  /** The score an expert's check must pass. */
  needed: number;
  check: { worker: string; tool: string; model: string | null; score: number | null } | null;
}

export interface SeenHealth {
  state: string;
  detail: string;
  sure: string;
  since: number | null;
  observed_at: number | null;
  last: { state: string; detail: string } | null;
}

export type Coverage = "measured" | "partial" | "unmeasured";

export interface Attempt {
  id: string;
  action: string | null;
  question: string | null;
  coordinator: string;
  tool: string;
  model: string | null;
  status: string;
  opened_at: number | null;
  closed_at: number | null;
  tokens: number | null;
  coverage: Coverage;
}

export interface OpenWorker extends Attempt {
  state: string;
  round: number;
  reported_at: number | null;
  health: SeenHealth | null;
}

export interface ActionRow {
  id: string;
  title: string;
  state: string;
  reason: string | null;
  worker: string | null;
  ended: number;
}

export interface Budget {
  scope: string;
  limit: number;
  mode: string;
  measured: number | null;
  unknown: number;
  reached: boolean;
}

/** What the service could read of a project; without `loaded`, only its name and the problem. */
export interface Loaded {
  run_state: string;
  queued_plan: string | null;
  plan: { id: string; direction: string; created_at: number | null } | null;
  actions: ActionRow[];
  actions_more: number;
  workers: OpenWorker[];
  workers_more: number;
  consultations_ended: number;
  usage: { noncached: number | null; unknown: number; unassigned: number; budgets: Budget[] };
  coverage: { actions: { accepted: number; skipped: number; total: number } | null; workers: Record<Coverage, number> };
  issues: string[];
  roles: Record<string, { tool: string | null; model: string | null; started: boolean; health: SeenHealth | null }>;
  attention: Wait[];
  attention_more: number;
  /** Of those not listed, how many wait for the owner. */
  owner_more?: number;
  settled?: { count: number; at: number };
}

export type ProjectBody = {
  name: string;
  created_at: number | null;
  problem: { kind: string; text: string } | null;
  /** The service's time these records were last the current ones, when they may no longer be. */
  as_of: number | null;
  revision: number;
} & ({ loaded: false } | ({ loaded: true } & Loaded));

interface Answer {
  cursor: string;
  now: number;
  full: boolean;
  projects: string[];
  closed: number;
  pending: string[];
  changed: ProjectBody[];
}

export type ServiceState = "loading" | "ok" | "offline" | "signed-out" | "older" | "off" | "error";

export interface ServiceData {
  /** The address the answers came from: another one's are never shown under it. */
  url: string;
  state: ServiceState;
  error: string;
  /** A request is out for longer than one should take. */
  slow: boolean;
  /** This device's time (ms) of the last answer, and the service's own (s) in it: ages never compare the two clocks. */
  at: number | null;
  now: number;
  cursor: string;
  projects: string[];
  closed: number;
  pending: string[];
  bodies: Record<string, ProjectBody>;
}

const EMPTY = { state: "loading", error: "", slow: false, at: null, now: 0, cursor: "", projects: [], closed: 0, pending: [], bodies: {} } as const;

const POLL_MS = 5000;
/** While the service still reads projects it has not shown yet. */
const PENDING_MS = 500;
const FAILED_MS = { first: 5000, max: 30_000 };
/** A service which must be updated, signed in to or have Relay turned on changes by hand only. */
const IDLE_MS = 30_000;
const SLOW_MS = 3000;
const ANSWER_MS = 30_000;
const LOOKUP_MS = 10_000;

/** An unknown route, not Relay's own "No such project". */
export const noRoute = (error: unknown) => error instanceof ApiError && error.status === 404 && error.message === "Not Found";

interface Overview {
  services: Record<string, ServiceData>;
  /** What the person unfolded, and where the page was, kept while its tab is away. */
  expanded: Record<string, boolean>;
  scroll: number;
  /** The row a session was opened from, focused again on the way back, and the service the page was on. */
  row: string | null;
  origin: string | null;
  /** The page was just asked for, so it takes the keyboard. */
  asked: boolean;
  /** The Worker being looked up, or why it could not be opened. */
  opening: { key: string; error: string } | null;
}

export const useOverview = create<Overview>(() => ({ services: {}, expanded: {}, scroll: 0, row: null, origin: null, asked: false, opening: null }));

const dataOf = (id: string) => useOverview.getState().services[id];

function update(id: string, url: string, change: Partial<ServiceData>) {
  useOverview.setState((s) => {
    const before = s.services[id]?.url === url ? s.services[id] : { ...EMPTY, projects: [], pending: [], bodies: {}, url };
    return { services: { ...s.services, [id]: { ...before, ...change } } };
  });
}

/** Unchanged projects keep their object, so nothing of them is drawn again. */
export function merged(before: Record<string, ProjectBody>, answer: Answer): Record<string, ProjectBody> {
  const changed = new Map(answer.changed.map((p) => [p.name, p]));
  return Object.fromEntries(answer.projects.flatMap((name) => {
    const body = changed.get(name) ?? (answer.full ? undefined : before[name]);
    return body ? [[name, body]] : [];
  }));
}

/** Ask one service, 5 s after each answer, until the returned function stops it; an answer after that is dropped. */
export function watchService(connection: Connection): () => void {
  const { id, url } = connection;
  let stopped = false;
  let failures = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let controller = new AbortController();
  const show = (change: Partial<ServiceData>) => {
    if (!stopped) update(id, url, change);
  };

  async function ask(signal: AbortSignal): Promise<number> {
    const current = useApp.getState().connections.find((c) => c.id === id);
    if (!current || !hasLiveToken(current)) {
      show({ state: "signed-out", error: "" });
      return IDLE_MS;
    }
    const client = connectionClient(current).plugin(PLUGIN_ID);
    const known = dataOf(id)?.url === url ? dataOf(id) : undefined;
    try {
      const answer = await client.get<Answer>(`/overview${known?.cursor ? `?since=${encodeURIComponent(known.cursor)}` : ""}`, { signal });
      show({ state: "ok", error: "", at: Date.now(), now: answer.now, cursor: answer.cursor, projects: answer.projects,
        closed: answer.closed, pending: answer.pending, bodies: merged(known?.bodies ?? {}, answer) });
      return answer.pending.length ? PENDING_MS : POLL_MS;
    } catch (error) {
      if (!noRoute(error)) throw error;
    }
    try {
      const names = (await client.get<{ name: string }[]>("/projects", { signal })).map((p) => p.name);
      show({ state: "older", error: "", at: Date.now(), cursor: "", projects: names, pending: [], bodies: {} });
    } catch (error) {
      if (!noRoute(error)) throw error;
      show({ state: "off", error: "", at: Date.now(), cursor: "", projects: [], pending: [], bodies: {} });
    }
    return IDLE_MS;
  }

  async function run() {
    controller = new AbortController();
    const { signal } = controller;
    const slow = setTimeout(() => show({ slow: true }), SLOW_MS);
    const late = setTimeout(() => controller.abort(), ANSWER_MS);
    let wait: number;
    try {
      wait = await ask(signal);
      failures = 0;
    } catch (error) {
      wait = Math.min(FAILED_MS.first * 2 ** failures++, FAILED_MS.max);
      const refused = error instanceof ApiError && error.status === 401;
      if (refused) show({ state: "signed-out", error: "" });
      else if (signal.aborted) show({ state: "offline", error: `No answer within ${ANSWER_MS / 1000} s` });
      else if (error instanceof NetworkError) show({ state: "offline", error: "" });
      else show({ state: "error", error: error instanceof Error ? error.message : String(error) });
    } finally {
      clearTimeout(slow);
      clearTimeout(late);
    }
    if (stopped) return;
    if (dataOf(id)?.slow) show({ slow: false });
    timer = setTimeout(() => void run(), wait);
  }

  if (dataOf(id)?.url !== url) update(id, url, {});
  void run();
  return () => {
    stopped = true;
    clearTimeout(timer);
    controller.abort();
    if (dataOf(id)?.slow) update(id, url, { slow: false });
  };
}

/** Forget the services this app no longer has. */
export function forgetServices(ids: string[]) {
  const { services } = useOverview.getState();
  const kept = Object.entries(services).filter(([id]) => ids.includes(id));
  if (kept.length !== Object.keys(services).length) useOverview.setState({ services: Object.fromEntries(kept) });
}

export const rowKey = (...parts: string[]) => parts.map(encodeURIComponent).join("/");

export function setExpanded(key: string, open: boolean) {
  useOverview.setState((s) => ({ expanded: { ...s.expanded, [key]: open } }));
}

const OVERVIEW: TabContent = { kind: "plugin", plugin: PLUGIN_ID, view: "overview" };

/** The page, in Relay with no project picked, so no project's own tabs change: on the service it was left on, or this one. */
export async function openOverview(): Promise<void> {
  const app = useApp.getState;
  const { origin } = useOverview.getState();
  if (origin && origin !== app().activeId && app().connections.some((c) => c.id === origin)) app().switchTo(origin);
  useOverview.setState({ origin: null, opening: null });
  const service = app().activeId;
  app().setFeature(FEATURE);
  await app().setProject(FEATURE, null);
  if (app().activeId !== service) return;
  const owner: ViewOwner = { connection: service, feature: FEATURE };
  app().openTabIn(owner, OVERVIEW, "left", "tab");
  app().focusAreaIn(owner, "left");
  useOverview.setState({ asked: true });
  // On a narrow screen the left panel covers the page.
  if (window.innerWidth < 900 && app().leftOpen) app().toggleLeft();
}

/** Where the person is: an answer that comes after they moved on must not move them again. */
const place = () => {
  const s = useApp.getState();
  const feature = currentFeature(s);
  return [s.activeId, feature, projectOf(s, feature) ?? ""].join("\n");
};

let lookups = 0;

async function enter(service: string, project: string, row: string, content: TabContent | null, paxton = false, area: "left" | "right" = "left") {
  const app = useApp.getState;
  const origin = app().activeId;
  if (origin !== service) app().switchTo(service);
  app().setFeature(FEATURE);
  useOverview.setState({ origin, row, opening: null });
  await openProject(service, project, paxton);
  const owner: ViewOwner = { connection: service, feature: FEATURE, project };
  if (!content || !isShown(app(), owner)) return;
  app().openTabIn(owner, content, area, "tab");
  app().focusAreaIn(owner, area);
}

/** The project's plan with its briefs and results: its fixed Progress tab. */
export function openPlan(service: string, project: string, row: string): Promise<void> {
  lookups += 1;
  return enter(service, project, row, { kind: "plugin", plugin: PLUGIN_ID, view: "progress", key: project }, false, "right");
}

export function openProjectFrom(service: string, project: string, row: string, paxton = false): Promise<void> {
  lookups += 1;
  return enter(service, project, row, null, paxton);
}

export interface Found {
  project: string;
  worker: string;
  state: "running" | "past" | "missing";
  session: string;
  report: string | null;
}

const reportTab = ({ project }: Found, path: string): TabContent => ({ kind: "file", file: { sessionId: project, source: "project", path } });

/** What to open for a Worker: its terminal, else its past session, else its report. */
export function workerTab(found: Found): TabContent | null {
  if (found.state === "running") return { kind: "session", sessionId: found.session };
  if (found.state === "past") return { kind: "past", historyId: found.session };
  return found.report ? reportTab(found, found.report) : null;
}

export const nothingLeft = (found: Found) =>
  `${found.worker} left nothing to open: its session ${found.session} is neither running nor kept as a past session, and it has no report.`;

/**
 * What there is to open of a Worker: its terminal, else its past session, else its report. With none of them, why
 * not, in words. `report` looks for that only. Throws, in words too, when the service could not say.
 */
export async function findWorker(connection: Connection, project: string, worker: string, signal?: AbortSignal, report = false): Promise<TabContent | string> {
  const controller = new AbortController();
  const stop = () => controller.abort();
  signal?.addEventListener("abort", stop);
  const timer = setTimeout(stop, LOOKUP_MS);
  let found: Found;
  try {
    const answer = await connectionClient(connection).plugin(PLUGIN_ID)
      .get<Found>(`/projects/${encodeURIComponent(project)}/workers/${encodeURIComponent(worker)}/session`, { signal: controller.signal });
    found = { ...answer, project, worker };
  } catch (error) {
    throw new Error(`Could not look ${worker} up: ${controller.signal.aborted ? "the service did not answer in time" : error instanceof Error ? error.message : String(error)}`);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
  if (report) return found.report ? reportTab(found, found.report) : `${worker} has no report that can be opened.`;
  return workerTab(found) ?? nothingLeft(found);
}

/** Open a Worker, or say on its row why it can't be. `report` opens only that. */
export async function openWorker(service: string, project: string, worker: string, row: string, report = false): Promise<void> {
  const connection = useApp.getState().connections.find((c) => c.id === service);
  if (!connection) return;
  const mine = ++lookups;
  const from = place();
  const fail = (error: string) => useOverview.setState({ opening: { key: row, error } });
  fail("");
  let content: TabContent | string;
  try {
    content = await findWorker(connection, project, worker, undefined, report);
  } catch (error) {
    if (mine === lookups) fail((error as Error).message);
    return;
  }
  if (mine !== lookups) return;
  if (place() !== from) {
    useOverview.setState({ opening: null });
    return;
  }
  if (typeof content === "string") fail(content);
  else await enter(service, project, row, content);
}
