/** Answers to Relay's questions: what is typed for each, kept by service, project and question, and what became of it. */
import { create } from "zustand";
import { ApiError, type ServiceClient } from "../../api/client";
import { newConnectionId, type Connection } from "../../connections";
import { connectionClient, useApp } from "../../store";
import { noRoute, rowKey, type ProjectBody, type Rule, type Seen, type ServiceData, type Wait } from "./overview";
import { PLUGIN_ID } from "./state";

/** One question of one project of one service: names and IDs alone can be used again. */
export interface Target {
  connection: string;
  url: string;
  service: string | null;
  project: string;
  created_at: number | null;
  question: string;
  asked_at: number;
}

export interface Outcome {
  state: "waiting" | "answered" | "cancelled";
  answer: { text: string; by: string; at: number | null; revision: number } | null;
  cancelled: { at: number | null; reason: string; replaced_by: string | null } | null;
}

export interface QuestionView extends Outcome {
  service: string | null;
  project: string;
  created_at: number | null;
  id: string;
  asked_at: number;
  seen: Seen;
  plan: string | null;
  action: { id: string; title: string; status: string } | null;
  question: string;
  recommend: string;
  /** Longer than the service sends, so it can't be accepted unread. */
  cut: boolean;
  owner_only: boolean;
  close_as: string | null;
  supersedes: string | null;
  rule: Rule;
  at: number | null;
  queued_plan: string | null;
  needed: number;
  changed: string[];
  checks: { worker: string; tool: string; model: string | null; recommendation: number; state: "checking" | "checked" | "ended"; score: number | null; at: number | null }[];
  workers: string[];
  yours: "current" | "replaced" | null;
}

/** One try at answering, kept as it was sent: trying again sends the same, which the service records once. */
interface Sent {
  request: string;
  accept: boolean;
  answer: string | null;
  seen: Seen;
}

export interface Draft {
  target: Target;
  text: string;
  /** The recommendation was picked and is to be confirmed. */
  accepting: boolean;
  /** The question as it was when this was begun. */
  basis: Pick<QuestionView, "seen" | "question" | "recommend" | "owner_only">;
  step: "edit" | "sending" | "unsure" | "done";
  sent: Sent | null;
  note: string;
  result: QuestionView | null;
  /** When it was put away (ms), kept until the service's list has caught up with it. */
  dismissed?: number;
}

interface Detail {
  view: QuestionView | null;
  error: string;
}

const KEPT = "agentop.relay-answers";
export const ANSWER_MAX = 8000;
const SEND_MS = 20_000;
const LOOK_MS = 15_000;
/** A list from this long after an answer has caught up with it: a question still in it does wait. */
const CAUGHT_UP_MS = 10_000;

/** What this window held before a reload. Where an answer was on its way, nobody knows yet what became of it. */
export function restored(text: string | null): Record<string, Draft> {
  try {
    const drafts = Object.entries(JSON.parse(text ?? "{}") as Record<string, Draft>);
    return Object.fromEntries(drafts.filter(([key, d]) => key === keyOf(d.target) && typeof d.text === "string" && !!d.basis.seen)
      .map(([key, d]) => [key, d.step === "sending" ? { ...d, step: "unsure" } : d]));
  } catch {
    return {};
  }
}

function read(): string | null {
  try {
    return sessionStorage.getItem(KEPT);
  } catch {
    return null;
  }
}

export function keyOf(t: Target): string {
  return rowKey(t.connection, t.url, t.service ?? "", t.project, String(t.created_at), t.question, String(t.asked_at));
}

export function targetOf(connection: Pick<Connection, "id" | "url">, project: Pick<ProjectBody, "name" | "created_at">, wait: Wait): Target {
  return { connection: connection.id, url: connection.url, service: wait.ask!.service, project: project.name, created_at: project.created_at,
    question: wait.question!, asked_at: wait.since! };
}

export const useDecisions = create<{ drafts: Record<string, Draft>; details: Record<string, Detail> }>(() => ({ drafts: restored(read()), details: {} }));

useDecisions.subscribe((now, before) => {
  if (now.drafts === before.drafts) return;
  try {
    if (Object.keys(now.drafts).length) sessionStorage.setItem(KEPT, JSON.stringify(now.drafts));
    else sessionStorage.removeItem(KEPT);
  } catch {
    // Without storage a draft still lives as long as the page.
  }
});

const draftOf = (key: string): Draft | undefined => useDecisions.getState().drafts[key];

function put(key: string, draft: Draft | null) {
  useDecisions.setState((s) => {
    const { [key]: _, ...others } = s.drafts;
    return { drafts: draft ? { ...others, [key]: draft } : others };
  });
}

function change(key: string, fields: Partial<Draft>) {
  const draft = draftOf(key);
  if (draft) put(key, { ...draft, ...fields });
}

function show(key: string, detail: Partial<Detail>) {
  useDecisions.setState((s) => ({ details: { ...s.details, [key]: { ...(s.details[key] ?? { view: null, error: "" }), ...detail } } }));
}

export const sameSeen = (a: Seen, b: Seen) => a.revision === b.revision && a.recommendation === b.recommendation && a.answers === b.answers && a.stale === b.stale;

const basisOf = ({ seen, question, recommend, owner_only }: QuestionView): Draft["basis"] => ({ seen, question, recommend, owner_only });

/** Change what is being written, begun on the question as it is shown now. Nothing written is nothing kept. */
export function edit(key: string, target: Target, view: QuestionView, fields: Partial<Pick<Draft, "text" | "accepting">>) {
  const draft = draftOf(key) ?? { target, text: "", accepting: false, basis: basisOf(view), step: "edit" as const, sent: null, note: "", result: null };
  if (draft.step !== "edit") return;
  const next = { ...draft, ...fields, note: "" };
  put(key, next.text || next.accepting ? next : null);
}

/** The person has read what changed: the draft is now for the question as it is shown. */
export function rebase(key: string, view: QuestionView) {
  change(key, { basis: basisOf(view), note: "" });
}

/** Write another answer after one whose fate is unknown. If that one arrives all the same, the service takes only the first. */
export const editAgain = (key: string) => change(key, { step: "edit", accepting: false, note: "" });

/** Put an outcome away, or discard what was written. */
export function dismiss(key: string) {
  if (draftOf(key)?.step === "done") change(key, { dismissed: Date.now() });
  else put(key, null);
}

/** Forget what was put away once the service no longer lists it, and all of a service this app no longer has. */
export function cleanUp(connections: Connection[], services: Record<string, ServiceData>) {
  for (const [key, draft] of Object.entries(useDecisions.getState().drafts)) {
    const { target } = draft;
    const data = services[target.connection];
    const body = data?.bodies[target.project];
    const listed = body?.loaded && body.attention.some((w) => w.ask && keyOf(targetOf({ id: target.connection, url: data.url }, body, w)) === key);
    const caughtUp = !listed || (data.at ?? 0) > (draft.dismissed ?? 0) + CAUGHT_UP_MS;
    if (!connections.some((c) => c.id === target.connection) || (draft.dismissed && caughtUp)) put(key, null);
  }
}

function clientOf(target: Target): ServiceClient {
  const connection = useApp.getState().connections.find((c) => c.id === target.connection);
  if (!connection) throw new Error("This app is no longer connected to that service");
  if (connection.url !== target.url) throw new Error(`This was written for ${target.url}, and the service's address has changed since`);
  return connectionClient(connection);
}

const pathOf = (t: Target) => `/plugin/${PLUGIN_ID}/projects/${encodeURIComponent(t.project)}/questions/${encodeURIComponent(t.question)}`;

async function within<T>(ms: number, ask: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ms);
  try {
    return await ask(controller.signal);
  } catch (error) {
    if (controller.signal.aborted) throw new Error(`The service did not answer within ${ms / 1000} s`);
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

const said = (error: unknown) => (error instanceof Error ? error.message : String(error));

interface Refusal {
  reason: string;
  message: string;
  question: QuestionView | null;
}

const refusal = (error: unknown): Refusal | null => {
  const detail = error instanceof ApiError && error.status === 409 ? (error.detail as Refusal | undefined) : undefined;
  return detail && typeof detail === "object" && typeof detail.reason === "string" ? detail : null;
};

const isFor = (t: Target, v: QuestionView) =>
  v.service === t.service && v.project === t.project && v.created_at === t.created_at && v.id === t.question && v.asked_at === t.asked_at;

const over = (view: QuestionView) => view.state !== "waiting" || view.rule === "closing" || view.rule === "replaced";
const GONE = "The question this was written for is gone";

const looks = new Map<string, number>();

/** Read the question as it is now, and settle a draft or an answer of unknown fate by it. */
export async function look(key: string, target: Target): Promise<void> {
  const mine = (looks.get(key) ?? 0) + 1;
  looks.set(key, mine);
  const asked = draftOf(key)?.sent?.request;
  const finish = (fields: Partial<Draft>) => {
    const draft = draftOf(key);
    if (draft && (draft.step === "edit" || draft.step === "unsure") && draft.sent?.request === asked) change(key, fields);
  };
  let view: QuestionView;
  try {
    const client = clientOf(target);
    view = await within(LOOK_MS, (signal) => client.request<QuestionView>("GET", `${pathOf(target)}${asked ? `?request=${asked}` : ""}`, undefined, false, signal));
  } catch (error) {
    if (looks.get(key) !== mine) return;
    show(key, { error: said(error) });
    if (refusal(error)?.reason === "question" || (error instanceof ApiError && error.status === 404 && !noRoute(error))) {
      finish({ step: "done", result: null, note: `${GONE}: ${said(error)}` });
    }
    return;
  }
  if (looks.get(key) !== mine) return;
  if (!isFor(target, view)) {
    show(key, { view: null, error: GONE });
    finish({ step: "done", result: null, note: `${GONE}: another one is in its place now` });
    return;
  }
  show(key, { view, error: "" });
  if (view.yours || over(view)) finish({ step: "done", result: view, note: "" });
  else if (draftOf(key)?.step === "unsure") finish({ note: "The service has not recorded it so far." });
}

/** Send a draft, or once more what was sent. Called again while one is out, it does nothing. */
export async function send(key: string): Promise<void> {
  const draft = draftOf(key);
  if (!draft || (draft.step !== "edit" && draft.step !== "unsure")) return;
  const { target } = draft;
  const sent: Sent = draft.step === "unsure" && draft.sent ? draft.sent
    : { request: newConnectionId(), accept: draft.accepting, answer: draft.accepting ? null : draft.text.trim(), seen: draft.basis.seen };
  put(key, { ...draft, step: "sending", sent, note: "" });
  let client: ServiceClient;
  try {
    client = clientOf(target);
  } catch (error) {
    change(key, { step: draft.step, note: said(error) });
    return;
  }
  const { service, created_at, asked_at } = target;
  try {
    const found = await within(SEND_MS, (signal) =>
      client.request<{ question: QuestionView }>("POST", `${pathOf(target)}/answer`, { service, created_at, asked_at, ...sent }, false, signal));
    change(key, { step: "done", result: found.question, note: "" });
  } catch (error) {
    const refused = refusal(error);
    if (refused?.reason === "changed") {
      show(key, { view: refused.question, error: "" });
      change(key, { step: "edit", accepting: false, note: `Not recorded. ${refused.message}.` });
    } else if (refused) {
      change(key, { step: "done", result: refused.question, note: refused.question ? "" : `Not recorded. ${refused.message}.` });
    } else if (error instanceof ApiError && error.status < 500) {
      change(key, { step: "edit", note: `Not recorded. ${noRoute(error) ? "This service cannot take answers from here" : said(error)}.` });
    } else {
      change(key, { step: "unsure", note: `${said(error)}. Whether the answer was recorded is not known yet.` });
    }
  }
}
