import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { HistoryConversation, HistoryItem } from "../api/client";
import { activeCount, currentFeature, layoutReady, maxActive, useApp } from "../store";
import { PAST_QUERY_MAX } from "../api/client";
import { newestFirst, projectRows, RECENT_PAST, type PastLookup, type ProjectHistory } from "../pastSessions";
import { ChatView } from "./Conversation";
import { TokenRows } from "./DetailsPanel";
import { KeyValueList, KeyValueRow } from "./KeyValue";
import { PluginSlot } from "../plugins/Slot";
import { FilesSection } from "./FilesSection";
import { formatBytes, formatTitle } from "./format";
import { Section } from "./Section";
import { ToolBadge } from "./Sidebar";
import { Select } from "./Select";

function when(seconds: number | null | undefined): string {
  return seconds != null ? new Date(seconds * 1000).toLocaleString() : "Unknown";
}

/** Short, for a row: the month, day and time. */
function short(seconds: number): string {
  return new Date(seconds * 1000).toLocaleString(undefined, { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function onVisibility(notify: () => void) {
  document.addEventListener("visibilitychange", notify);
  return () => document.removeEventListener("visibilitychange", notify);
}

/** The past session a tab shows, if a list of it is loaded. */
export function listedPast(projects: Record<string, ProjectHistory>, id: string): HistoryItem | undefined {
  for (const entry of Object.values(projects)) {
    const found = projectRows(entry).find((item) => item.id === id);
    if (found) return found;
  }
  return undefined;
}

/** Whether a history request may be made now: after the layout and the sessions are there to use. */
function useUsable(onScreen = true): boolean {
  // A blocked socket never brings the sessions.
  const usable = useApp((s) =>
    layoutReady(s, currentFeature(s)) && (s.sessionsLoaded || (s.link.state === "reconnecting" && !!s.link.socketBlocked)));
  const pageShown = useSyncExternalStore(onVisibility, () => document.visibilityState !== "hidden");
  return onScreen && pageShown && usable;
}

/** What a past session's tab is called. Nothing is read from its transcript for this. */
export function usePastName(historyId: string | undefined, onScreen: boolean): { name: string; cwd: string } | undefined {
  const known = useApp((s) =>
    historyId ? (listedPast(s.history.projects, historyId) ?? s.history.lookups[historyId]?.item ?? s.history.names[historyId]) : undefined);
  const connection = useApp((s) => s.activeId);
  const pastName = useApp((s) => s.pastName);
  const usable = useUsable(onScreen);
  const wanted = !!historyId && usable && !known;
  useEffect(() => (wanted ? pastName(historyId) : undefined), [wanted, historyId, connection, pastName]);
  return known;
}

/**
 * A past session shown on screen, which needn't be among the recent ones. The service is asked about
 * it each time this appears, so one resumed or deleted elsewhere is noticed.
 */
function usePast(historyId: string, onScreen = true): { item?: HistoryItem; lookup?: PastLookup } {
  const listed = useApp((s) => listedPast(s.history.projects, historyId));
  const lookup = useApp((s) => s.history.lookups[historyId]);
  const connection = useApp((s) => s.activeId);
  const showPast = useApp((s) => s.showPast);
  const lookPast = useApp((s) => s.lookPast);
  const usable = useUsable(onScreen);
  useEffect(() => (usable ? showPast(historyId) : undefined), [usable, historyId, connection, showPast]);
  // Used since it was last listed: its transcript is read again.
  const stamp = useRef({ historyId, at: listed?.last_active });
  useEffect(() => {
    const before = stamp.current;
    const at = listed?.last_active ?? (before.historyId === historyId ? before.at : undefined);
    stamp.current = { historyId, at };
    if (usable && before.historyId === historyId && before.at !== undefined && at !== before.at) lookPast(historyId);
  }, [usable, historyId, listed?.last_active, lookPast]);
  // Gone from its list: resumed or deleted elsewhere, or only older than the recent ones now.
  const wasListed = useRef("");
  useEffect(() => {
    if (listed) wasListed.current = historyId;
    else if (wasListed.current === historyId) {
      wasListed.current = "";
      if (usable && lookup?.state !== "gone") lookPast(historyId);
    }
  }, [usable, historyId, listed, lookup?.state, lookPast]);
  // Kept while asking again, so the view doesn't empty itself as a session drops out of the recent ones.
  const last = useRef<HistoryItem | undefined>(undefined);
  const item = lookup?.state === "gone" ? undefined : (listed ?? lookup?.item ?? (last.current?.id === historyId ? last.current : undefined));
  last.current = item;
  return { item, lookup };
}

/** Whether another session may be resumed now, and the limit. */
function useLimit(): { atLimit: boolean; max: number } {
  const max = useApp(maxActive);
  const active = useApp((s) => activeCount(s.sessions));
  return { atLimit: active >= max, max };
}

export const LIMIT_MESSAGE = "Active sessions are at the limit. Close a session to resume this one.";

/**
 * History, under the active sessions in Sessions' left panel: the project's most recently used
 * past sessions, loaded only while this list is on screen. Older ones and a search of everything
 * retained are the user's to ask for.
 */
export function HistorySection({ selected, project = "default" }: { selected?: string; project?: string }) {
  const entry = useApp((s) => s.history.projects[project]);
  const watchHistory = useApp((s) => s.watchHistory);
  const reloadHistory = useApp((s) => s.reloadHistory);
  const olderHistory = useApp((s) => s.olderHistory);
  const searchHistory = useApp((s) => s.searchHistory);
  const clearHistorySearch = useApp((s) => s.clearHistorySearch);
  const openTab = useApp((s) => s.openTab);
  const connection = useApp((s) => s.activeId);
  const folded = useApp((s) => s.folded.includes("history"));
  const usable = useUsable();
  const sessionIds = useApp((s) =>
    Object.values(s.sessions).filter((x) => (x.project ?? "default") === project).map((x) => x.id).sort().join("\n"));
  const [search, setSearch] = useState("");
  const [tool, setTool] = useState("");
  const [asked, setAsked] = useState("");
  const shown = !folded && usable;

  useEffect(() => (shown ? watchHistory(project) : undefined), [shown, connection, project, watchHistory]);
  // Another project or service, or leaving: the box starts empty, as the results did.
  useEffect(() => setAsked(""), [shown, connection, project]);

  // A closed session joins History, and a resumed one leaves it.
  const seen = useRef({ view: "", sessionIds });
  useEffect(() => {
    const view = `${connection}\n${project}`;
    if (shown && seen.current.view === view && seen.current.sessionIds !== sessionIds) reloadHistory(project);
    seen.current = { view: shown ? view : "", sessionIds };
  }, [shown, connection, project, sessionIds, reloadHistory]);

  const items = entry?.items ?? null;
  const paged = entry?.paged === true;
  const older = entry?.older ?? null;
  const found = entry?.search ?? null;
  const loaded = useMemo(() => {
    const latest = new Set((items ?? []).map((i) => i.id));
    return [...(items ?? []), ...(older?.items ?? []).filter((i) => !latest.has(i.id)).sort(newestFirst)];
  }, [items, older?.items]);
  const tools = useMemo(() => [...new Set(loaded.map((i) => i.tool))].sort(), [loaded]);
  const needle = search.trim().toLowerCase();
  const rows = useMemo(
    () =>
      loaded.filter(
        (i) =>
          (!tool || i.tool === tool) &&
          (!needle || `${i.name} ${i.title ?? ""} ${i.description} ${i.cwd}`.toLowerCase().includes(needle)),
      ),
    [loaded, tool, needle],
  );
  const full = (items?.length ?? 0) >= RECENT_PAST;
  const more = older ? older.cursor : (entry?.next ?? null);
  const filtering = !!(needle || tool);

  function open(item: HistoryItem, mode: "replace" | "tab") {
    openTab({ kind: "past", historyId: item.id }, "left", mode);
  }

  const row = (item: HistoryItem) => (
    <button
      key={item.id}
      type="button"
      className="session-row history-row"
      title={item.cwd}
      aria-current={item.id === selected ? "true" : undefined}
      onClick={(event) => open(item, event.ctrlKey || event.metaKey ? "tab" : "replace")}
      onAuxClick={(event) => {
        if (event.button === 1) open(item, "tab");
      }}
    >
      <span className="session-name">{item.name}</span>
      <span className="session-meta">
        <ToolBadge tool={item.tool} />
        <span title={when(item.last_active)}>{short(item.last_active)}</span>
        <span className="session-summary">{item.description || item.title || item.cwd}</span>
      </span>
    </button>
  );

  function startSearch(event: React.FormEvent) {
    event.preventDefault();
    const text = asked.trim();
    if (text) searchHistory(project, text);
    else clearHistorySearch(project);
  }

  const count = loaded.length;
  return (
    <Section
      id="history"
      title="Past sessions"
      hint={paged ? `This project's ${RECENT_PAST} most recently used past sessions; older ones and a search of all of them are on request` : `This project's ${RECENT_PAST} most recently used past sessions`}
      extra={items && <span className="session-count">{full && (more || !paged) ? `latest ${count}` : count}</span>}
    >
      {!found && (
        <div className="sidebar-actions history-tools">
          <input type="search" aria-label="Filter history" placeholder={paged && more ? "Filter the loaded ones" : full ? "Filter these recent ones" : "Filter history"} value={search} onChange={(event) => setSearch(event.target.value)} />
          <Select aria-label="CLI" compact value={tool} onChange={setTool} options={[{ value: "", label: "All CLIs" }, ...tools.map((t) => ({ value: t, label: t }))]} />
        </div>
      )}
      {paged && (
        <form className="sidebar-actions history-tools history-search" role="search" onSubmit={startSearch}>
          <input
            type="search"
            aria-label="Search all past sessions"
            placeholder="Search all past sessions"
            maxLength={PAST_QUERY_MAX}
            value={asked}
            onChange={(event) => setAsked(event.target.value)}
          />
          <button type="submit" disabled={!asked.trim() && !found}>{found && !asked.trim() ? "Clear" : "Search"}</button>
        </form>
      )}
      {entry?.error && (
        <div className="history-error" role="alert">
          <p className="form-error">
            {items ? "Couldn't refresh, so this may be out of date" : "Couldn't load past sessions"}: {entry.error}
          </p>
          <button type="button" disabled={entry.loading} onClick={() => reloadHistory(project, true)}>Retry</button>
        </div>
      )}
      {found ? (
        <SearchResults found={found} row={row} onMore={() => searchHistory(project, found.query, true)} onRetry={() => searchHistory(project, found.query, found.items.length > 0)} onClear={() => { setAsked(""); clearHistorySearch(project); }} />
      ) : (
        <>
          <nav className="session-list" aria-label="Past sessions" aria-busy={entry?.loading || undefined}>
            {items === null ? (
              !entry?.error && <p className="session-empty">Loading…</p>
            ) : rows.length === 0 ? (
              <p className="session-empty">{filtering ? (paged && more ? "None of the loaded ones match." : full ? "No recent past sessions match." : "No past sessions match.") : "No past sessions."}</p>
            ) : (
              rows.map(row)
            )}
          </nav>
          {paged && items !== null && (
            <div className="history-older" aria-live="polite">
              {older?.error && (
                <p className="form-error" role="alert">Couldn't load older sessions: {older.error}</p>
              )}
              {older?.capped && <p className="history-more">The latest {older.items.length} older sessions are loaded. Search to find others.</p>}
              {more && (
                <button type="button" disabled={older?.loading} onClick={() => olderHistory(project)}>
                  {older?.loading ? "Loading older sessions…" : older?.error ? "Retry" : "Older sessions"}
                </button>
              )}
              {filtering && more && <p className="history-more">The filter covers the {count} loaded, not all of them. Search finds any.</p>}
            </div>
          )}
          {!paged && full && (
            <p className="history-more">
              Only the latest {RECENT_PAST} are shown here. For older ones: <code>agentop past-session list --project {project} --limit 1000</code>
            </p>
          )}
        </>
      )}
    </Section>
  );
}

function SearchResults({ found, row, onMore, onRetry, onClear }: {
  found: NonNullable<ProjectHistory["search"]>;
  row(item: HistoryItem): React.ReactNode;
  onMore(): void;
  onRetry(): void;
  onClear(): void;
}) {
  return (
    <div className="history-results" aria-label="Search results">
      <p className="history-more">
        Searching all past sessions for “{found.query}” (names, folders, tools, models, IDs).{" "}
        <button type="button" className="link-button" onClick={onClear}>Show the latest again</button>
      </p>
      <nav className="session-list" aria-label="Search results" aria-busy={found.loading || undefined}>
        {found.items.map(row)}
        {found.items.length === 0 && found.loading && <p className="session-empty">Searching…</p>}
        {found.items.length === 0 && !found.loading && !found.error && <p className="session-empty">No past session matches “{found.query}”.</p>}
      </nav>
      {found.error && (
        <div className="history-error" role="alert">
          <p className="form-error">Couldn't search: {found.error}</p>
          <button type="button" disabled={found.loading} onClick={onRetry}>Retry</button>
        </div>
      )}
      {found.cursor && !found.error && (
        <button type="button" disabled={found.loading} onClick={onMore}>{found.loading ? "Searching…" : "More results"}</button>
      )}
      {found.capped && <p className="history-more">The first {found.items.length} matches are shown. Narrow the search for others.</p>}
    </div>
  );
}

/** A tab whose past session isn't known: still asking, gone, or the service couldn't say. */
function PastUnknown({ historyId, lookup, onClose }: { historyId: string; lookup?: PastLookup; onClose?(): void }) {
  const lookPast = useApp((s) => s.lookPast);
  if (lookup?.state === "gone") {
    return (
      <>
        <p className="view-empty">This session is no longer in Past sessions: it was resumed or deleted.</p>
        {onClose && <div className="stop-buttons"><button type="button" onClick={onClose}>Close tab</button></div>}
      </>
    );
  }
  if (lookup?.state === "error") {
    return (
      <>
        <p className="view-empty" role="alert">Couldn't load this past session: {lookup.error}</p>
        <div className="stop-buttons"><button type="button" onClick={() => lookPast(historyId)}>Retry</button></div>
      </>
    );
  }
  return <p className="view-empty">Loading…</p>;
}

/**
 * What a past session's transcript holds. Read when it is shown, and again
 * when the session was used since: the service reads the whole transcript.
 */
function TranscriptStats({ item, lookup }: { item: HistoryItem; lookup?: PastLookup }) {
  const stats = lookup?.stats ?? (lookup?.state === "error" ? null : undefined);
  if (stats === undefined) return <p className="detail-empty">Reading the transcript…</p>;
  if (stats === null) return <p className="detail-empty">The transcript couldn't be read.</p>;
  const files = `${stats.files}${stats.truncated ? "+" : ""} ${stats.files === 1 ? "file" : "files"}`;
  return (
    <>
      <KeyValueList>
        <KeyValueRow label="Prompts" value={String(stats.prompts)} />
        <KeyValueRow label="Replies" value={String(stats.replies)} />
        <KeyValueRow label="Size" value={`${formatBytes(stats.bytes)} in ${files}${stats.archived ? ", from the Memory archive" : ""}`} />
      </KeyValueList>
      <h3>Tokens</h3>
      {stats.token_usage ? (
        <KeyValueList>
          <TokenRows usage={stats.token_usage} />
        </KeyValueList>
      ) : (
        <p className="detail-empty">Not recorded by {item.tool}.</p>
      )}
    </>
  );
}

/** The right panel while a past session's tab has focus: what it was, its transcript, its files. */
export function PastDetails({ historyId }: { historyId: string }) {
  const { item, lookup } = usePast(historyId);
  if (!item) {
    return (
      <Section id="details" title="Details">
        <PastUnknown historyId={historyId} lookup={lookup} />
      </Section>
    );
  }
  return (
    <>
      <Section id="details" title="Details">
        <KeyValueList>
          <KeyValueRow label="Name" value={item.name} />
          <KeyValueRow label="Title" value={item.title ? formatTitle(item.title) : "Untitled"} />
          {item.description && <KeyValueRow label="Description" value={item.description} />}
          <KeyValueRow label="Tool" value={item.tool} />
          <KeyValueRow label="Directory" value={item.cwd || "Unknown"} copy={item.cwd || undefined} />
          <KeyValueRow label="Started" value={when(item.created_at)} />
          <KeyValueRow label="Last used" value={when(item.last_active)} />
          <KeyValueRow label="Session ID" value={item.session_id} copy={item.session_id} />
        </KeyValueList>
      </Section>
      <Section id="transcript" title="Transcript">
        <TranscriptStats item={item} lookup={lookup} />
      </Section>
      {item.cwd && <PluginSlot slot="right-panel" sessionId={item.id} />}
      {item.cwd && <FilesSection key={`files/${item.id}`} sessionId={item.id} tool={item.tool} />}
    </>
  );
}

/** A past session's conversation, read while it is shown, and again when it was used since. */
function useConversation(item: HistoryItem | undefined, reloads: number, onScreen: boolean): HistoryConversation | null | undefined {
  const pastConversation = useApp((s) => s.pastConversation);
  const fail = useApp((s) => s.setError);
  const connection = useApp((s) => s.activeId);
  const usable = useUsable(onScreen);
  const [chat, setChat] = useState<HistoryConversation | null | undefined>(undefined);
  const id = item?.id;
  const wanted = id ? `${connection}\n${id}\n${item.last_active}\n${reloads}` : "";
  const read = useRef("");
  useEffect(() => {
    if (!id || !usable || read.current === wanted) return;
    const controller = new AbortController();
    pastConversation(id, controller.signal).then(
      (found) => {
        read.current = wanted;
        setChat(found);
      },
      (error) => {
        if (controller.signal.aborted) return;
        setChat(null);
        fail(error instanceof Error ? error.message : String(error));
      },
    );
    return () => controller.abort();
  }, [id, usable, wanted, pastConversation, fail]);
  return chat;
}

/** A past session in the main area: its conversation, with Resume and Delete above it. */
export function PastSessionView({ historyId, onClose, onScreen = true }: { historyId: string; onClose(): void; onScreen?: boolean }) {
  const { item, lookup } = usePast(historyId, onScreen);
  const resumeHistory = useApp((s) => s.resumeHistory);
  const removeHistory = useApp((s) => s.removeHistory);
  const { atLimit, max } = useLimit();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reloads, setReloads] = useState(0);
  const chat = useConversation(item, reloads, onScreen);
  useEffect(() => setConfirming(false), [historyId]);

  if (!item) {
    return (
      <section className="view past-session" aria-label="Past session">
        <PastUnknown historyId={historyId} lookup={lookup} onClose={onClose} />
      </section>
    );
  }

  async function run(action: () => Promise<void>) {
    setBusy(true);
    try {
      await action();
    } finally {
      setBusy(false);
    }
  }

  const resumable = !!item.cwd && !atLimit;
  const why = !item.cwd ? "Its directory isn't known, so it can't be resumed" : atLimit ? `${LIMIT_MESSAGE} (at most ${max})` : "Resume this session in a new terminal";
  return (
    <section className="viewer past-session" aria-label={`Past session ${item.name}`}>
      <div className="viewer-bar">
        <span className="viewer-path" title={item.cwd}>
          <span className="viewer-source">Past session</span>
          {item.name}
        </span>
        {chat && <span className="viewer-meta">{chat.total} {chat.total === 1 ? "message" : "messages"}</span>}
        {confirming ? (
          <>
            <span className="viewer-confirm">Delete its transcript from {item.tool}? It can't be resumed afterwards.</span>
            <button type="button" onClick={() => setConfirming(false)}>Keep</button>
            <button type="button" className="primary" disabled={busy} onClick={() => void run(() => removeHistory(item))}>Delete for good</button>
          </>
        ) : (
          <>
            <button type="button" className="primary" title={why} disabled={!resumable || busy} onClick={() => void run(() => resumeHistory(item))}>
              Resume
            </button>
            <button type="button" onClick={() => setConfirming(true)}>Delete</button>
            <button type="button" onClick={() => setReloads((n) => n + 1)}>Reload</button>
          </>
        )}
      </div>
      {atLimit && !confirming && <p className="viewer-note" role="status">{LIMIT_MESSAGE}</p>}
      {chat === undefined ? null : chat === null ? (
        <div className="placard">
          <h2>Can't read this conversation</h2>
          <p>The transcript couldn't be read.</p>
        </div>
      ) : (
        <ChatView messages={chat.messages} total={chat.total} label={`Conversation in ${item.name}`} />
      )}
    </section>
  );
}
