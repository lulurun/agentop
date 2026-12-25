import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { ServiceClient, Session } from "../api/client";
import { guarded } from "../plugins/guarded";
import { UI_PLUGINS } from "../plugins/registry";
import { FileTab, PluginTab } from "../plugins/Slot";
import { activeConnection, layoutOf, layoutReady, ownerOf, sessionTitle, splitOf, tabSession, useApp, viewOf } from "../store";
import { DEFAULT_SPLIT, MAX_SPLIT, MIN_SPLIT, splitAt } from "../sizes";
import { Splitter } from "./Splitter";
import { areasOf, type Area, type Group, type Tab } from "../tabs";
import { focusMenu, menuKeyDown, useDismiss, useFocusReturn } from "../popup";
import type { FeatureId } from "../features";
import { connectionName } from "../connections";
import { PastSessionView, usePastName } from "./HistoryView";
import { tabTag, TerminalTab } from "../terminal/pool";
import { NewSession } from "./NewSession";
import { AreaHidden } from "../terminal/areaHidden";
import { keyHint } from "../hotkeys";
import { ErrorBoundary, RegionBoundary } from "./ErrorBoundary";
import { StatusView } from "./StatusView";

function baseName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

/** A plugin view's tab label and title. A plugin's own functions may throw: the view's plain name stands in. */
export function pluginTabLabel(plugin: string, viewId: string, key?: string): { label: string; title: string } {
  const view = UI_PLUGINS[plugin]?.feature?.views[viewId];
  const label = guarded(plugin, "view label", () => view?.label || viewId, viewId);
  if (!key) return { label, title: label };
  const named = view?.tabLabel ? guarded(plugin, "tab label", () => view.tabLabel!(key), undefined) : undefined;
  return { label: named ?? `${label}: ${key}`, title: named ?? label };
}

function useTabLabel(tab: Tab, onScreen: boolean): { label: string; title: string; status?: string } {
  const id = useApp((s) => tabSession(s.sessions, tab.content));
  const session = useApp((s) => (id ? s.sessions[id] : undefined));
  const historyId = tab.content.kind === "past" ? tab.content.historyId : undefined;
  const past = usePastName(historyId, onScreen);
  const service = useApp((s) => connectionName(activeConnection(s), s.link.state === "connected" || s.link.state === "reconnecting" ? s.link.service.name : undefined));
  const { content } = tab;
  if (content.kind === "status") return { label: "Status", title: `Status of ${service}` };
  if (content.kind === "new-session") return { label: "New session", title: `New session on ${service}` };
  if (content.kind === "past") return { label: past?.name ?? "Past session", title: past ? `Past session in ${past.cwd}` : "Past session" };
  if (content.kind === "plugin") {
    return { ...pluginTabLabel(content.plugin, content.view, content.key), ...(content.key ? { status: session?.status } : {}) };
  }
  if (content.kind === "session") {
    return session
      ? { label: sessionTitle(session), title: session.cwd, status: session.status }
      : { label: "Session", title: content.sessionId };
  }
  const { file } = content;
  const where = file.source === "transcript" ? "transcript" : file.source === "project" ? `project ${file.sessionId}` : (session?.cwd ?? "");
  const diff = file.view === "diff";
  const kind = diff && file.stage ? `${file.stage} diff` : "diff";
  return { label: diff ? `${baseName(file.path)} (${kind})` : baseName(file.path), title: `${diff ? "Changes to " : ""}${file.path} (${where})` };
}

/** Right-click menu for a tab or a session row, which is its `trigger`. */
export function Menu({ x, y, trigger, items, onClose }: { x: number; y: number; trigger: HTMLElement; items: [string, () => void][]; onClose(): void }) {
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(true, onClose, { inside: ref, capture: true });
  useFocusReturn(true, ref, () => trigger);
  // Only on opening: the owner draws again as its session changes, which mustn't move the focus.
  useEffect(() => {
    if (ref.current) focusMenu(ref.current);
  }, []);
  return (
    <div
      ref={ref}
      className="menu"
      role="menu"
      style={{ left: x, top: y }}
      onKeyDown={(event) =>
        menuKeyDown(event, () => {
          trigger.focus();
          onClose();
        })
      }
    >
      {items.map(([label, run]) => (
        <button
          key={label}
          type="button"
          role="menuitem"
          onClick={() => {
            onClose();
            run();
          }}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

function TabButton({ feature, tab, area, active, onScreen }: { feature: FeatureId; tab: Tab; area: Area; active: boolean; onScreen: boolean }) {
  const { label, title, status } = useTabLabel(tab, onScreen);
  const activateTab = useApp((s) => s.activateTab);
  const closeTab = useApp((s) => s.closeTab);
  const moveTab = useApp((s) => s.moveTab);
  const [menu, setMenu] = useState<{ x: number; y: number; trigger: HTMLElement } | null>(null);

  return (
    // A press on the tab's own box, such as where an inactive tab's hidden × is, selects the tab.
    <div
      className="tab"
      role="presentation"
      data-active={active || undefined}
      data-kind={tab.content.kind}
      data-pinned={tab.pinned || undefined}
      onClick={(event) => event.target === event.currentTarget && activateTab(feature, area, tab.id)}
    >
      <button
        type="button"
        role="tab"
        className="tab-label"
        aria-selected={active}
        title={title}
        data-status={status}
        onClick={() => activateTab(feature, area, tab.id)}
        onAuxClick={(event) => {
          if (event.button === 1) closeTab(feature, area, tab.id);
        }}
        onContextMenu={(event) => {
          event.preventDefault();
          // A fixed tab can't be closed or moved, so it has no menu.
          if (!tab.fixed) setMenu({ x: event.clientX, y: event.clientY, trigger: event.currentTarget });
        }}
      >
        {label}
      </button>
      {!tab.pinned && (
        <button type="button" className="tab-close" aria-label={`Close ${label}`} title="Close" onClick={() => closeTab(feature, area, tab.id)}>
          ×
        </button>
      )}
      {menu && (
        <Menu
          x={menu.x}
          y={menu.y}
          trigger={menu.trigger}
          onClose={() => setMenu(null)}
          items={[
            ...(tab.pinned ? [] : ([["Close", () => closeTab(feature, area, tab.id)]] as [string, () => void][])),
            [area === "left" ? "Move to the right area" : "Move to the left area", () => moveTab(feature, area, tab.id)],
          ]}
        />
      )}
    </div>
  );
}

/** What a tab shows when drawing it fails: a plain name, and the same ways to open and close it. */
function BrokenTab({ feature, tab, area, active }: { feature: FeatureId; tab: Tab; area: Area; active: boolean }) {
  const activateTab = useApp((s) => s.activateTab);
  const closeTab = useApp((s) => s.closeTab);
  return (
    <div className="tab" role="presentation" data-active={active || undefined} data-kind={tab.content.kind} data-broken>
      <button type="button" role="tab" className="tab-label" aria-selected={active} onClick={() => activateTab(feature, area, tab.id)}>Tab</button>
      {!tab.pinned && <button type="button" className="tab-close" aria-label="Close tab" title="Close" onClick={() => closeTab(feature, area, tab.id)}>×</button>}
    </div>
  );
}

function TabBar({ feature, group, area, onScreen }: { feature: FeatureId; group: Group; area: Area; onScreen: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const list = ref.current;
    if (!list) return;
    const reveal = () => {
      const active = list.querySelector<HTMLElement>(".tab[data-active]");
      if (!active || !list.clientWidth) return;
      const bounds = list.getBoundingClientRect();
      const tab = active.getBoundingClientRect();
      if (tab.left < bounds.left) list.scrollLeft += tab.left - bounds.left;
      else if (tab.right > bounds.right) list.scrollLeft += tab.right - bounds.right;
    };
    reveal();
    // Tabs widen without the strip resizing, as when session titles or fonts load after the layout.
    const observer = new ResizeObserver(reveal);
    observer.observe(list);
    for (const tab of list.children) observer.observe(tab);
    return () => observer.disconnect();
    // The group changes on every activation, so choosing an already active buffer from a list reveals its tab again.
  }, [group]);

  return (
    <div className="tab-bar">
      <div ref={ref} className="tab-list" role="tablist" aria-label={area === "left" ? "Left area tabs" : "Right area tabs"}>
        {group.tabs.map((tab) => (
          <ErrorBoundary key={tab.id} fallback={() => <BrokenTab feature={feature} tab={tab} area={area} active={tab.id === group.active} />}>
            <TabButton feature={feature} tab={tab} area={area} active={tab.id === group.active} onScreen={onScreen} />
          </ErrorBoundary>
        ))}
      </div>
    </div>
  );
}

const AreaContext = createContext<Area>("left");

/** The area of the buffer this is drawn in, for an action inside it to open its tab there. */
export function useArea(): Area {
  return useContext(AreaContext);
}

export interface SessionPaneProps {
  session: Session | undefined;
  sessionId: string;
  tabKey: string;
  /** Its group has focus and it is the tab shown there. */
  focused: boolean;
  /** Shown, not kept out of sight for a quick return. */
  visible: boolean;
  /** Visible, in a Workbench that is too. */
  onScreen: boolean;
  client: ServiceClient;
  onClose(): void;
}

/**
 * How many sessions each group keeps on the page, the shown one included, with their search and
 * input forms. Their terminals are the pool's (terminal/pool.ts), as every other's.
 */
export const KEEP_SESSIONS = 3;

export const KEEP_FILES = 10;

function FilePanes({ group }: { group: Group }) {
  const [recent, setRecent] = useState<string[]>([]);
  const files = group.tabs.filter((tab) => tab.content.kind === "file");
  const active = files.find((tab) => tab.id === group.active);
  const alive = recent.filter((id) => files.some((tab) => tab.id === id));
  const kept = active ? [active.id, ...alive.filter((id) => id !== active.id)].slice(0, KEEP_FILES) : alive;
  if (kept.length !== recent.length || kept.some((id, index) => id !== recent[index])) setRecent(kept);
  return kept.map((id) => {
    const tab = files.find((file) => file.id === id)!;
    if (tab.content.kind !== "file") return null;
    const visible = tab.id === active?.id;
    return (
      <div key={tab.id} className="tab-pane" data-file-buffer hidden={!visible || undefined} aria-hidden={!visible || undefined}>
        <FileTab file={tab.content.file} />
      </div>
    );
  });
}

/** A session kept on the page, and the tab that showed it last. */
interface Kept {
  /** The view it was shown in: tab IDs, a fixed tab's above all, repeat between projects. */
  scope: string;
  sessionId: string;
  tabId: string;
}

/** One session's pane, drawn again only when that session changes. */
function SessionSlot({
  sessionId,
  renderSession,
  ...rest
}: Omit<SessionPaneProps, "client" | "session"> & { renderSession(props: Omit<SessionPaneProps, "client">): ReactNode }) {
  const session = useApp((s) => s.sessions[sessionId]);
  return <>{renderSession({ ...rest, session, sessionId })}</>;
}

/** One group: its tab bar and its active tab's contents. */
function GroupView({
  feature,
  group,
  area,
  alone,
  focused,
  renderSession,
  share,
  hidden,
  shut,
}: {
  /** Out of sight: its area is hidden, or the whole workbench is. */
  hidden: boolean;
  /** Its own area is hidden with the header toggle. */
  shut: boolean;
  feature: FeatureId;
  group: Group;
  area: Area;
  /** The only area in the middle panel. */
  alone: boolean;
  /** Its share of the middle panel's width beside the other area. */
  share: number;
  focused: boolean;
  renderSession(props: Omit<SessionPaneProps, "client">): ReactNode;
}) {
  const focusArea = useApp((s) => s.focusArea);
  const closeTab = useApp((s) => s.closeTab);
  const fileScope = useApp((s) => JSON.stringify(ownerOf(s, feature)));
  const connection = useApp((s) => s.activeId);
  const view = useApp((s) => viewOf(ownerOf(s, feature)));
  const tab = group.tabs.find((t) => t.id === group.active);
  // A plugin tab that stands for a session, as a Relay project's Paxton, shows that session's terminal while it has one.
  const standsFor = useApp((s) => (tab?.content.kind === "plugin" ? tabSession(s.sessions, tab.content) : undefined));
  const shownId = tab?.content.kind === "session" ? tab.content.sessionId : standsFor;
  const shown = tab && shownId ? { scope: fileScope, sessionId: shownId, tabId: tab.id } : null;

  // The sessions shown here last, most recent first. A session is in a group's tabs at most
  // once, so it is kept by its id: a tab that switched to another session keeps the one it
  // showed, and going back to it from the list is quick too.
  const [recent, setRecent] = useState<Kept[]>([]);
  if (shown && (recent[0]?.sessionId !== shown.sessionId || recent[0].tabId !== shown.tabId || recent[0].scope !== fileScope)) {
    setRecent([shown, ...recent.filter((k) => k.scope === fileScope && k.sessionId !== shown.sessionId)].slice(0, KEEP_SESSIONS));
  }
  // A kept session goes once the tab that showed it is closed, or once the session is.
  const alive = useApp((s) => recent.filter((k) => s.sessions[k.sessionId]).map((k) => k.sessionId).join("\n")).split("\n");
  const kept = recent.filter(
    (k) => k.scope === fileScope && (k.sessionId === shown?.sessionId || (alive.includes(k.sessionId) && group.tabs.some((t) => t.id === k.tabId))),
  );

  return (
    <section
      className="tab-group"
      data-area={area}
      hidden={shut || undefined}
      data-focused={focused || undefined}
      aria-label={area === "left" ? "Left area" : "Right area"}
      style={alone ? undefined : { flexGrow: share }}
      onPointerDownCapture={() => {
        if (!focused && !shut) focusArea(feature, area);
      }}
      onFocusCapture={() => {
        if (!focused && !shut) focusArea(feature, area);
      }}
    >
      <TabBar feature={feature} group={group} area={area} onScreen={!hidden} />
      <AreaContext.Provider value={area}>
      <AreaHidden.Provider value={shut}>
      <div className="tab-body" role="tabpanel">
        {kept.map((k) => {
          const visible = k.sessionId === shown?.sessionId;
          return (
            <div key={`${fileScope}/${k.sessionId}`} className="tab-pane" hidden={!visible || undefined} aria-hidden={!visible || undefined}>
              <TerminalTab.Provider value={tabTag(connection, view, k.tabId)}>
                <RegionBoundary name="This session's pane" resetKeys={[k.sessionId]}>
                  <SessionSlot
                    sessionId={k.sessionId}
                    tabKey={k.sessionId}
                    focused={focused && visible}
                    visible={visible}
                    onScreen={visible && !hidden}
                    onClose={() => closeTab(feature, area, k.tabId)}
                    renderSession={renderSession}
                  />
                </RegionBoundary>
              </TerminalTab.Provider>
            </div>
          );
        })}
        <FilePanes key={fileScope} group={group} />
        <RegionBoundary name="This tab" resetKeys={[tab?.id]}>
          {tab?.content.kind === "session" || shown
            ? null
            : tab?.content.kind === "file" ? null
            : tab?.content.kind === "status" ? <StatusView key={tab.id} onClose={() => closeTab(feature, area, tab.id)} />
            : tab?.content.kind === "new-session" ? <NewSession key={tab.id} onClose={() => closeTab(feature, area, tab.id)} />
            : tab?.content.kind === "past" ? <PastSessionView key={tab.id} onScreen={!hidden} historyId={tab.content.historyId} onClose={() => closeTab(feature, area, tab.id)} />
            : tab?.content.kind === "plugin" ? (
              <TerminalTab.Provider key={tab.id} value={tabTag(connection, view, tab.id)}>
                <PluginTab pluginId={tab.content.plugin} view={tab.content.view} viewKey={tab.content.key} />
              </TerminalTab.Provider>
            )
            : null}
        </RegionBoundary>
      </div>
      </AreaHidden.Provider>
      </AreaContext.Provider>
    </section>
  );
}

/** The middle panel of a feature: its areas, or with neither, its `background`. */
export function Workbench({
  feature,
  background,
  renderSession,
  hidden = false,
}: {
  feature: FeatureId;
  background: ReactNode;
  renderSession(props: Omit<SessionPaneProps, "client">): ReactNode;
  /** Kept on the page but out of sight, so its terminals stay connected (docs/0_10_ui.md, Tabs). */
  hidden?: boolean;
}) {
  const layout = useApp((s) => layoutOf(s, feature));
  // Until the project's file is read, rather than its defaults, so a restored tab doesn't flash in after another.
  const ready = useApp((s) => layoutReady(s, feature));
  const split = useApp((s) => splitOf(s, feature)) ?? DEFAULT_SPLIT;
  const setSplit = useApp((s) => s.setSplit);
  const ref = useRef<HTMLDivElement>(null);
  const scope = useApp((s) => JSON.stringify(ownerOf(s, feature)));
  const all = ready ? areasOf(layout) : [];
  const areas = all.filter(([, group]) => !group.hidden);
  // A hidden area that has been on screen stays on the page, so its scroll and forms are there on return.
  const seen = useRef({ scope, areas: new Set<Area>() });
  if (seen.current.scope !== scope) seen.current = { scope, areas: new Set() };
  if (!hidden) for (const [area] of areas) seen.current.areas.add(area);
  if (!ready) return null;
  const drawn = all.filter(([area, group]) => !group.hidden || seen.current.areas.has(area));
  const box = () => ref.current?.getBoundingClientRect() ?? new DOMRect();
  const views = drawn.map(([area, group]) => (
    <RegionBoundary key={area} name={`The ${area} area`} className="failure-area">
    <GroupView
      feature={feature}
      group={group}
      area={area}
      alone={areas.length === 1}
      share={area === "left" ? split : 1 - split}
      focused={!hidden && !group.hidden && area === layout.focused}
      hidden={hidden || !!group.hidden}
      shut={!!group.hidden}
      renderSession={renderSession}
    />
    </RegionBoundary>
  ));
  if (views.length && areas.length === 2) {
    views.splice(1, 0, (
      <Splitter
        key="split"
        label="Resize the left and right areas"
        className="splitter-areas"
        value={split * 100}
        min={MIN_SPLIT * 100}
        max={MAX_SPLIT * 100}
        onMove={(x) => {
          const { left, width } = box();
          setSplit(feature, splitAt(x, left, width));
        }}
        onNudge={(dx) => {
          const { left, width } = box();
          setSplit(feature, splitAt(left + split * width + dx, left, width));
        }}
        onReset={() => setSplit(feature, DEFAULT_SPLIT)}
      />
    ));
  }
  const none = areas.length === 0;
  return (
    <>
      {none && !hidden && (all.length ? <HiddenAreas feature={feature} areas={all.map(([area]) => area)} /> : background)}
      {drawn.length > 0 && (
        <div ref={ref} className="workbench" data-areas={areas.length} data-feature={feature} hidden={hidden || none || undefined} aria-hidden={hidden || none || undefined}>
          {views}
        </div>
      )}
    </>
  );
}

/** The middle panel with every area it has hidden: what happened, and the way back. */
function HiddenAreas({ feature, areas }: { feature: FeatureId; areas: Area[] }) {
  const focusArea = useApp((s) => s.focusArea);
  return (
    <div className="placard areas-hidden">
      <h2>{areas.length === 2 ? "Both areas are hidden" : `The ${areas[0]} area is hidden`}</h2>
      <p>Tabs are kept. Bring an area back here or with its button at the top right.</p>
      <div className="placard-actions">
        {areas.map((area) => (
          <button
            key={area}
            type="button"
            onClick={() => {
              // This button goes with the placard: the keyboard moves to the area's own toggle first.
              document.querySelector<HTMLElement>(`.header-tools [data-area-toggle="${area}"]`)?.focus();
              focusArea(feature, area);
            }}
          >
            Show the {area} area ({keyHint(area === "left" ? "8" : "9")})
          </button>
        ))}
      </div>
    </div>
  );
}
