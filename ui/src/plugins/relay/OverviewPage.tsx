import { memo, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { formatTokens } from "../../components/format";
import { hasLiveToken, type Connection } from "../../connections";
import { connectionClient, useApp } from "../../store";
import { AreaHidden } from "../../terminal/areaHidden";
import { DecisionRow, SettledQuestions } from "./DecisionRow";
import { cleanUp, keyOf, targetOf, useDecisions, type Draft } from "./decisions";
import { Age, Go, secondsSince, type Place, type Times } from "./OverviewParts";
import {
  forgetServices, openProjectFrom, openWorker, rowKey, serviceNames, setExpanded, useOverview, watchService,
  type ActionRow, type Attempt, type Loaded, type OpenWorker, type ProjectBody, type SeenHealth, type ServiceData, type Wait,
} from "./overview";
import { PLUGIN_ID } from "./state";

export { ageWords, secondsSince } from "./OverviewParts";

const STATES: Record<string, string> = {
  accepted: "Accepted", skipped: "Skipped", ready: "Ready to start", waiting: "Waiting", held: "Blocked", working: "Working",
  review: "Reported, waiting for review", blocked: "Reported as blocked", queued: "Queued", starting: "Starting",
  "launch-failed": "Did not start", "launch-uncertain": "May not have started", stopped: "Stopped", failed: "Failed", replaced: "Replaced",
};
const HEALTH: Record<string, string> = {
  active: "Active", waiting_permission: "Waiting for permission", quota_exhausted: "Out of quota",
  possibly_stalled: "Possibly stalled", disconnected: "Disconnected", unknown: "Unknown",
};
const NEEDS: Record<string, string> = { owner: "You", paxton: "Paxton", fox: "Fox", none: "Nobody, it goes on by itself" };
const SERVICE: Record<ServiceData["state"], string> = {
  loading: "Asking…", ok: "Up to date", offline: "Cannot be reached", "signed-out": "Signed out", older: "Needs an update",
  off: "Relay is off", error: "Could not answer",
};
const words = (id: string) => id.replaceAll("_", " ").replaceAll("-", " ");
const stateWords = (id: string) => STATES[id] ?? words(id);

/** Its area shown, in view and in a visible window. */
function useOnScreen(ref: React.RefObject<HTMLElement | null>): boolean {
  const areaHidden = useContext(AreaHidden);
  const [inView, setInView] = useState(true);
  const [visible, setVisible] = useState(() => document.visibilityState !== "hidden");
  useEffect(() => {
    const changed = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, []);
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => setInView(entries[entries.length - 1].isIntersecting));
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [ref]);
  return !areaHidden && inView && visible;
}

export function healthWords(health: SeenHealth | null): string {
  if (!health) return "Health not looked at";
  if (health.state !== "unknown") {
    const detail = health.state === "active" && health.detail === "working" ? "" : `, ${words(health.detail)}`;
    return `${HEALTH[health.state] ?? words(health.state)}${detail}${health.sure === "likely" ? " (likely)" : ""}`;
  }
  if (health.last) return `Health unknown now, last ${(HEALTH[health.last.state] ?? words(health.last.state)).toLowerCase()}`;
  return health.observed_at != null ? `Health unknown, ${words(health.detail)}` : "Health unknown, nobody has looked yet";
}

function Health({ health, times }: { health: SeenHealth | null; times: Times }) {
  return <span>{healthWords(health)}{health?.observed_at != null && <>, <Age times={times} time={health.observed_at} before="seen " /></>}</span>;
}

function usageWords({ tokens, coverage }: Pick<Attempt, "tokens" | "coverage">): string {
  if (tokens == null) return "usage not measured";
  return `${coverage === "partial" ? "at least " : ""}${formatTokens(tokens)} tokens`;
}

function WaitRow({ wait, at, where, list }: { wait: Wait; at: Place; where?: string; list: string }) {
  const { service, project, times, off } = at;
  const row = rowKey(list, service, project, wait.kind, wait.worker ?? wait.question ?? wait.role ?? wait.action ?? "");
  const target = wait.worker ?? project;
  return (
    <li className="ov-wait" data-needs={wait.needs}>
      {where && <span className="ov-where ov-wide">{where}{wait.action ? ` › ${wait.action}` : ""}</span>}
      <span className="ov-wide">
        {!where && <strong>{NEEDS[wait.needs] ?? wait.needs}: </strong>}
        {wait.text}
      </span>
      {wait.detail && <span className="ov-quiet ov-wide">{wait.detail}</span>}
      {wait.kind === "question" && !off && <span className="ov-quiet ov-wide">This service is older than answering here: answer in Paxton's session, or update it.</span>}
      <span className="ov-quiet ov-facts">
        {wait.since != null ? <Age times={times} time={wait.since} before="since " /> : <span>since an unrecorded time</span>}
        {wait.seen_at != null && <Age times={times} time={wait.seen_at} before="seen " />}
        {wait.until != null && <Age times={times} time={wait.until} before="decided without you " left />}
        {wait.resets_at != null && <Age times={times} time={wait.resets_at} before="resets " left />}
      </span>
      <Go row={row} off={off} label={`Open ${target}${where ? ` in ${where}` : ""}`}
        onGo={() => void (wait.worker ? openWorker(service, project, wait.worker, row) : openProjectFrom(service, project, row, wait.needs === "owner"))}>
        Open {target}
      </Go>
    </li>
  );
}

function WorkerRow({ worker, at }: { worker: OpenWorker; at: Place }) {
  const row = rowKey("worker", at.service, at.project, worker.id);
  return (
    <li className="ov-row" data-state={worker.state}>
      <Go row={row} off={at.off} onGo={() => void openWorker(at.service, at.project, worker.id, row)}
        label={`Open ${worker.id} of ${worker.action ?? "no action"} in ${at.project}`}>{worker.id}</Go>
      <span>{worker.action ?? (worker.question ? `consulted on ${worker.question}` : "no action")}</span>
      <strong>{stateWords(worker.state)}</strong>
      <span>{worker.tool} {worker.model ?? "(its default model)"}</span>
      {worker.opened_at != null && <Age times={at.times} time={worker.opened_at} before="opened " />}
      <Health health={worker.health} times={at.times} />
      <span>{usageWords(worker)}</span>
      {worker.round > 1 && <span>round {worker.round}</span>}
    </li>
  );
}

type Ended = { rows: Attempt[]; more: number } | { error: string } | null;

/** The lists last shown, so the way back finds its row at once. */
const endedShown = new Map<string, Ended>();

/** An action's ended Workers, asked for only once unfolded. */
function EndedWorkers({ at, action, count }: { at: Place; action: string; count: number }) {
  const key = rowKey("ended", at.service, at.project, action);
  const open = useOverview((s) => !!s.expanded[key]);
  const [found, setFound] = useState<Ended>(() => endedShown.get(key) ?? null);
  const { service, project, off } = at;
  const reachable = !off;
  useEffect(() => {
    const connection = useApp.getState().connections.find((c) => c.id === service);
    if (!open || !connection || !reachable) return;
    const controller = new AbortController();
    const show = (answer: Ended) => {
      if (controller.signal.aborted) return;
      endedShown.set(key, answer);
      setFound(answer);
    };
    connectionClient(connection).plugin(PLUGIN_ID)
      .get<{ workers: Attempt[]; more: number }>(`/projects/${encodeURIComponent(project)}/actions/${encodeURIComponent(action)}/workers`, { signal: controller.signal })
      .then((answer) => show({ rows: answer.workers, more: answer.more }))
      .catch((error: unknown) => show({ error: error instanceof Error ? error.message : String(error) }));
    return () => controller.abort();
  }, [open, key, service, project, action, count, reachable]);
  return (
    <>
      <button type="button" className="ov-fold" aria-expanded={open} onClick={() => setExpanded(key, !open)}>
        {count} ended {count === 1 ? "Worker" : "Workers"}
      </button>
      {open && (
        <div className="ov-wide">
          {!found && <p className="ov-quiet">{reachable ? "Loading…" : off}</p>}
          {found && "error" in found && <p className="form-error" role="alert">{found.error}</p>}
          {found && "rows" in found && (
            <ul className="ov-list" aria-label={`Ended Workers of ${action}`}>
              {found.rows.map((w) => {
                const row = rowKey("worker", service, project, w.id);
                return (
                  <li key={w.id} className="ov-row" data-state={w.status}>
                    <Go row={row} off={off} onGo={() => void openWorker(service, project, w.id, row)} label={`Open ${w.id} of ${action} in ${project}`}>{w.id}</Go>
                    <strong>{stateWords(w.status)}</strong>
                    <span>{w.tool} {w.model ?? "(its default model)"}</span>
                    {w.closed_at != null && <Age times={at.times} time={w.closed_at} before="ended " />}
                    <span>{usageWords(w)}</span>
                  </li>
                );
              })}
              {found.more > 0 && <li className="ov-quiet">and {found.more} older ones, in the project's Progress tab</li>}
            </ul>
          )}
        </div>
      )}
    </>
  );
}

function Action({ action, at }: { action: ActionRow; at: Place }) {
  const row = rowKey("action", at.service, at.project, action.id);
  return (
    <li className="ov-row" data-state={action.state}>
      <span className="ov-id">{action.id}</span>
      <span>{action.title}</span>
      <strong>{stateWords(action.state)}</strong>
      {action.reason && <span className="ov-quiet">{action.reason}</span>}
      {action.worker && (
        <Go row={row} off={at.off} onGo={() => void openWorker(at.service, at.project, action.worker!, row)}
          label={`Open ${action.worker} of ${action.id} in ${at.project}`}>{action.worker}</Go>
      )}
      {action.ended > 0 && <EndedWorkers at={at} action={action.id} count={action.ended} />}
    </li>
  );
}

function progressWords(body: Loaded): string {
  const actions = body.coverage.actions;
  if (!body.plan || !actions) return "No plan yet, so no progress to show";
  return `${body.plan.id}: ${actions.accepted} of ${actions.total} actions accepted${actions.skipped ? `, ${actions.skipped} skipped` : ""}`;
}

/** The plan's usage, and for how many of its Workers it is known: a total with gaps is a lower bound. */
export function planUsage(body: Loaded): string {
  const { measured, partial, unmeasured } = body.coverage.workers;
  const all = measured + partial + unmeasured;
  if (!body.plan) return "No plan, so no usage of one";
  const known = body.usage.noncached;
  const gaps = partial + unmeasured + body.usage.unknown > 0;
  const total = known == null ? "Usage not measured" : `${gaps ? "At least " : ""}${formatTokens(known)} noncached tokens`;
  if (!all) return `${total}; no Worker has started in this plan`;
  return `${total}; measured in full for ${measured} of ${all} Workers${partial ? `, in part for ${partial}` : ""}${unmeasured ? `, not at all for ${unmeasured}` : ""}`;
}

function Roles({ body, times }: { body: Loaded; times: Times }) {
  return Object.entries(body.roles).map(([role, r]) => (
    <span key={role}>
      {NEEDS[role] ?? role}: {r.tool ? `${r.tool}${r.model ? ` ${r.model}` : ""}, ` : ""}
      {r.started ? <Health health={r.health} times={times} /> : "not started"}
    </span>
  ));
}

function LoadedProject({ body, at }: { body: Loaded; at: Place }) {
  const key = rowKey("actions", at.service, at.project);
  const open = useOverview((s) => !!s.expanded[key]);
  const others = body.attention.filter((w) => w.needs !== "owner");
  const { coverage, usage } = body;
  return (
    <>
      {body.plan?.direction && <p className="ov-quiet">{body.plan.direction}</p>}
      <p className="ov-facts">
        <span>{progressWords(body)}</span>
        {coverage.actions && coverage.actions.total > 0 && (
          <progress className="ov-bar" aria-hidden="true" value={coverage.actions.accepted} max={coverage.actions.total} />
        )}
      </p>
      <p>{planUsage(body)}</p>
      {usage.unassigned > 0 && <p className="ov-quiet">{usage.unassigned} usage records belong to no plan and are not counted</p>}
      {usage.budgets.map((b) => (
        <p key={b.scope}>
          Budget of {b.scope}: {b.measured == null ? "nothing measured" : `${b.unknown ? "at least " : ""}${formatTokens(b.measured)}`} of {formatTokens(b.limit)}
          {b.mode === "control" ? ", stops work when reached" : ", only watched"}
        </p>
      ))}
      <p className="ov-quiet ov-facts"><Roles body={body} times={at.times} /></p>
      {body.issues.map((issue) => <p key={issue} className="ov-problem">{issue}</p>)}
      {others.length > 0 && (
        <>
          <h5>Held up</h5>
          <ul className="ov-list" aria-label={`What holds ${at.project} up`}>
            {others.map((w, i) => <WaitRow key={`${w.kind}/${w.worker ?? w.role ?? w.action ?? i}`} wait={w} at={at} list="held" />)}
          </ul>
        </>
      )}
      {body.attention_more > 0 && <p className="ov-quiet">and {body.attention_more} more things waiting in this project</p>}
      <h5>Workers</h5>
      {body.workers.length === 0 ? <p className="ov-quiet">None open</p> : (
        <ul className="ov-list" aria-label={`Open Workers of ${at.project}`}>
          {body.workers.map((w) => <WorkerRow key={w.id} worker={w} at={at} />)}
          {body.workers_more > 0 && <li className="ov-quiet">and {body.workers_more} more open ones</li>}
        </ul>
      )}
      {body.settled && <SettledQuestions at={at} settled={body.settled} />}
      {body.consultations_ended > 0 && <EndedWorkers at={at} action="consultations" count={body.consultations_ended} />}
      {body.actions.length > 0 && (
        <>
          <button type="button" className="ov-fold" aria-expanded={open} onClick={() => setExpanded(key, !open)}>
            Actions ({body.actions.length + body.actions_more})
          </button>
          {open && (
            <ul className="ov-list" aria-label={`Actions of ${at.project}`}>
              {body.actions.map((a) => <Action key={a.id} action={a} at={at} />)}
              {body.actions_more > 0 && <li className="ov-quiet">and {body.actions_more} more, in the project's Progress tab</li>}
            </ul>
          )}
        </>
      )}
    </>
  );
}

const Project = memo(function Project({ service, name, body, times, off, pending }: {
  service: string; name: string; body: ProjectBody | undefined; times: Times; off: string; pending: boolean;
}) {
  const at = { service, project: name, times, off };
  const row = rowKey("project", service, name);
  return (
    <li className="ov-project" aria-label={`Project ${name}`}>
      <h4>
        <span>{name}</span>
        {body?.loaded && <span className="ov-tag" data-state={body.run_state}>{words(body.run_state)}</span>}
        <Go row={row} off={off} label={`Open project ${name}`} onGo={() => void openProjectFrom(service, name, row)}>Open project</Go>
      </h4>
      {body?.problem && (
        <p className="ov-problem">
          {body.problem.kind === "older" ? "Its records are of a version this service cannot read: " : "Its records cannot be read: "}{body.problem.text}
        </p>
      )}
      {body?.as_of != null && <p className="ov-problem"><Age times={times} time={body.as_of} before="What follows was read " /></p>}
      {pending && !body?.loaded && !body?.problem && <p className="ov-quiet">Still being read</p>}
      {body?.loaded && <LoadedProject body={body} at={at} />}
    </li>
  );
}, (a, b) => a.body === b.body && a.off === b.off && a.pending === b.pending && a.name === b.name && a.service === b.service
  // The clocks only drift apart by an answer's travel time; a new pair matters after a restart or a changed clock.
  && Math.abs(secondsSince(a.times, 0) - secondsSince(b.times, 0)) < 2);

function whyOff(data: ServiceData | undefined): string {
  if (!data || data.state === "loading") return "The service has not answered yet";
  return data.state === "ok" || data.state === "older" ? "" : `${SERVICE[data.state]}: nothing of it can be opened now`;
}

const HINTS: Partial<Record<ServiceData["state"], string>> = {
  older: "This service is older than the overview and only names its projects: it does not say here what waits for you. Update it to see more.",
  off: "The Relay plugin is not turned on there.",
};

function ServiceSection({ connection, name, onScreen }: { connection: Connection; name: string; onScreen: boolean }) {
  const { id, url, clientId } = connection;
  const saved = useOverview((s) => s.services[id]);
  const data = saved?.url === url ? saved : undefined;
  const live = hasLiveToken(connection);
  useEffect(() => {
    if (onScreen) return watchService(connection);
    // `connection` is also a new object after a renewed token, which is no reason to ask again.
  }, [id, url, clientId, live, onScreen]);
  const state = data?.state ?? "loading";
  const off = whyOff(data);
  const old = state === "offline" || state === "error" || state === "signed-out";
  return (
    <section className="ov-service" aria-label={`Service ${name}`} data-state={state}>
      <h3>{name} <span className="ov-quiet">{url}</span></h3>
      <p className="ov-facts">
        <span role="status">{SERVICE[state]}{data?.error ? `: ${data.error}` : ""}{data?.slow && state !== "loading" ? ". Slow to answer" : ""}</span>
        {data?.at != null && <Age times={null} time={data.at} before={old ? "What follows is from its last answer, " : "answered "} />}
        {(state === "signed-out" || state === "offline" || state === "error") && (
          <button type="button" onClick={() => useApp.getState().switchTo(id)}>{state === "signed-out" ? "Sign in there" : "Go to this service"}</button>
        )}
      </p>
      {HINTS[state] && <p className="ov-quiet">{HINTS[state]}</p>}
      {old && data?.at == null && <p className="ov-quiet">Nothing is known of its projects.</p>}
      {state === "ok" && data!.projects.length === 0 && <p className="ov-quiet">No open projects.</p>}
      <ul className="ov-projects" aria-label={`Projects of ${name}`}>
        {data?.projects.map((p) => (
          <Project key={`${p}/${data.bodies[p]?.created_at}`} service={id} name={p} body={data.bodies[p]} times={data} off={off} pending={data.pending.includes(p)} />
        ))}
      </ul>
      {!!data?.closed && <p className="ov-quiet">{data.closed} closed {data.closed === 1 ? "project is" : "projects are"} not shown or read</p>}
    </section>
  );
}

interface Need {
  key: string;
  service: string;
  project: string;
  /** Seconds it has waited. */
  age: number;
  wait?: Wait;
  draft?: Draft;
}

/** Everything that waits for the person, and what they wrote for questions no longer listed; the longest waiting first. */
function needsOf(connections: Connection[], services: Record<string, ServiceData>, drafts: Record<string, Draft>): Need[] {
  const needs = connections.flatMap((c) => {
    const data = services[c.id];
    if (!data || data.url !== c.url) return [];
    return data.projects.flatMap((project) => {
      const body = data.bodies[project];
      if (!body?.loaded) return [];
      return body.attention.filter((w) => w.needs === "owner").map((wait): Need => {
        const key = wait.ask ? keyOf(targetOf(c, body, wait)) : rowKey(c.id, project, wait.kind, wait.worker ?? wait.question ?? wait.role ?? wait.action ?? "");
        return { key, wait, project, service: c.id, age: wait.since == null ? 0 : secondsSince(data, wait.since), draft: drafts[key] };
      });
    });
  });
  const listed = new Set(needs.map((n) => n.key));
  for (const [key, draft] of Object.entries(drafts)) {
    const { connection, project, asked_at } = draft.target;
    if (!listed.has(key)) needs.push({ key, project, service: connection, age: secondsSince(services[connection] ?? { at: null, now: Date.now() / 1000 }, asked_at), draft });
  }
  return needs.filter((n) => !n.draft?.dismissed).sort((a, b) => b.age - a.age);
}

function NeedsYou({ connections, names }: { connections: Connection[]; names: Record<string, string> }) {
  const services = useOverview((s) => s.services);
  const drafts = useDecisions((s) => s.drafts);
  const rows = useMemo(() => needsOf(connections, services, drafts), [connections, services, drafts]);
  const waiting = rows.filter((n) => n.wait && n.draft?.step !== "done").length;
  const more = connections.flatMap((c) => Object.values(services[c.id]?.url === c.url ? services[c.id].bodies : {})
    .flatMap((body) => (body.loaded && body.owner_more ? [`${body.owner_more} more in ${names[c.id]} › ${body.name}`] : [])));
  const unknown = connections.filter((c) => services[c.id]?.url !== c.url || services[c.id].state !== "ok" || services[c.id].pending.length > 0);
  useEffect(() => cleanUp(connections, services), [connections, services]);
  return (
    <section aria-label="Needs you">
      <h3>Needs you ({waiting}{more.length ? "+" : ""})</h3>
      {waiting === 0 && <p className="ov-quiet">{unknown.length === connections.length ? "Not known yet." : unknown.length ? "Nothing, as far as is known." : "Nothing."}</p>}
      <ul className="ov-list" aria-label="What needs you">
        {rows.map(({ key, wait, draft, project, service }) => {
          const data = services[service];
          const connection = connections.find((c) => c.id === service);
          const at = { service, project, times: data ?? { at: null, now: 0 }, off: whyOff(data?.url === connection?.url ? data : undefined) };
          const where = `${names[service] ?? "A removed service"} › ${project}`;
          if (wait && !wait.ask) return <WaitRow key={key} list="needs" wait={wait} where={where} at={at} />;
          const settled = !at.off && !data.pending.includes(project);
          return <DecisionRow key={key} id={key} wait={wait} target={draft?.target ?? targetOf(connection!, data.bodies[project], wait!)} where={where} at={at} settled={settled} />;
        })}
      </ul>
      {more.length > 0 && <p className="ov-quiet">Not listed here: {more.join(", ")}. They show as these are dealt with.</p>}
      {unknown.length > 0 && <p className="ov-quiet">Not all is known: {unknown.map((c) => names[c.id]).join(", ")} {unknown.length === 1 ? "has" : "have"} not given a full, current answer.</p>}
    </section>
  );
}

/** Every connected service's open Relay projects, what needs the person first (docs/0_10_ui.md). */
export function Overview() {
  const connections = useApp((s) => s.connections);
  const views = useApp((s) => s.connectionViews);
  const names = useMemo(() => serviceNames({ connections, connectionViews: views }), [connections, views]);
  const ref = useRef<HTMLDivElement>(null);
  const onScreen = useOnScreen(ref);

  useEffect(() => forgetServices(connections.map((c) => c.id)), [connections]);

  useLayoutEffect(() => {
    ref.current!.scrollTop = useOverview.getState().scroll;
  }, []);

  // Asked for, not merely shown again: the keyboard goes to the row it left by, or else to the page.
  const asked = useOverview((s) => s.asked);
  useLayoutEffect(() => {
    if (!asked) return;
    const page = ref.current!;
    const { row } = useOverview.getState();
    const from = row && [...page.querySelectorAll<HTMLElement>("[data-row]")].find((e) => e.dataset.row === row);
    (from || page).focus({ preventScroll: true });
    useOverview.setState({ row: null, asked: false });
  }, [asked]);

  return (
    <div ref={ref} className="view overview" tabIndex={-1} aria-label="Overview" role="region"
      onScroll={(event) => useOverview.setState({ scroll: event.currentTarget.scrollTop })}>
      <h2>Overview</h2>
      <NeedsYou connections={connections} names={names} />
      {connections.map((c) => <ServiceSection key={c.id} connection={c} name={names[c.id]} onScreen={onScreen} />)}
      <details className="ov-legend">
        <summary>What the numbers mean</summary>
        <p>Progress is how many of the current plan's actions were accepted, of all of them. Skipped ones are counted apart, never as done.</p>
        <p>
          Usage is the plan's noncached tokens, as far as Relay could read them from the agents' logs. Its coverage is how many of the plan's started
          Workers were measured in full. With any gap the total says "at least", and what was not measured says so instead of showing 0.
        </p>
        <p>Health is what Relay last saw of a session. After a minute without a new look it counts as unknown.</p>
      </details>
    </div>
  );
}
