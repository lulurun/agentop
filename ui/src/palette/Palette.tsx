/** The command palette (docs/0_10_ui.md, Command palette): find a session, project, place or action, and go there or do it. */
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type SyntheticEvent } from "react";
import { PAST_QUERY_MAX, type HistoryItem } from "../api/client";
import type { FeatureId } from "../features";
import { keyHint } from "../hotkeys";
import { afterDraw } from "../layoutActions";
import { OLDER_PAST_KEPT } from "../pastSessions";
import { moveIndex } from "../popup";
import { serviceNames } from "../serviceNames";
import { currentFeature, projectOf, useApp } from "../store";
import { SearchIcon } from "../components/icons";
import { collect, remember, watchEntries, type Entry } from "./entries";
import { focusShownArea, go } from "./go";
import { closePalette, openPalette } from "./open";
import { keepRows, newRows, rank, type Row } from "./search";
import type { Destination } from "./types";

/** Rows drawn at most: a longer list is narrowed by typing, not read. */
export const ROWS = 100;
const PAGE = 10;
/** How long changes are gathered before the list takes them in. A choice always looks again at once. */
const REFRESH_MS = 100;

interface PastScope {
  connection: string;
  feature: FeatureId;
  project: string;
  /** What the person calls it. */
  name: string;
  query: string;
}

interface PastSearch extends PastScope {
  items: HistoryItem[];
  next: string | null;
  loading: boolean;
  error: string;
}

const MORE = "past-more";

/** The entries that start a search of past sessions, for the project shown and for Sessions. Only choosing one asks the service. */
function pastScopes(typed: string): Map<string, { entry: Entry; scope: PastScope }> {
  const state = useApp.getState();
  const query = typed.trim();
  const found = new Map<string, { entry: Entry; scope: PastScope }>();
  if (!query || query.length > PAST_QUERY_MAX || (state.link.state !== "connected" && state.link.state !== "reconnecting")) return found;
  const feature = currentFeature(state);
  const project = projectOf(state, feature);
  const scopes: [FeatureId, string][] = [["sessions", "default"]];
  if (project && project !== "default") scopes.unshift([feature, project]);
  for (const [feature, project] of scopes) {
    const id = `past-search/${state.activeId}/${project}`;
    const name = project === "default" ? "Sessions" : project;
    const off = state.history.projects[project]?.paged === false ? "This service is too old to search its past sessions." : undefined;
    const where = state.connections.length > 1 ? ` · on ${serviceNames(state)[state.activeId]}` : "";
    found.set(id, {
      entry: { id, connection: state.activeId, kind: "Look up", name: `Search past sessions in ${name} for “${query}”`, words: `Look up${where} · asks the service`, off },
      scope: { connection: state.activeId, feature, project, name, query },
    });
  }
  return found;
}

function pastEntries(search: PastSearch): Entry[] {
  const state = useApp.getState();
  if (!state.connections.some((c) => c.id === search.connection)) return [];
  const where = state.connections.length > 1 ? ` · on ${serviceNames(state)[search.connection]}` : "";
  const entries: Entry[] = search.items.map((item) => ({
    id: JSON.stringify([search.connection, "past", item.id]),
    connection: search.connection,
    kind: "Past session",
    name: item.name,
    words: `Past session · in ${search.name}${where} · ${item.tool} · last used ${new Date(item.last_active * 1000).toLocaleString()}${item.description || item.title ? ` · ${item.description || item.title}` : ""}`,
    to: { connection: search.connection, feature: search.feature, project: search.project, content: { kind: "past", historyId: item.id } },
  }));
  if (search.next && !search.loading) entries.push({ id: MORE, connection: search.connection, kind: "Look up", name: "More results", words: "Look up · asks the service" });
  return entries;
}

export function Palette() {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [collected, setCollected] = useState(collect);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [asking, setAsking] = useState<Row<Entry> | null>(null);
  const [past, setPast] = useState<PastSearch | null>(null);
  const [note, setNote] = useState("");
  const [finding, setFinding] = useState<string | null>(null);
  /** The one request the person asked for: it ends with the palette, or once they type on. */
  const request = useRef<AbortController | null>(null);

  useLayoutEffect(() => {
    const element = dialog.current!;
    if (!element.open) element.showModal();
    input.current?.focus();
    return () => request.current?.abort();
  }, []);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stop = watchEntries(() => {
      timer ??= setTimeout(() => {
        timer = undefined;
        setCollected(collect());
      }, REFRESH_MS);
    });
    return () => {
      stop();
      clearTimeout(timer);
    };
  }, []);

  const shown = useRef<{ key: string; rows: Row<Entry>[] }>({ key: "", rows: [] });
  const { rows, total, matched } = useMemo(() => {
    const extra = past ? new Map<string, never>() : pastScopes(query);
    const found = past ? pastEntries(past) : rank(collected.entries, query);
    const all = past ? new Map(found.map((entry) => [entry.id, entry])) : new Map([...collected.byId, ...[...extra].map(([id, { entry }]) => [id, entry] as const)]);
    const starts = [...extra.values()].map(({ entry }) => entry);
    const key = past ? `past\n${past.connection}\n${past.project}\n${past.query}` : `list\n${query}`;
    const limit = past ? OLDER_PAST_KEPT + 1 : ROWS;
    const before = shown.current;
    let next: Row<Entry>[];
    const none = !past && !activeId && before.rows.every((row) => extra.has(row.entry.id));
    if (before.key !== key || none) next = [...newRows(found, limit), ...newRows(starts, starts.length)];
    // “More results” makes room for them: it is no row to keep in place.
    else if (past) next = [...keepRows(before.rows.filter((row) => row.entry.id !== MORE), found, all, limit)];
    else next = keepRows(before.rows, [...found, ...starts], all, limit + starts.length);
    shown.current = { key, rows: next };
    return { rows: next, total: past ? past.items.length : found.length, matched: !past && next.some((row) => !extra.has(row.entry.id)) };
  }, [collected, query, past, activeId]);

  // Asking the service, and what a search of it found, are nobody's choice until picked: Enter pressed again as
  // results come in opens none, and Enter with no match asks nothing.
  const at = rows.findIndex((row) => row.entry.id === activeId);
  const active = at >= 0 ? at : matched ? 0 : -1;

  useLayoutEffect(() => {
    list.current?.querySelector("[aria-selected=true]")?.scrollIntoView?.({ block: "nearest" });
  }, [active, rows]);

  function cancel() {
    request.current?.abort();
    request.current = null;
    setFinding(null);
  }

  function type(text: string) {
    cancel();
    setPast(null);
    setNote("");
    setActiveId(null);
    setQuery(text);
  }

  function back() {
    if (!closePalette()) focusShownArea();
  }

  function leaveFor(entry: Entry, to: Destination) {
    remember(entry.id);
    closePalette({ leave: true });
    void go(to);
  }

  function perform(entry: Entry) {
    back();
    entry.act?.();
    // What had the keyboard may have gone with it, as a closed tab.
    afterDraw(() => (!document.activeElement || document.activeElement === document.body) && focusShownArea());
  }

  /** What the row stands for as things are at this moment, or null after saying what became of it. */
  function look(row: Row<Entry>): Entry | null {
    const fresh = collect();
    setCollected(fresh);
    const now = past ? (row.gone ? undefined : pastEntries(past).find((e) => e.id === row.entry.id)) : (fresh.byId.get(row.entry.id) ?? pastScopes(query).get(row.entry.id)?.entry);
    if (!now) {
      setNote(`${row.entry.name} is no longer there. Nothing was done.`);
      return null;
    }
    if ((now.stamp ?? "") !== row.stamp) {
      shown.current = { ...shown.current, rows: shown.current.rows.map((r) => (r.entry.id === row.entry.id ? { entry: now, stamp: now.stamp ?? "", gone: false } : r)) };
      setNote(`${row.entry.name} has changed since it was listed. Nothing was done: look at it again.`);
      return null;
    }
    if (now.off) {
      setNote(now.off);
      return null;
    }
    return now;
  }

  async function searchPast(scope: PastScope, more?: PastSearch) {
    cancel();
    const controller = (request.current = new AbortController());
    const base: PastSearch = more ?? { ...scope, items: [], next: null, loading: true, error: "" };
    setActiveId(more ? (more.items[more.items.length - 1] ? JSON.stringify([scope.connection, "past", more.items[more.items.length - 1].id]) : null) : null);
    setPast({ ...base, loading: true, error: "" });
    try {
      const page = await useApp.getState().findPast(scope.connection, scope.project, scope.query, base.next, controller.signal);
      if (controller.signal.aborted) return;
      const have = new Set(base.items.map((item) => item.id));
      const items = [...base.items, ...page.items.filter((item) => !have.has(item.id))].slice(0, OLDER_PAST_KEPT);
      setPast({ ...base, items, next: items.length < OLDER_PAST_KEPT ? page.next : null, loading: false, error: "" });
    } catch (error) {
      if (!controller.signal.aborted) setPast({ ...base, loading: false, error: error instanceof Error ? error.message : String(error) });
    }
  }

  async function find(entry: Entry) {
    cancel();
    const controller = (request.current = new AbortController());
    setFinding(entry.id);
    let found: Destination | string | void;
    try {
      found = await entry.find!(controller.signal);
    } catch (error) {
      found = error instanceof Error ? error.message : String(error);
    }
    if (controller.signal.aborted) return;
    setFinding(null);
    if (typeof found === "string") setNote(found);
    else if (found) leaveFor(entry, found);
    else setCollected(collect());
  }

  function choose(row: Row<Entry> | undefined) {
    setNote("");
    if (!row || finding === row.entry.id) return;
    setActiveId(row.entry.id);
    const entry = look(row);
    if (!entry) return;
    const scope = past ? undefined : pastScopes(query).get(entry.id)?.scope;
    if (scope) void searchPast(scope);
    else if (entry.id === MORE && past) void searchPast(past, past);
    else if (entry.ask) setAsking(row);
    else if (entry.to) leaveFor(entry, entry.to);
    else if (entry.find) void find(entry);
    else perform(entry);
  }

  function confirm(row: Row<Entry>) {
    setAsking(null);
    const entry = look(row);
    if (entry) perform(entry);
  }

  function escape() {
    if (asking) setAsking(null);
    else if (past) type(query);
    else back();
  }

  function onKeyDown(event: KeyboardEvent) {
    event.stopPropagation();
    // The Enter or Esc that ends a composition is the input method's. Safari reports it after the end, as key 229.
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      event.preventDefault();
      if (!event.repeat) escape();
      return;
    }
    if (asking) {
      // Held down, the Enter that asked must not answer.
      if (event.repeat && event.key === "Enter") event.preventDefault();
      return;
    }
    if (event.target !== input.current) return;
    if (event.key === "Enter") {
      event.preventDefault();
      if (!event.repeat) choose(rows[active]);
      return;
    }
    if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
    const next = moveIndex(event.key, active, rows.length, { wrap: true, page: PAGE });
    if (next === null) return;
    event.preventDefault();
    setNote("");
    setActiveId(rows[next].entry.id);
  }

  function onCancel(event: SyntheticEvent) {
    // A phone's back gesture, or an Esc the page never saw as a key.
    event.preventDefault();
    escape();
  }

  const counted = past
    ? past.loading ? "Searching past sessions…" : past.error ? `Couldn't search: ${past.error}` : `${total}${past.next ? " or more" : ""} past ${total === 1 ? "session" : "sessions"} in ${past.name} for “${past.query}”`
    : `${total} ${total === 1 ? "result" : "results"}${total > ROWS ? `, the first ${ROWS} listed: type more to narrow them` : ""}`;

  return (
    <dialog
      ref={dialog}
      className="dialog palette"
      aria-label="Command palette"
      onKeyDown={onKeyDown}
      onCancel={onCancel}
      onClick={(event) => event.target === event.currentTarget && back()}
    >
      {asking?.entry.ask ? (
        <Question ask={asking.entry.ask} onNo={() => setAsking(null)} onYes={() => confirm(asking)} />
      ) : (
        <div className="palette-body">
          <div className="palette-field">
            <SearchIcon />
            <input
              ref={input}
              role="combobox"
              aria-label="Find a session, project, place or action"
              aria-expanded="true"
              aria-controls="palette-list"
              aria-autocomplete="list"
              aria-activedescendant={active >= 0 ? `palette-row-${active}` : undefined}
              placeholder="Find a session, project, place or action"
              autoFocus
              autoComplete="off"
              autoCapitalize="off"
              spellCheck={false}
              value={query}
              onChange={(event) => type(event.target.value)}
            />
            <button type="button" className="icon" aria-label="Close" title="Close (Esc)" onClick={back}>×</button>
          </div>
          <div ref={list} id="palette-list" className="palette-list" role="listbox" aria-label="Results" aria-busy={past?.loading || !!finding || undefined}>
            {rows.map((row, index) => (
              <Option key={row.entry.id} index={index} count={rows.length} row={row} active={index === active} finding={finding === row.entry.id} onChoose={() => choose(row)} />
            ))}
          </div>
          <p className="palette-status" role="status">
            {note && <strong>{note} </strong>}
            {counted}
          </p>
        </div>
      )}
    </dialog>
  );
}

function Option({ row: { entry, gone }, index, count, active, finding, onChoose }: { row: Row<Entry>; index: number; count: number; active: boolean; finding: boolean; onChoose(): void }) {
  return (
    <div
      id={`palette-row-${index}`}
      className="palette-row"
      role="option"
      aria-selected={active}
      aria-disabled={gone || !!entry.off || undefined}
      aria-setsize={count}
      aria-posinset={index + 1}
      // The keyboard stays in the search field.
      onMouseDown={(event) => event.preventDefault()}
      onClick={onChoose}
    >
      <span className="palette-name">{entry.name}</span>{" "}
      <span className="palette-words">{gone ? "No longer there · " : ""}{finding ? "Asking the service… · " : ""}{entry.words}</span>
    </div>
  );
}

/** The question an action's own button asks. It starts on the answer that does nothing, so Enter twice does nothing. */
function Question({ ask, onNo, onYes }: { ask: NonNullable<Entry["ask"]>; onNo(): void; onYes(): void }) {
  const no = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => no.current?.focus(), []);
  return (
    <div className="palette-ask" role="group" aria-label={ask.yes} aria-describedby="palette-question">
      <p id="palette-question">{ask.text}</p>
      <div className="dialog-actions">
        <button ref={no} type="button" onClick={onNo}>{ask.no}</button>
        <button type="button" className="primary" onClick={onYes}>{ask.yes}</button>
      </div>
    </div>
  );
}

/** Its button in the header. Pressed with a pointer it takes no focus, so that goes back where it was. */
export function PaletteButton() {
  const key = useApp((s) => s.settings.paletteKey);
  return (
    <button
      type="button"
      className="icon header-palette"
      aria-label="Command palette"
      aria-haspopup="dialog"
      title={`Command palette${key === "none" ? "" : ` (${keyHint(key.slice(3))})`}`}
      onMouseDown={(event) => event.preventDefault()}
      onClick={() => openPalette()}
    >
      <SearchIcon />
    </button>
  );
}
