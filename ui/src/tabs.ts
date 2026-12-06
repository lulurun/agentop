/**
 * The middle panel's tabs (docs/0_10_ui.md): a left and a right area, each a tab
 * bar showing one buffer at a time. Pure functions of a Layout, tested on their own.
 */

/**
 * `workdir` is the session's working directory, `memory` the notes the agent tool keeps for its project, `transcript`
 * one of the tool's log files for it, `project` a project's folder, such as its results/.
 */
export type FileSource = "workdir" | "memory" | "transcript" | "project";

export interface FileRef {
  /** The session the file is read through; for `project`, the project's name. */
  sessionId: string;
  source: FileSource;
  /** Relative to the source's folder. */
  path: string;
  /** `diff` shows the file's changes instead of its text, as a file from the Changes list does. */
  view?: "diff";
  /** For a diff: the repository's folder, relative to the source's, that git runs in ("" for the folder itself). */
  repo?: string;
  /** For a diff: only the staged, unstaged or untracked change. Without it, the file against HEAD. */
  stage?: DiffStage;
  /** For a diff of a rename: the path it had, relative to the source's folder. */
  oldPath?: string;
}

export type DiffStage = "staged" | "unstaged" | "untracked";

export type TabContent =
  | { kind: "session"; sessionId: string }
  | { kind: "file"; file: FileRef }
  | { kind: "status" }
  | { kind: "new-session" }
  /** A past session from the History list, by its ID there (`HistoryItem.id`), to resume or delete. */
  | { kind: "past"; historyId: string }
  /** One of a plugin's views, named by the plugin's feature (`UiPlugin.feature.views`). */
  | { kind: "plugin"; plugin: string; view: string; key?: string };

export type TabKind = TabContent["kind"];

export interface Tab {
  id: string;
  content: TabContent;
  /** A feature's default tab: it can be moved, but not closed. */
  pinned?: boolean;
  /** Pinned to its area too: it can't be moved, nor have its content replaced. */
  fixed?: boolean;
}

export interface Group {
  tabs: Tab[];
  active: string | null;
  /** Shut with its toggle in the header: its tabs are kept, but it doesn't show. */
  hidden?: boolean;
}

export type Area = "left" | "right";
export const AREAS: readonly Area[] = ["left", "right"];

/** The middle panel: a left area, a right area, either, or neither (the background shows). */
export interface Layout {
  left: Group | null;
  right: Group | null;
  /** The active area, which tab keys act on. */
  focused: Area;
}

/**
 * - `replace`: take the place of the area's tab of the same kind, as clicking a session does.
 * - `tab`: a new tab after the area's active one.
 * - `also`: in this area even when it is open in the other, as asked for by name ("Open in the
 *   right area"); only a session or a file, which make sense twice.
 *
 * Otherwise content already open in either area is shown where it is.
 */
export type OpenMode = "replace" | "tab" | "also";

export const other = (area: Area): Area => (area === "left" ? "right" : "left");

let counter = 0;
export function newTabId(): string {
  counter += 1;
  return `t${Date.now().toString(36)}${counter}`;
}

export function emptyLayout(): Layout {
  return { left: null, right: null, focused: "left" };
}

/** The areas that are there, shut ones too, left first. */
export function areasOf(layout: Layout): [Area, Group][] {
  return AREAS.flatMap((area) => (layout[area] ? [[area, layout[area]!] as [Area, Group]] : []));
}

/** The areas the middle panel shows, left first. */
export function shownAreas(layout: Layout): [Area, Group][] {
  return areasOf(layout).filter(([, group]) => !group.hidden);
}

const shown = (layout: Layout, area: Area) => !!layout[area] && !layout[area]!.hidden;

function reveal(group: Group): Group {
  if (!group.hidden) return group;
  const { hidden: _, ...rest } = group;
  return rest;
}

/**
 * The middle panel never shuts its last area, and the active area is one it shows: an area
 * shut with none shown beside it opens again.
 */
export function keepShown(layout: Layout): Layout {
  let next = layout;
  if (!shown(next, "left") && !shown(next, "right")) {
    const area = next[next.focused] ? next.focused : next.left ? "left" : next.right ? "right" : null;
    if (!area) return layout;
    next = { ...next, [area]: reveal(next[area]!), focused: area };
  }
  if (!shown(next, next.focused) && shown(next, other(next.focused))) next = { ...next, focused: other(next.focused) };
  return next;
}

/** Shut or open an area with its header toggle, keeping its tabs. The only area shown can't be shut. */
export function toggleArea(layout: Layout, area: Area): Layout {
  const group = layout[area];
  if (!group) return layout;
  if (group.hidden) return { ...layout, [area]: reveal(group) };
  if (!shown(layout, other(area))) return layout;
  return { ...layout, [area]: { ...group, hidden: true }, focused: other(area) };
}

export function sameContent(a: TabContent, b: TabContent): boolean {
  if (a.kind === "session" && b.kind === "session") return a.sessionId === b.sessionId;
  if (a.kind === "file" && b.kind === "file") {
    return (
      a.file.sessionId === b.file.sessionId &&
      a.file.source === b.file.source &&
      a.file.path === b.file.path &&
      (a.file.view ?? null) === (b.file.view ?? null) &&
      (a.file.repo ?? null) === (b.file.repo ?? null) &&
      (a.file.stage ?? null) === (b.file.stage ?? null)
    );
  }
  if (a.kind === "plugin" && b.kind === "plugin") {
    return a.plugin === b.plugin && a.view === b.view && (a.key ?? null) === (b.key ?? null);
  }
  if (a.kind === "past" && b.kind === "past") return a.historyId === b.historyId;
  return a.kind === b.kind && (a.kind === "status" || a.kind === "new-session");
}

/**
 * The session a tab belongs to. A file tab belongs to the session whose
 * directory or transcript it is from; other kinds belong to none.
 */
export function sessionOf(content: TabContent): string | undefined {
  if (content.kind === "session") return content.sessionId;
  if (content.kind === "file") return content.file.source === "project" ? undefined : content.file.sessionId;
  return undefined;
}

/** Only sessions and files make sense twice, side by side. */
export function canSplit(content: TabContent): boolean {
  return content.kind === "session" || content.kind === "file";
}

/** The layout with a feature's pinned tab in it: first in the left area, unless it was moved. The same layout when it is. */
export function withPinnedTab(layout: Layout, pinned: Tab): Layout {
  if (findOpen(layout, pinned.content)) return layout;
  const left = layout.left;
  if (!left) return { ...layout, left: { tabs: [pinned], active: pinned.id }, focused: layout.right ? layout.focused : "left" };
  return { ...layout, left: { ...left, tabs: [pinned, ...left.tabs], active: left.active ?? pinned.id } };
}

/**
 * The layout with a fixed tab in its area: added first there if missing, moved back from the other
 * area, and never twice. The same layout when it is already so. A shut area stays shut.
 */
export function withFixedTab(layout: Layout, fixed: Tab, area: Area): Layout {
  const same = (t: Tab) => sameContent(t.content, fixed.content);
  const away = other(area);
  const found = layout[area]?.tabs.filter(same) ?? [];
  const strays = layout[away]?.tabs.some(same) ?? false;
  if (!strays && found.length === 1 && found[0].pinned && found[0].fixed) return layout;
  let next = layout;
  if (strays) {
    const group = layout[away]!;
    const rest = group.tabs.filter((t) => !same(t));
    next = withArea(next, away, rest.length ? { ...group, tabs: rest, active: rest.some((t) => t.id === group.active) ? group.active : rest[0].id } : null);
  }
  const group = next[area];
  const keep = found[0];
  let placed: Group;
  if (keep) {
    const tabs = group!.tabs.filter((t) => !same(t) || t === keep).map((t) => (t === keep ? { ...t, pinned: true, fixed: true } : t));
    placed = { ...group!, tabs, active: tabs.some((t) => t.id === group!.active) ? group!.active : keep.id };
  } else {
    const taken = areasOf(next).some(([, g]) => g.tabs.some((t) => t.id === fixed.id));
    const tab: Tab = { ...fixed, id: taken ? newTabId() : fixed.id, pinned: true, fixed: true };
    placed = group ? { ...group, tabs: [tab, ...group.tabs], active: group.active ?? tab.id } : { tabs: [tab], active: tab.id };
  }
  next = withArea(next, area, placed);
  return next[next.focused] ? next : { ...next, focused: area };
}

/** Open every area there is, keeping which is active: as when a project is entered. */
export function showAll(layout: Layout): Layout {
  if (!layout.left?.hidden && !layout.right?.hidden) return layout;
  return { ...layout, left: layout.left && reveal(layout.left), right: layout.right && reveal(layout.right) };
}

/** A layout of one pinned tab, the default of a feature that opens with one. */
export function pinnedLayout(content: TabContent, id = "home"): Layout {
  return { left: { tabs: [{ id, content, pinned: true }], active: id }, right: null, focused: "left" };
}

export function activeTab(group: Group | null | undefined): Tab | undefined {
  return group?.tabs.find((t) => t.id === group.active);
}

/** The active area's active tab. */
export function focusedTab(layout: Layout): Tab | undefined {
  return activeTab(layout[layout.focused]);
}

function withArea(layout: Layout, area: Area, group: Group | null): Layout {
  return { ...layout, [area]: group };
}

function insertAfterActive(group: Group, tab: Tab): Group {
  const at = group.tabs.findIndex((t) => t.id === group.active);
  const tabs = group.tabs.slice();
  tabs.splice(at < 0 ? tabs.length : at + 1, 0, tab);
  return { tabs, active: tab.id };
}

/** What a tab of this content can take the place of with `replace`, or null for always a new tab. */
function slotOf(content: TabContent): string | null {
  if (content.kind === "session" || content.kind === "past") return content.kind;
  if (content.kind === "plugin") return `plugin:${content.plugin}:${content.view}`;
  return null;
}

function findOpen(layout: Layout, content: TabContent): [Area, Tab] | undefined {
  for (const [area, group] of areasOf(layout)) {
    const tab = group.tabs.find((t) => sameContent(t.content, content));
    if (tab) return [area, tab];
  }
  return undefined;
}

export function open(layout: Layout, content: TabContent, area: Area, mode: OpenMode = "replace", id = newTabId()): Layout {
  const also = mode === "also" && canSplit(content);
  const found = also ? findOpen({ ...layout, [other(area)]: null }, content) : findOpen(layout, content);
  if (found) {
    return activate(layout, found[0], found[1].id);
  }
  const shut = layout[area];
  if (!shut) return { ...withArea(layout, area, { tabs: [{ id, content }], active: id }), focused: area };
  const group = reveal(shut);
  const slot = slotOf(content);
  if (mode !== "tab" && slot) {
    // The active tab of the same kind; for a plugin's view, any tab of it in the area.
    const current = activeTab(group);
    const target =
      current && !current.fixed && slotOf(current.content) === slot ? current
      : content.kind === "plugin" ? group.tabs.find((t) => !t.fixed && slotOf(t.content) === slot)
      : undefined;
    if (target) {
      const tabs = group.tabs.map((t) => (t.id === target.id ? { ...t, content } : t));
      return { ...withArea(layout, area, { tabs, active: target.id }), focused: area };
    }
  }
  return { ...withArea(layout, area, insertAfterActive(group, { id, content })), focused: area };
}

export function activate(layout: Layout, area: Area, tabId: string): Layout {
  const group = layout[area];
  if (!group?.tabs.some((t) => t.id === tabId)) return layout;
  return { ...withArea(layout, area, { ...reveal(group), active: tabId }), focused: area };
}

/** The active area's tab at `index`, made active. */
export function activateAt(layout: Layout, index: number): Layout {
  const tab = layout[layout.focused]?.tabs[index];
  return tab ? activate(layout, layout.focused, tab.id) : layout;
}

/** Make an area the active one, opening it if it was shut. */
export function focusArea(layout: Layout, area: Area): Layout {
  const group = layout[area];
  if (!group || (layout.focused === area && !group.hidden)) return layout;
  return { ...withArea(layout, area, reveal(group)), focused: area };
}

/** Drop an empty area; the active area moves to the other one if it went. */
function compact(layout: Layout): Layout {
  const left = layout.left?.tabs.length ? layout.left : null;
  const right = layout.right?.tabs.length ? layout.right : null;
  const focused = (layout.focused === "left" ? left : right) ? layout.focused : left ? "left" : right ? "right" : "left";
  return keepShown({ left, right, focused });
}

export function close(layout: Layout, area: Area, tabId: string): Layout {
  const group = layout[area];
  const at = group?.tabs.findIndex((t) => t.id === tabId) ?? -1;
  if (!group || at < 0 || group.tabs[at].pinned) return layout;
  const tabs = group.tabs.filter((t) => t.id !== tabId);
  // Closing the active tab shows its right neighbour, or else its left one.
  const active = group.active === tabId ? (tabs[Math.min(at, tabs.length - 1)]?.id ?? null) : group.active;
  return compact(withArea(layout, area, { ...group, tabs, active }));
}

/** Close the active area's tab. */
export function closeActive(layout: Layout): Layout {
  const tab = focusedTab(layout);
  return tab ? close(layout, layout.focused, tab.id) : layout;
}

/** Close every tab that belongs to a session, as when the session is closed. */
export function closeSession(layout: Layout, sessionId: string): Layout {
  return closeWhere(layout, (content) => sessionOf(content) === sessionId);
}

/** Close every tab whose content matches, pinned ones too, as when a plugin is turned off. */
export function closeWhere(layout: Layout, matches: (content: TabContent) => boolean): Layout {
  let next = layout;
  for (const [area, group] of areasOf(layout)) {
    for (const tab of group.tabs) {
      if (!matches(tab.content)) continue;
      const now = next[area];
      if (!now) continue;
      next = close(withArea(next, area, { ...now, tabs: now.tabs.map((t) => (t.id === tab.id ? { ...t, pinned: false } : t)) }), area, tab.id);
    }
  }
  return next;
}

/** Replace every tab's content that matches, as when a resumed past session becomes a session. */
export function mapContent(layout: Layout, change: (content: TabContent) => TabContent): Layout {
  const map = (group: Group | null) => group && { ...group, tabs: group.tabs.map((t) => ({ ...t, content: change(t.content) })) };
  return { ...layout, left: map(layout.left), right: map(layout.right) };
}

/** Move a tab to the other area, making it if it isn't there. */
export function moveToOther(layout: Layout, area: Area, tabId: string): Layout {
  const source = layout[area];
  const tab = source?.tabs.find((t) => t.id === tabId);
  if (!source || !tab || tab.fixed) return layout;
  const to = other(area);
  const at = source.tabs.findIndex((t) => t.id === tabId);
  const rest = source.tabs.filter((t) => t.id !== tabId);
  const from = { ...source, tabs: rest, active: source.active === tabId ? (rest[Math.min(at, rest.length - 1)]?.id ?? null) : source.active };
  const destination = reveal(layout[to] ?? { tabs: [], active: null });
  const existing = destination.tabs.find((t) => sameContent(t.content, tab.content));
  const moved = existing ? { ...destination, active: existing.id } : insertAfterActive(destination, tab);
  return compact({ ...withArea(withArea(layout, area, from), to, moved), focused: to });
}

/** Whether a value read from storage is a tab's content. */
export function isTabContent(content: unknown): content is TabContent {
  if (!content || typeof content !== "object") return false;
  const c = content as Record<string, unknown>;
  switch (c.kind) {
    case "session":
      return typeof c.sessionId === "string";
    case "file":
      return !!c.file && typeof (c.file as FileRef).path === "string" && typeof (c.file as FileRef).sessionId === "string";
    case "status":
    case "new-session":
      return true;
    case "past":
      return typeof c.historyId === "string";
    case "plugin":
      return typeof c.plugin === "string" && typeof c.view === "string";
    default:
      return false;
  }
}

function validGroup(g: unknown): g is Group {
  const group = g as Group;
  return !!group && Array.isArray(group.tabs) && group.tabs.every((t) => typeof t?.id === "string" && isTabContent(t.content));
}

/** A saved layout from storage, or null if it isn't one. Reads the older `{groups, focused}` too. */
export function parseLayout(value: unknown): Layout | null {
  if (!value || typeof value !== "object") return null;
  const saved = value as Record<string, unknown>;
  if (Array.isArray(saved.groups)) {
    const groups = saved.groups as unknown[];
    if (!groups.every(validGroup)) return null;
    return parseLayout({ left: groups[0] ?? null, right: groups[1] ?? null, focused: saved.focused === 1 ? "right" : "left" });
  }
  const left = withoutStart(saved.left);
  const right = withoutStart(saved.right);
  const { focused } = saved;
  if ((left !== null && !validGroup(left)) || (right !== null && !validGroup(right)) || (focused !== "left" && focused !== "right")) return null;
  return compact({ left: left as Group | null, right: right as Group | null, focused });
}

/** A saved group without Sessions' old start tab, so a layout saved with one keeps its other tabs. */
function withoutStart(value: unknown): unknown {
  const group = value as Group | null;
  if (!group || !Array.isArray(group.tabs)) return value;
  const tabs = group.tabs.filter((t) => (t?.content as { kind?: unknown } | undefined)?.kind !== "start");
  if (tabs.length === group.tabs.length) return group;
  return { ...group, tabs, active: tabs.some((t) => t.id === group.active) ? group.active : (tabs[0]?.id ?? null) };
}
