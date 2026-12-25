/** Saved layouts (docs/0_10_ui.md, Saved layouts): save, look at what restoring would do, restore, undo, rename and delete. */
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Dialog } from "../components/Dialog";
import { guardKeys } from "../palette/open";
import { landHere } from "../palette/go";
import { serviceNames } from "../serviceNames";
import { useApp } from "../store";
import { capture, covered } from "./capture";
import { cleanName, MAX_NAME, REFUSALS, tabCount, type Snapshot } from "./format";
import { look } from "./look";
import { changesSince, closing, plan, type Plan, type PlanTab } from "./plan";
import { restore, useUndo } from "./restore";
import { openLayouts, runUndo, useLayouts } from "./state";
import { overwrite, refreshSaved, remove, rename, SAVE_FAILURES, saveNew, useSaved, type Listed, type SaveResult } from "./storage";

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const when = (at: number) => new Date(at).toLocaleString();

export function LayoutsDialog() {
  const page = useLayouts((s) => s.page);
  const saved = useSaved((s) => s.list);
  // A key held as this closes over a terminal must not be typed there.
  useLayoutEffect(guardKeys, []);
  useEffect(refreshSaved, []);
  const found = page.show === "preview" ? saved.find((item) => item.id === page.id) : undefined;
  const snapshot = found && "snapshot" in found ? found.snapshot : undefined;
  const title = page.show === "save" ? "Save this layout"
    : page.show === "undo" ? "Undo the restore?"
    : page.show === "preview" && snapshot ? `Restore “${snapshot.name}”?`
    : "Saved layouts";
  return (
    <Dialog title={title}>
      <div className="layouts" data-page={page.show}>
        {page.show === "save" ? <SavePage />
          : page.show === "undo" ? <UndoPage since={page.since} />
          : page.show === "preview" ? (snapshot ? <PreviewPage key={snapshot.rev} snapshot={snapshot} /> : <GonePage />)
          : <ListPage />}
      </div>
    </Dialog>
  );
}

const close = () => useApp.getState().setDialog(null);
const toList = () => useLayouts.setState({ page: { show: "list" } });

function GonePage() {
  return (
    <>
      <p role="alert">That saved layout was deleted meanwhile.</p>
      <div className="dialog-actions"><button type="button" autoFocus onClick={toList}>Saved layouts</button></div>
    </>
  );
}

/** A question that starts on the answer which does nothing. */
function Ask({ children, yes, onYes, onNo, busy }: { children: ReactNode; yes: string; onYes(): void; onNo(): void; busy?: boolean }) {
  const no = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => no.current?.focus(), []);
  return (
    <div className="layouts-ask" role="group" aria-label={yes}>
      <p>{children}</p>
      <div className="dialog-actions">
        <button ref={no} type="button" onClick={onNo}>Cancel</button>
        <button type="button" className="primary" disabled={busy} onClick={onYes}>{yes}</button>
      </div>
    </div>
  );
}

function Left({ items }: { items: string[] }) {
  if (!items.length) return null;
  return (
    <>
      <p>Not in it:</p>
      <ul className="layouts-left">{items.map((item, i) => <li key={i}>{item}</li>)}</ul>
    </>
  );
}

function ListPage() {
  const { list, blocked } = useSaved();
  const { record } = useUndo();
  const undoing = useLayouts((s) => s.undoing);
  const [open, setOpen] = useState<{ id: string; what: "rename" | "overwrite" | "delete" } | null>(null);
  const [message, setMessage] = useState<{ text: string; bad: boolean; left: string[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const rows = useRef<HTMLUListElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);

  /** The keyboard goes back to the row it was on, or, when that has gone, to Save. */
  function leave(id: string) {
    setOpen(null);
    requestAnimationFrame(() => (rows.current?.querySelector<HTMLElement>(`[data-id="${id}"] button`) ?? saveButton.current)?.focus());
  }
  async function run(id: string, what: () => Promise<SaveResult & { left?: string[] }>, done: string) {
    setBusy(true);
    const result = await what();
    setBusy(false);
    setMessage(result.ok ? { text: done, bad: false, left: result.left ?? [] } : { text: SAVE_FAILURES[result.reason], bad: true, left: [] });
    if (result.ok || result.reason !== "name-taken") leave(id);
  }
  const saveOver = (old: Snapshot) => run(old.id, async () => {
    const { fresh, left } = await capture(serviceNames(useApp.getState()), new AbortController().signal);
    if (!fresh.services.length) return { ok: false, reason: "nothing" };
    return { ...(await overwrite(old, { ...fresh, name: old.name })), left };
  }, `Saved over “${old.name}”.`);

  return (
    <>
      <p className="field-hint">Which services, projects, tabs and panels show, kept in this browser. No sign-in, terminal text, conversation or draft is kept in one.</p>
      {blocked && <p className="form-error" role="alert">This browser's storage is blocked, so no layout can be saved.</p>}
      {record && (
        <div className="layouts-undo">
          <span>“{record.name}” was restored {when(record.at)}.</span>
          <button type="button" disabled={undoing} onClick={() => void runUndo()}>{undoing ? "Undoing…" : "Undo it"}</button>
        </div>
      )}
      {list.length === 0 && !blocked && <p className="view-empty">None saved yet.</p>}
      <ul ref={rows} className="layouts-list" aria-label="Saved layouts">
        {list.map((item) => (
          <li key={item.id} data-id={item.id}>
            <Row item={item} busy={busy} onOpen={(what) => { setMessage(null); setOpen({ id: item.id, what }); }} />
            {open?.id === item.id && open.what === "delete" && (
              <Ask yes="Delete" busy={busy} onNo={() => leave(item.id)} onYes={() => void run(item.id, () => remove(item.id, "snapshot" in item ? item.snapshot.rev : null), "Deleted.")}>
                Delete {nameOf(item)}? Sessions and the tabs shown now stay as they are.
              </Ask>
            )}
            {"snapshot" in item && open?.id === item.id && open.what === "overwrite" && (
              <Ask yes="Overwrite" busy={busy} onNo={() => leave(item.id)} onYes={() => void saveOver(item.snapshot)}>
                Save the layout shown now over “{item.snapshot.name}”? What it holds is replaced.
              </Ask>
            )}
            {"snapshot" in item && open?.id === item.id && open.what === "rename" && (
              <RenameForm old={item.snapshot} busy={busy} onNo={() => leave(item.id)} onName={(name) => void run(item.id, () => rename(item.snapshot, name), `Renamed to “${name}”.`)} />
            )}
          </li>
        ))}
      </ul>
      <div role="status" className={message?.bad ? "form-error" : undefined}>
        {message && <p>{message.text}</p>}
        {message && <Left items={message.left} />}
      </div>
      <div className="dialog-actions">
        <button type="button" onClick={close}>Close</button>
        <button ref={saveButton} type="button" className="primary" data-autofocus disabled={blocked} onClick={() => openLayouts({ show: "save" })}>Save this layout…</button>
      </div>
    </>
  );
}

const nameOf = (item: Listed) => {
  const name = "snapshot" in item ? item.snapshot.name : item.name;
  return name ? `“${name}”` : "this unreadable layout";
};

function Row({ item, busy, onOpen }: { item: Listed; busy: boolean; onOpen(what: "rename" | "overwrite" | "delete"): void }) {
  const label = nameOf(item);
  if (!("snapshot" in item)) {
    return (
      <div className="layouts-row">
        <span className="layouts-name">{item.name ?? "Unreadable layout"}<small>{REFUSALS[item.refused]}</small></span>
        <button type="button" disabled={busy} aria-label={`Delete ${label}`} onClick={() => onOpen("delete")}>Delete</button>
      </div>
    );
  }
  const { snapshot } = item;
  return (
    <div className="layouts-row">
      <span className="layouts-name">
        {snapshot.name}
        <small>{when(snapshot.savedAt)} · {plural(tabCount(snapshot), "tab")} on {snapshot.services.length === 1 ? snapshot.services[0].name : plural(snapshot.services.length, "service")}</small>
      </span>
      <button type="button" disabled={busy} aria-label={`Restore ${label}…`} onClick={() => openLayouts({ show: "preview", id: item.id })}>Restore…</button>
      <button type="button" disabled={busy} aria-label={`Rename ${label}`} onClick={() => onOpen("rename")}>Rename</button>
      <button type="button" disabled={busy} aria-label={`Overwrite ${label}`} onClick={() => onOpen("overwrite")}>Overwrite</button>
      <button type="button" disabled={busy} aria-label={`Delete ${label}`} onClick={() => onOpen("delete")}>Delete</button>
    </div>
  );
}

function RenameForm({ old, busy, onNo, onName }: { old: Snapshot; busy: boolean; onNo(): void; onName(name: string): void }) {
  const [name, setName] = useState(old.name);
  const clean = cleanName(name);
  return (
    <form className="layouts-ask" onSubmit={(event) => { event.preventDefault(); if (clean) onName(clean); }}>
      <label className="field">New name<input autoFocus value={name} maxLength={MAX_NAME} autoComplete="off" onChange={(event) => setName(event.target.value)} /></label>
      <div className="dialog-actions">
        <button type="button" onClick={onNo}>Cancel</button>
        <button type="submit" className="primary" disabled={!clean || busy}>Rename</button>
      </div>
    </form>
  );
}

function SavePage() {
  const state = useApp();
  const names = serviceNames(state);
  const cover = covered(state);
  const saved = useSaved((s) => s.list);
  const [name, setName] = useState("");
  const [asking, setAsking] = useState<Snapshot | null>(null);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState("");
  const [done, setDone] = useState<{ name: string; left: string[] } | null>(null);
  const abort = useRef(new AbortController());
  useEffect(() => {
    abort.current = new AbortController();
    return () => abort.current.abort();
  }, []);
  const clean = cleanName(name);

  async function save(over?: Snapshot) {
    setSaving(true);
    setFailed("");
    const { signal } = abort.current;
    try {
      const { fresh, left } = await capture(names, signal);
      if (signal.aborted) return;
      if (!fresh.services.length) {
        setFailed(SAVE_FAILURES.nothing);
        return;
      }
      const result = over ? await overwrite(over, { ...fresh, name: over.name }) : await saveNew({ ...fresh, name: clean });
      if (result.ok) setDone({ name: over?.name ?? clean, left });
      else setFailed(SAVE_FAILURES[result.reason]);
    } catch (error) {
      setFailed(`Nothing was saved: ${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setSaving(false);
      setAsking(null);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!clean || saving) return;
    const same = saved.find((item) => "snapshot" in item && item.snapshot.name.toLowerCase() === clean.toLowerCase());
    if (same && "snapshot" in same) setAsking(same.snapshot);
    else void save();
  }

  if (done) {
    return (
      <>
        <p role="status" className="form-success">Saved “{done.name}”.</p>
        <Left items={done.left} />
        <div className="dialog-actions">
          <button type="button" onClick={toList}>Saved layouts</button>
          <button type="button" className="primary" autoFocus onClick={close}>Done</button>
        </div>
      </>
    );
  }
  if (asking) {
    return <Ask yes="Overwrite" busy={saving} onNo={() => setAsking(null)} onYes={() => void save(asking)}>“{asking.name}” is saved already. Save the layout shown now over it? What it holds is replaced.</Ask>;
  }
  return (
    <form onSubmit={submit}>
      <label className="field">
        Name
        <input autoFocus value={name} maxLength={MAX_NAME} autoComplete="off" placeholder="Such as Morning review" onChange={(event) => { setName(event.target.value); setFailed(""); }} />
      </label>
      <p className="field-hint">
        {cover.in.length ? `Covers ${cover.in.map((id) => names[id]).join(", ")}: the feature shown, and each feature's project, tabs, areas and panels.` : "No service is connected, so there is nothing to save."}
      </p>
      {cover.out.length > 0 && <Left items={cover.out.map(({ id, why }) => `${names[id]}, which ${why}`)} />}
      {failed && <p className="form-error" role="alert">{failed}</p>}
      <div className="dialog-actions">
        <button type="button" onClick={toList}>Back</button>
        <button type="submit" className="primary" disabled={!clean || saving || !cover.in.length}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </form>
  );
}

const VERDICTS: Record<PlanTab["verdict"], string> = { opens: "Opens", past: "Opens as past session", unsure: "Not checked", out: "Left out" };

function PreviewPage({ snapshot }: { snapshot: Snapshot }) {
  const [made, setMade] = useState<Plan | null>(null);
  const [changed, setChanged] = useState<string[] | null>(null);
  const [failed, setFailed] = useState("");
  const [restoring, setRestoring] = useState(false);
  const [round, setRound] = useState(0);
  const abort = useRef(new AbortController());
  const top = useRef<HTMLDivElement>(null);
  const closes = useApp((s) => (made ? closing(made, s) : 0));

  useEffect(() => {
    const controller = (abort.current = new AbortController());
    top.current?.focus();
    look(snapshot, controller.signal).then(
      (facts) => !controller.signal.aborted && setMade(plan(snapshot, facts)),
      (error) => !controller.signal.aborted && setFailed(error instanceof Error ? error.message : String(error)),
    );
    return () => controller.abort();
  }, [snapshot, round]);

  function again() {
    abort.current.abort();
    setMade(null);
    setChanged(null);
    setFailed("");
    setRound((n) => n + 1);
  }

  async function go() {
    if (!made || restoring) return;
    setRestoring(true);
    try {
      const result = await restore(snapshot, made, abort.current.signal);
      if (result.done) {
        const left = made.counts.out + made.untouched;
        useLayouts.setState({ notice: {
          text: `Restored “${snapshot.name}”${left ? `, without ${plural(left, "tab")} the preview named` : ""}.`,
          notes: useUndo.getState().fragile ? ["This browser's storage is full or blocked, so Undo lasts only until this page is reloaded."] : [],
        } });
        close();
        landHere();
        return;
      }
      if ("cancelled" in result) return;
      setChanged(changesSince(made, result.plan));
      setMade(result.plan);
      top.current?.focus();
    } catch (error) {
      setFailed(error instanceof Error ? error.message : String(error));
    } finally {
      setRestoring(false);
    }
  }

  const usable = !!made?.services.some((s) => !s.out && s.views.some((v) => !v.out));
  return (
    <>
      <div ref={top} tabIndex={-1} className="layouts-preview" role="group" aria-label="What restoring would do" aria-busy={(!made && !failed) || restoring || undefined}>
        <div role="status">
          {failed ? null : !made ? <p>Looking at what can be restored…</p> : (
            <p>{summary(made)}{closes > 0 && ` ${plural(closes, "tab")} now open there ${closes === 1 ? "closes" : "close"}; Undo brings ${closes === 1 ? "it" : "them"} back.`} No session is started or stopped.</p>
          )}
          {changed && (
            <div className="form-warning">
              <p>Things changed since you looked. Nothing was restored yet: look again.</p>
              <ul className="layouts-left">{changed.map((line, i) => <li key={i}>{line}</li>)}</ul>
            </div>
          )}
        </div>
        {failed && <p className="form-error" role="alert">Couldn't look: {failed}</p>}
        {made?.services.map((service) => (
          <section key={service.connection} aria-label={service.name}>
            <h3>{service.name}{made.active === service.connection && <small> shown first</small>}</h3>
            {service.out ? <p className="layouts-out">It {service.out}. Everything there stays as it is: {plural(service.views.reduce((n, v) => n + v.tabs.length, 0), "tab")} not opened.</p> : null}
            {service.views.map((view) => (view.tabs.length === 0 && !view.out && !service.out ? (
              <p key={view.feature} className="layouts-view">{heading(view)}: no tabs</p>
            ) : view.tabs.length === 0 ? null : (
              <div key={view.feature}>
                <h4>{heading(view)}{view.hidden.length > 0 && !service.out && !view.out && <small> {view.hidden.join(" and ")} area hidden</small>}</h4>
                {view.out && !service.out && <p className="layouts-out">{view.out} This part stays as it is now.</p>}
                <ul>
                  {view.tabs.map((tab, i) => {
                    const verdict = service.out || view.out ? "out" : tab.verdict;
                    return (
                      <li key={i} data-verdict={verdict}>
                        <span className="layouts-tab"><small>{tab.kind}</small> {tab.name}</span>{" "}
                        <span className="layouts-verdict">{VERDICTS[verdict]}</span>
                        {tab.why && !service.out && <small className="layouts-why">{tab.why}</small>}
                      </li>
                    );
                  })}
                </ul>
              </div>
            )))}
          </section>
        ))}
      </div>
      <div className="dialog-actions">
        <button type="button" onClick={toList}>Back</button>
        <button type="button" disabled={(!made && !failed) || restoring} onClick={again}>Look again</button>
        <button type="button" className="primary" disabled={!usable || restoring} onClick={() => void go()}>{restoring ? "Restoring…" : "Restore"}</button>
      </div>
    </>
  );
}

const heading = (view: Plan["services"][number]["views"][number]) =>
  `${view.label}${view.project && view.project !== "default" ? ` · ${view.project}` : ""}`;

function summary({ counts, untouched }: Plan): string {
  const parts = [
    `${plural(counts.opens + counts.past + counts.unsure, "tab")} will open`,
    counts.past && `${counts.past} of them as ${counts.past === 1 ? "a past session" : "past sessions"}`,
    counts.unsure && `${counts.unsure} not checked`,
    counts.out + untouched && `${counts.out + untouched} left out`,
  ].filter(Boolean);
  return `${parts.join(", ")}.`;
}

function UndoPage({ since }: { since: string[] }) {
  const undoing = useLayouts((s) => s.undoing);
  return (
    <Ask yes="Undo and close them" busy={undoing} onNo={close} onYes={() => void runUndo(true)}>
      Undo puts back what stood before the restore, and closes {since.length === 1 ? "a tab" : `${since.length} tabs`} opened since: {since.slice(0, 8).join(", ")}{since.length > 8 ? " and more" : ""}. Sessions keep running.
    </Ask>
  );
}

/** After a restore or an undo, until dismissed: what was done, and Undo. */
export function RestoredNotice() {
  const { notice, undoing } = useLayouts();
  const { record } = useUndo();
  if (!notice) return null;
  return (
    <div className="toast restored" role="status">
      <div>
        {notice.text}
        {notice.notes.map((note, i) => <p key={i}>{note}</p>)}
      </div>
      {record && <button type="button" disabled={undoing} onClick={() => void runUndo()}>{undoing ? "Undoing…" : "Undo"}</button>}
      <button type="button" aria-label="Dismiss the notice of the restored layout" onClick={() => useLayouts.setState({ notice: null })}>Dismiss</button>
    </div>
  );
}
