import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { connectionClient, useApp } from "../../store";
import {
  ANSWER_MAX, dismiss, edit, editAgain, look, rebase, sameSeen, send, useDecisions,
  type Draft, type Outcome, type QuestionView, type Target,
} from "./decisions";
import { openPlan, openProjectFrom, openWorker, rowKey, setExpanded, useOverview, type Rule, type Wait } from "./overview";
import { Age, Go, type Place, type Times } from "./OverviewParts";
import { PLUGIN_ID } from "./state";

const BY: Record<string, string> = { owner: "the owner", paxton: "Paxton, with the checked recommendation", timeout: "Relay, taking the checked recommendation at the deadline" };

/** What happens if nobody answers, by the service's own rules and clock. */
function Without({ rule, at, times }: { rule: Rule; at: number | null; times: Times }) {
  switch (rule) {
    case "owner": return <>Without your answer: nothing. Only you can decide this, and it has no deadline.</>;
    case "stale": return <>What it was asked about has changed, so nothing is taken without you. Fox should ask again; you can still answer.</>;
    case "taken": return <>Without your answer the recommendation is taken <Age times={times} time={at!} left />.</>;
    case "check": return <>Without your answer: nothing yet, as no expert's check of this recommendation has passed. One that passes lets it be taken, <Age times={times} time={at!} before="at the earliest " left />.</>;
    case "closing": return <>The project is closing: no answer is taken any more.</>;
    case "replaced": return <>It belongs to an earlier plan: no answer is taken any more.</>;
  }
}

function Said({ children }: { children: string }) {
  return <p className="ov-said" dir="auto">{children}</p>;
}

/** What a question ended as: who, when, and with which words. */
export function Ended({ outcome, times }: { outcome: Outcome; times: Times }) {
  const { state, answer, cancelled } = outcome;
  return (
    <>
      {answer && (
        <>
          <p>Answered by {BY[answer.by] ?? answer.by}{answer.at != null && <>, <Age times={times} time={answer.at} /></>}{answer.revision > 1 && `, as answer ${answer.revision}`}:</p>
          <Said>{answer.text}</Said>
        </>
      )}
      {state === "cancelled" && cancelled && (
        <p>
          Cancelled{cancelled.at != null && <> <Age times={times} time={cancelled.at} /></>}: {cancelled.reason || "no reason was recorded"}
          {cancelled.replaced_by && `. ${cancelled.replaced_by} replaces it`}
        </p>
      )}
    </>
  );
}

function verdict({ sent, result, note }: Draft, id: string): string {
  if (!result) return note;
  if (result.yours === "current") return result.state === "cancelled" ? `Your answer was recorded, and ${id} was cancelled since.` : "Your answer is recorded.";
  if (result.yours === "replaced") return "Your answer was recorded, and another one has replaced it since.";
  const lost = sent ? "Your answer was not recorded" : "Your answer was not sent";
  if (result.state === "answered") return `${lost}: ${id} already had one.`;
  if (result.state === "cancelled") return `${lost}: ${id} no longer waits.`;
  return `${lost}: ${result.rule === "closing" ? "the project is closing or closed" : `${id} belongs to an earlier plan`}.`;
}

function Result({ id, draft, at }: { id: string; draft: Draft; at: Place }) {
  const { result, target } = draft;
  const mine = !!result?.yours;
  const row = rowKey("result", id);
  return (
    <div className="ov-decide" role="status">
      <p><strong>{verdict(draft, target.question)}</strong></p>
      {result && <Ended outcome={result} times={at.times} />}
      {!mine && draft.text && <><p className="ov-quiet">What you wrote:</p><Said>{draft.text}</Said></>}
      <div className="ov-facts">
        <button type="button" onClick={() => dismiss(id)}>Done</button>
        {result?.state === "answered" && (
          <Go row={row} off={at.off} onGo={() => void openProjectFrom(at.service, at.project, row, true)}>To change it, tell Paxton</Go>
        )}
      </div>
    </div>
  );
}

function Context({ id, view, at }: { id: string; view: QuestionView; at: Place }) {
  const { service, project, off, times } = at;
  const row = (what: string) => rowKey("context", id, what);
  return (
    <>
      {view.action && <p>It holds up {view.action.id}, {view.action.title} ({view.action.status}), of {view.plan}.</p>}
      {view.queued_plan && <p>{view.queued_plan} is about to replace this plan, which cancels the question.</p>}
      {view.changed.length > 0 && <p>Changed since it was asked: {view.changed.join(", ")}.</p>}
      {view.supersedes && <p>It replaces {view.supersedes}.</p>}
      {view.checks.length > 0 && (
        <ul className="ov-list" aria-label={`Checks of ${view.id}`}>
          {view.checks.map((c) => (
            <li key={c.worker} className="ov-row">
              <span>
                {c.worker} ({c.tool}{c.model && ` ${c.model}`}){" "}
                {c.state === "checking" ? "is checking" : c.state === "ended" ? "ended without a verdict on" : `gave ${c.score ?? "no score"} of 100, over ${view.needed} passes, to`}{" "}
                {c.recommendation === view.seen.recommendation ? "this recommendation" : "an earlier recommendation"}
              </span>
              {c.at != null && <Age times={times} time={c.at} />}
              <Go row={row(c.worker)} off={off} label={`Open ${c.worker}, which checks ${view.id}`} onGo={() => void openWorker(service, project, c.worker, row(c.worker))}>Open {c.worker}</Go>
              {c.state === "checked" && (
                <Go row={row(`${c.worker}/report`)} off={off} onGo={() => void openWorker(service, project, c.worker, row(`${c.worker}/report`), true)}>{c.worker}'s report</Go>
              )}
            </li>
          ))}
        </ul>
      )}
      <div className="ov-facts">
        <Go row={row("paxton")} off={off} onGo={() => void openProjectFrom(service, project, row("paxton"), true)}>Open Paxton</Go>
        <Go row={row("plan")} off={off} onGo={() => void openPlan(service, project, row("plan"))}>Open the plan and its reports</Go>
        {view.workers.map((w) => (
          <Go key={w} row={row(w)} off={off} onGo={() => void openWorker(service, project, w, row(w))}>Open {w}, at work on {view.action?.id}</Go>
        ))}
      </div>
    </>
  );
}

/** What differs from the question the draft was begun on. */
function Changed({ id, draft, view }: { id: string; draft: Draft; view: QuestionView }) {
  const { basis } = draft;
  return (
    <div className="ov-changed" role="alert">
      <p><strong>{view.id} changed since you began.</strong> Nothing is sent until you have read it as it is above.</p>
      {basis.recommend !== view.recommend && <><p>The recommendation was:</p><Said>{basis.recommend}</Said></>}
      {!basis.seen.stale && view.seen.stale && <p>What it was asked about has changed.</p>}
      {!basis.owner_only && view.owner_only && <p>Only you can decide it now.</p>}
      <button type="button" onClick={() => rebase(id, view)}>I have read it</button>
    </div>
  );
}

function Form({ id, target, view, draft, off }: { id: string; target: Target; view: QuestionView; draft: Draft | undefined; off: string }) {
  const hint = useId();
  const confirm = useRef<HTMLDivElement>(null);
  const step = draft?.step ?? "edit";
  const accepting = !!draft?.accepting;
  const changed = !!draft && step === "edit" && !sameSeen(draft.basis.seen, view.seen);
  const text = draft?.text ?? "";
  const busy = step === "sending";
  useLayoutEffect(() => {
    if (accepting) confirm.current?.focus();
  }, [accepting]);
  if (view.rule === "closing" || view.rule === "replaced") return text ? <><p className="ov-quiet">What you wrote:</p><Said>{text}</Said></> : null;
  const why = off || (changed ? "Read what changed first" : "");
  const long = text.trim().length > ANSWER_MAX;
  const noText = long ? `An answer can have ${ANSWER_MAX} characters; this has ${text.trim().length}` : !text.trim() ? "Write an answer first" : "";
  const noAccept = view.cut ? "The recommendation is too long to show in full, so it can't be accepted here" : "";
  const button = (label: string, stop: string, act: () => void, primary = false) => (
    <button type="button" className={primary ? "primary" : undefined} aria-disabled={!!stop || busy || undefined} title={stop || undefined}
      onClick={() => !stop && !busy && act()}>{label}</button>
  );
  if (step === "unsure" || busy) {
    const { accept, answer } = draft!.sent!;
    return (
      <div className="ov-decide">
        <p role="status">{busy ? "Sending…" : draft!.note}</p>
        {accept ? <p>Your answer: the recommendation, as shown.</p> : <><p className="ov-quiet">Your answer:</p><Said>{answer!}</Said></>}
        {!busy && (
          <div className="ov-facts">
            {button("Send it again", off, () => void send(id), true)}
            {button("Write another", "", () => editAgain(id))}
            <span className="ov-quiet">Sending again never records it twice.</span>
          </div>
        )}
      </div>
    );
  }
  return (
    <div className="ov-decide">
      {draft?.note && <p className="form-error" role="alert">{draft.note}</p>}
      {changed && <Changed id={id} draft={draft} view={view} />}
      {accepting ? (
        <div ref={confirm} tabIndex={-1} role="group" aria-label={`Accept the recommendation of ${view.id}`}>
          <p>This records the recommendation above as your answer{view.close_as ? `, which lets Fox close ${view.action?.id} as ${view.close_as}` : ""}.</p>
          <div className="ov-facts">
            {button("Record it", why, () => void send(id), true)}
            {button("Go back", "", () => edit(id, target, view, { accepting: false }))}
          </div>
        </div>
      ) : (
        <>
          <div className="ov-facts">{button("Accept the recommendation", why || noAccept, () => edit(id, target, view, { accepting: true }), true)}</div>
          {view.close_as && <p id={hint} className="ov-quiet">Only the exact answer "approve {view.close_as}" lets Fox close {view.action?.id} as {view.close_as}.</p>}
          <label className="field">Or another answer to {view.id}
            <textarea rows={3} value={text} dir="auto" aria-describedby={view.close_as ? hint : undefined} onChange={(e) => edit(id, target, view, { text: e.target.value })} />
          </label>
          {long && <p className="form-error" role="alert">{noText}</p>}
          <div className="ov-facts">
            {button("Send this answer", why || noText, () => void send(id))}
            {off && <span className="ov-quiet">{off}. What you write is kept.</span>}
          </div>
        </>
      )}
    </div>
  );
}

const nameKey = (rule: Rule, seen: QuestionView["seen"]) => [rule, seen.revision, seen.recommendation, seen.answers, seen.stale].join("/");

/** A question for the owner, and what they wrote for it, also once it no longer waits. */
export function DecisionRow({ id, target, wait, at, where, settled }: {
  id: string; target: Target; wait?: Wait; at: Place; where: string;
  /** The service's list is current, so a question missing from it no longer waits. */
  settled: boolean;
}) {
  const fold = rowKey("decide", id);
  const open = useOverview((s) => !!s.expanded[fold]);
  const draft = useDecisions((s) => s.drafts[id]);
  const detail = useDecisions((s) => s.details[id]);
  const row = useRef<HTMLLIElement>(null);
  const { times, off } = at;
  const ask = wait?.ask;
  const step = draft?.step;
  const listed = ask ? nameKey(ask.rule, ask.seen) : "";
  // An answer of unknown fate, or a draft whose question left the list: only the service can say.
  const unsettled = settled && (step === "unsure" || (step === "edit" && !ask));
  const retry = unsettled && detail?.error ? times.at : 0;
  useEffect(() => {
    if (unsettled || (open && !off && ask)) void look(id, target);
    // The key names the target.
  }, [id, open, off, listed, unsettled, retry]);

  const done = step === "done";
  const held = useRef(false);
  useLayoutEffect(() => {
    // The button just pressed is gone: the keyboard stays with its row.
    if (held.current && document.activeElement === document.body) row.current?.focus();
  }, [step, draft?.accepting, draft?.basis]);

  const view = detail?.view ?? null;
  return (
    <li ref={row} tabIndex={-1} className="ov-wait ov-decision" data-needs="owner" aria-label={`${target.question} in ${where}`}
      onFocus={() => { held.current = true; }} onBlur={(e) => { held.current = !e.target.isConnected; }}>
      <span className="ov-where ov-wide">{where}{wait?.action ? ` › ${wait.action}` : ""}</span>
      {wait && ask ? (
        <>
          <span className="ov-wide" dir="auto">{wait.text}</span>
          {!done && (
            <>
              <span className="ov-facts ov-wide">
                {wait.owner_only && <span className="ov-tag">Only you can decide</span>}
                {ask.close_as && <span className="ov-tag">Closes {wait.action} as {ask.close_as}</span>}
                <span className="ov-quiet"><Age times={times} time={wait.since!} before="asked " /></span>
              </span>
              {!open && <span className="ov-wide" dir="auto">Recommended: {ask.recommend || "nothing yet"}</span>}
              <span className="ov-quiet ov-wide">
                {ask.check ? `${ask.check.worker} (${ask.check.tool}) ${(ask.check.score ?? 0) > ask.needed ? "agreed" : "did not agree enough"}: ${ask.check.score ?? "no score"} of 100, over ${ask.needed} passes.` : "No expert has checked this recommendation yet."}
              </span>
              <span className="ov-quiet ov-wide"><Without rule={ask.rule} at={ask.at} times={times} /></span>
            </>
          )}
        </>
      ) : (
        <span className="ov-wide">{target.question}{draft && `: ${draft.basis.question.slice(0, 400)}`}</span>
      )}
      {done ? <Result id={id} draft={draft!} at={at} /> : ask ? (
        <>
          <button type="button" className="ov-fold" aria-expanded={open} onClick={() => setExpanded(fold, !open)}>
            Decide {target.question}{draft && !open ? " (not sent yet)" : ""}
          </button>
          {open && (
            <div className="ov-wide ov-question">
              {!view && !detail?.error && <p className="ov-quiet">{off || "Loading…"}</p>}
              {detail?.error && step !== "unsure" && step !== "sending" && <p className="form-error" role="alert">Could not read {target.question}: {detail.error}{" "}
                <button type="button" className="ov-go" onClick={() => void look(id, target)}>Try again</button></p>}
              {view && (
                <>
                  <h5>Question</h5>
                  <Said>{view.question}</Said>
                  <h5>Recommended</h5>
                  <Said>{view.recommend}</Said>
                  {view.cut && <p className="ov-problem">Too long to show in full. Read it in Paxton's session.</p>}
                  <Context id={id} view={view} at={at} />
                  <Form id={id} target={target} view={view} draft={draft} off={off} />
                </>
              )}
            </div>
          )}
        </>
      ) : draft && (
        <div className="ov-decide">
          <p role="status">{off || !settled ? "Its service does not answer now. What you wrote is kept, and was " : "It is no longer listed. Asking what became of it… What you wrote is kept, and was "}
            {step === "edit" ? "not sent." : "sent; whether it was recorded is not known yet."}</p>
          {detail?.error && <p className="form-error">{detail.error}</p>}
          <Said>{draft.sent?.answer || draft.text || "The recommendation, accepted"}</Said>
          <button type="button" onClick={() => dismiss(id)}>Discard</button>
        </div>
      )}
    </li>
  );
}

type Row = Outcome & { id: string; action: string | null; question: string; owner_only: boolean };
type Listed = { rows: Row[]; more: number } | { error: string } | null;
const listShown = new Map<string, Listed>();

/** The questions answered or cancelled lately, asked for only once unfolded. */
export function SettledQuestions({ at, settled }: { at: Place; settled: { count: number; at: number } }) {
  const { service, project, off, times } = at;
  const key = rowKey("settled", service, project);
  const open = useOverview((s) => !!s.expanded[key]);
  const [found, setFound] = useState<Listed>(() => listShown.get(key) ?? null);
  const reachable = !off;
  useEffect(() => {
    const connection = useApp.getState().connections.find((c) => c.id === service);
    if (!open || !connection || !reachable) return;
    const controller = new AbortController();
    const show = (answer: Listed) => {
      if (controller.signal.aborted) return;
      listShown.set(key, answer);
      setFound(answer);
    };
    connectionClient(connection).plugin(PLUGIN_ID)
      .get<{ questions: Row[]; more: number }>(`/projects/${encodeURIComponent(project)}/questions/settled`, { signal: controller.signal })
      .then((answer) => show({ rows: answer.questions, more: answer.more }))
      .catch((error: unknown) => show({ error: error instanceof Error ? error.message : String(error) }));
    return () => controller.abort();
  }, [open, key, service, project, settled.count, settled.at, reachable]);
  return (
    <>
      <button type="button" className="ov-fold" aria-expanded={open} onClick={() => setExpanded(key, !open)}>
        {settled.count} settled {settled.count === 1 ? "question" : "questions"}
      </button>
      {open && (
        <div className="ov-wide">
          {!found && <p className="ov-quiet">{reachable ? "Loading…" : off}</p>}
          {found && "error" in found && <p className="form-error" role="alert">{found.error}</p>}
          {found && "rows" in found && (
            <ul className="ov-list" aria-label={`Settled questions of ${project}`}>
              {found.rows.map((q) => (
                <li key={q.id} className="ov-row ov-settled" data-state={q.state}>
                  <p dir="auto">{q.id}{q.action && ` (${q.action})`}: {q.question}</p>
                  <Ended outcome={q} times={times} />
                </li>
              ))}
              {found.more > 0 && <li className="ov-quiet">and {found.more} older ones: agentop relay status --history</li>}
            </ul>
          )}
        </div>
      )}
    </>
  );
}
