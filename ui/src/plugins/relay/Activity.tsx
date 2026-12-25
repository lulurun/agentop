import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ApiError } from "../../api/client";
import { SelectField } from "../../components/Select";
import { useArea } from "../../components/Workbench";
import { useApp, type ViewOwner } from "../../store";
import { other, type TabContent } from "../../tabs";
import type { PluginContext } from "../types";
import {
  aboutQuery, activityPath, keep, kept, SHOWS, withNewest, withOlder,
  type ActivityPage, type ActivityRecord, type Filter, type Show, type Step,
} from "./activity";
import { noRoute, nothingLeft, workerTab, type Found } from "./overview";
import { useOnScreen } from "../../components/onScreen";
import { latestOnly, when } from "./progress";
import { FEATURE } from "./state";

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
const idOf = (ref: string) => ref.slice(ref.indexOf("/") + 1);
const kindOf = (ref: string) => ref.slice(0, ref.indexOf("/"));
const FILTERS = ["action", "worker", "question"];

interface Ways {
  only(id: string): void;
  file(path: string): void;
  worker(id: string): void;
  looking: { id: string; error: string } | null;
}

function Link({ at, to, record, ways }: { at: string; to: string; record: ActivityRecord; ways: Ways }) {
  const { label, state, gone, path } = record;
  const kind = kindOf(to);
  const looking = ways.looking?.id === `${at} ${to}` ? ways.looking : null;
  const known = !to.includes("?");
  return (
    <li>
      {path ? <button type="button" className="ov-go" title={`Open ${path}`} onClick={() => ways.file(path)}>{label}</button>
        : record.commit ? <code title={record.commit}>{label}</code>
        : FILTERS.includes(kind) && known ? <button type="button" className="ov-go" title={`Show only the steps of ${label}`} onClick={() => ways.only(idOf(to))}>{label}</button>
        : <span>{label}</span>}
      {!record.commit && !(path && kind === "report") && <span className="ov-quiet"> {state}</span>}
      {kind === "worker" && !gone && (
        <> <button type="button" className="ov-go" aria-disabled={(!!looking && !looking.error) || undefined} aria-label={`Open the session of ${label}`}
          onClick={() => ways.worker(`${at} ${to}`)}>{looking && !looking.error ? "Opening…" : "Open"}</button></>
      )}
      {looking?.error && <span className="form-error" role="alert"> {looking.error}</span>}
    </li>
  );
}

function StepRow({ step, below, records, ways }: { step: Step; below: Step | undefined; records: ActivityPage["records"]; ways: Ways }) {
  // A signoff is recorded as several steps with one reason.
  const repeated = !!step.why && step.story != null && below?.story === step.story && below.why === step.why;
  const facts = [step.decision && "Decision", step.trouble && "Trouble"].filter(Boolean).join(", ");
  return (
    <div className="activity-step" data-trouble={step.trouble || undefined}>
      <p><strong>{step.text}</strong></p>
      <p className="ov-quiet ov-facts">
        <span>{step.at == null ? "Time not recorded" : <time dateTime={new Date(step.at * 1000).toISOString()}>{when(step.at)}</time>}</span>
        {step.by && <span>By {step.by}</span>}
        {facts && <span>{facts}</span>}
      </p>
      {step.clock_back && <p className="ov-problem">The clock was set back before this step: it was recorded after the one below.</p>}
      {step.about && <p>{step.about}</p>}
      {step.why && <p>Why: {repeated ? "the same reason as in the step below" : step.why}</p>}
      {!step.why && step.why_missing && <p className="ov-quiet">{step.why_missing}</p>}
      {step.result && <p>{step.result}</p>}
      {step.links.length > 0 && (
        <ul className="activity-links" aria-label="Records of this step, as they are now">
          {step.links.map((ref) => records[ref] && <Link key={ref} at={step.id} to={ref} record={records[ref]} ways={ways} />)}
        </ul>
      )}
    </div>
  );
}

function StoryHeading({ story, records }: { story: string | null; records: ActivityPage["records"] }) {
  const record = story ? records[story] : undefined;
  if (!record) return <h3>The project</h3>;
  return <h3>{record.label}{record.title && `: ${record.title}`} <span className="ov-quiet">{record.state}</span></h3>;
}

type Load = { busy: "newest" | "older" | null; error: string; older: boolean; stale: boolean };
const IDLE: Load = { busy: null, error: "", older: false, stale: false };

/** What was decided and what happened in one project, newest first, a page at a time (docs/0_10_ui.md). */
export function ActivityList({ plugin, project }: { plugin: PluginContext; project: string }) {
  // The service this list was opened on, whatever is shown later.
  const connection = useRef(useApp.getState().activeId).current;
  const key = `${connection}\n${project}`;
  const [filter, setFilter] = useState<Filter>(() => kept(key)?.filter ?? { show: "main", about: "" });
  const [page, setPage] = useState<ActivityPage | null>(() => kept(key)?.page ?? null);
  const [load, setLoad] = useState<Load>(IDLE);
  const [typed, setTyped] = useState(filter.about);
  const [wrong, setWrong] = useState("");
  const [looking, setLooking] = useState<Ways["looking"]>(null);
  const requests = useMemo(latestOnly, []);
  const lookups = useMemo(latestOnly, []);
  const area = useArea();
  const ref = useRef<HTMLDivElement>(null);
  const scroll = useRef(kept(key)?.scroll ?? 0);
  const onScreen = useOnScreen(ref);

  useEffect(() => keep({ key, filter, page, scroll: scroll.current }), [key, filter, page]);
  useLayoutEffect(() => {
    ref.current!.scrollTop = scroll.current;
  }, []);

  const ask = useCallback(async (wanted: Filter, before?: string) => {
    const current = requests.begin();
    setLoad({ ...IDLE, busy: before ? "older" : "newest" });
    try {
      const found = await plugin.client.get<ActivityPage>(activityPath(project, wanted, before), { signal: current.signal });
      if (!current()) return;
      setPage((shown) => (before && shown ? withOlder(shown, found) : withNewest(shown, found)));
      setLoad(IDLE);
    } catch (error) {
      if (!current()) return;
      setLoad({ busy: null, error: noRoute(error) ? "" : message(error), older: noRoute(error), stale: !!before && error instanceof ApiError && error.status === 409 });
    }
  }, [plugin, project, requests]);

  // Again each time it is shown: nothing asks while it is not.
  useEffect(() => {
    if (!onScreen) return;
    void ask(filter);
    return () => requests.cancel();
  }, [ask, requests, filter, onScreen]);
  useEffect(() => () => lookups.cancel(), [lookups]);

  const choose = (next: Filter) => {
    setTyped(next.about);
    setWrong("");
    if (next.show === filter.show && next.about === filter.about) return;
    setPage(null);
    setLooking(null);
    scroll.current = 0;
    ref.current!.scrollTop = 0;
    setFilter(next);
  };
  const anew = () => {
    setPage(null);
    void ask(filter);
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (aboutQuery(typed)) choose({ ...filter, about: typed.trim().toUpperCase() });
    else setWrong("Give an ID, such as M1A2, P1/M1A2, W3 or Q4.");
  };

  const open = (content: TabContent, mode: "tab" | "replace") => {
    const owner: ViewOwner = { connection, feature: FEATURE, project };
    useApp.getState().openTabIn(owner, content, other(area), mode);
  };
  const ways: Ways = {
    looking,
    only: (id) => {
      choose({ ...filter, about: id });
      // The button used is gone with its row.
      ref.current?.focus({ preventScroll: true });
    },
    file: (path) => open({ kind: "file", file: { sessionId: project, source: "project", path } }, "replace"),
    worker: (id) => {
      const current = lookups.begin();
      const worker = id.slice(id.lastIndexOf("/") + 1);
      setLooking({ id, error: "" });
      plugin.client.get<Found>(`/projects/${encodeURIComponent(project)}/activity/workers/${worker}/session`, { signal: current.signal }).then((found) => {
        if (!current()) return;
        const content = workerTab(found);
        setLooking(content ? null : { id, error: nothingLeft(found) });
        if (content) open(content, "tab");
      }, (error: unknown) => current() && setLooking({ id, error: `Could not look ${worker} up: ${message(error)}` }));
    },
  };

  const items = page?.items ?? [];
  const older = page?.older;
  const about = page?.about.map((a) => page.records[a]).filter(Boolean) ?? [];
  return (
    <div ref={ref} className="view activity" tabIndex={-1} role="region" aria-label={`Activity of ${project}`} aria-busy={!!load.busy}
      onScroll={(event) => {
        scroll.current = event.currentTarget.scrollTop;
        const state = kept(key);
        if (state) state.scroll = scroll.current;
      }}>
      <h2>Activity of {project}</h2>
      <div className="activity-filters">
        <SelectField className="activity-show" compact label="Show" value={filter.show} options={SHOWS} onChange={(show) => choose({ ...filter, show: show as Show })} />
        <form onSubmit={submit}>
          <label>
            Action, Worker or question
            <input value={typed} placeholder="All" spellCheck={false} autoComplete="off" aria-invalid={!!wrong || undefined} onChange={(e) => setTyped(e.target.value)} />
          </label>
          <button type="submit">Filter</button>
          {filter.about && <button type="button" onClick={() => choose({ ...filter, about: "" })}>Show all</button>}
        </form>
        <button type="button" onClick={() => void ask(filter)} disabled={!!load.busy}>Refresh</button>
      </div>
      {wrong && <p className="form-error" role="alert">{wrong}</p>}
      {about.map((r) => <p key={r.label}>Only {r.label}{r.title && `: ${r.title}`} <span className="ov-quiet">{r.state}</span></p>)}
      {filter.show === "main" && <p className="ov-quiet">Messages and readings of usage and quota are left out. “Everything” has them.</p>}
      {load.older && <p role="alert">This service is older than the activity list, so it cannot give it. Update the service to see what was decided and why. The Progress tab still works.</p>}
      {load.error && (
        <div role="alert">
          <p className="form-error">{items.length ? `What follows may be out of date: ${load.error}` : load.error}</p>
          {load.stale && <button type="button" onClick={anew}>Start again from the newest</button>}
        </div>
      )}
      {!page && load.busy && <p className="ov-quiet" role="status">Loading…</p>}
      {page && (
        <>
          <ol className="activity-list" aria-label="Steps, newest first">
            {items.map((step, i) => (
              <li key={step.id}>
                {(i === 0 || items[i - 1].story !== step.story) && <StoryHeading story={step.story} records={page.records} />}
                <StepRow step={step} below={items[i + 1]} records={page.records} ways={ways} />
              </li>
            ))}
          </ol>
          <p className="ov-quiet" role="status">
            {load.busy === "older" ? "Loading older steps…" : `${items.length === 1 ? "1 step" : `${items.length} steps`} shown${
              !older ? ", back to the first one recorded" : page.looked_back_to != null ? `. Looked back to ${when(page.looked_back_to)}` : ""}.`}
          </p>
          {older && (
            <button type="button" className="activity-older" aria-disabled={!!load.busy || undefined} onClick={() => !load.busy && void ask(filter, older)}>
              {page.looked_back_to != null ? "Look further back" : "Older steps"}
            </button>
          )}
        </>
      )}
    </div>
  );
}
