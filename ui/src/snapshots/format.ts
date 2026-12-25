/**
 * A saved layout's format (docs/0_10_ui.md, Saved layouts). `readSnapshot` builds a new object from the fields
 * named here and no others; what is saved goes through it too, so nothing else can be in one.
 */
import type { FeatureId } from "../features";
import { cleanContent } from "../layoutfile";
import { readSide, readSplit } from "../sizes";
import type { Area, TabContent } from "../tabs";

export const SNAPSHOT_VERSION = 1;
export const MAX_NAME = 60;
/** The whole snapshot as JSON, in characters: with MAX_SNAPSHOTS of them, about half of what a browser keeps for a site. */
export const MAX_CHARS = 128 * 1024;
export const MAX_SNAPSHOTS = 20;
export const MAX_SERVICES = 20;
export const MAX_VIEWS = 20;
/** Per area, as in layout.json. */
export const MAX_TABS = 64;
const MAX_LABEL = 100;

/** A tab this app can't open, as from a version with a kind of tab since removed: only what kind it was. */
export interface UnknownContent {
  kind: "unknown";
  was: string;
}

export interface SavedTab {
  id: string;
  content: TabContent | UnknownContent;
}

export interface SavedArea {
  open: boolean;
  tabs: SavedTab[];
  active: string;
}

/** `at` is when it was created, which tells it from another of its ID; null for one that had ended already. */
export interface SavedSession {
  name: string;
  at: number | null;
}

export interface SavedView {
  feature: FeatureId;
  /** Null for a feature's view of no project. */
  project: string | null;
  leftOpen: boolean;
  rightOpen: boolean;
  leftWidth?: number;
  rightWidth?: number;
  split?: number;
  left: SavedArea | null;
  right: SavedArea | null;
  focused: Area;
  /** The session the right panel shows. */
  selected?: string;
}

export interface SavedService {
  connection: string;
  /** Scheme, host and port. */
  origin: string;
  /** The rest of the address as a mark to compare by: a path can be a secret. */
  path: string;
  name: string;
  feature: FeatureId;
  /** When each project named below was created, which tells it from another made since under its name. */
  projects: Record<string, number>;
  sessions: Record<string, SavedSession>;
  views: SavedView[];
}

export interface Snapshot {
  version: typeof SNAPSHOT_VERSION;
  id: string;
  /** Changes with every save, so that one window sees another's. */
  rev: string;
  name: string;
  savedAt: number;
  /** The connection of the service shown. */
  active: string;
  /** This browser's side panels, for features without a project. */
  panels: { leftOpen: boolean; rightOpen: boolean; leftWidth?: number; rightWidth?: number };
  services: SavedService[];
}

export type Refusal = "damaged" | "too-large" | "older" | "newer";
export type ReadResult = { ok: true; snapshot: Snapshot } | { ok: false; reason: Refusal; name?: string };

export const REFUSALS: Record<Refusal, string> = {
  damaged: "It is damaged and can't be read.",
  "too-large": "It is larger than any this app saves.",
  older: "It is in an older form this app no longer reads.",
  newer: "It was saved by a newer version of this app. Reload or update the app to use it.",
};

type Raw = Record<string, unknown>;
class Damaged extends Error {}

const isObject = (value: unknown): value is Raw => !!value && typeof value === "object" && !Array.isArray(value);
const object = (value: unknown): Raw => {
  if (!isObject(value)) throw new Damaged();
  return value;
};
const text = (value: unknown, max: number): string => {
  if (typeof value !== "string" || !value || value.length > max) throw new Damaged();
  return value;
};
const matching = (value: unknown, pattern: RegExp): string => {
  if (typeof value !== "string" || !pattern.test(value)) throw new Damaged();
  return value;
};
const finite = (value: unknown): number => {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new Damaged();
  return value;
};
const flag = (value: unknown): boolean => {
  if (typeof value !== "boolean") throw new Damaged();
  return value;
};
const list = (value: unknown, max: number): unknown[] => {
  if (!Array.isArray(value) || value.length > max) throw new Damaged();
  return value;
};

const FEATURE = /^(sessions|plugin:[A-Za-z0-9_-]{1,100})$/;
/** As the service names projects (`project_records.py`). */
const PROJECT = /^[a-z0-9][a-z0-9_-]{0,95}$/;
const ORIGIN = /^https?:\/\/[^/?#@\s]{1,300}$/;
const HASH = /^[0-9a-z]{0,16}$/;
const KIND = /^[a-z][a-z0-9-]{0,39}$/;
const CONTROL = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]+/gu;

/** A name on one line, without characters that don't show or that turn text around; "" when nothing is left. */
export function cleanName(value: string, max = MAX_NAME): string {
  return [...value.replace(CONTROL, " ").replace(/\s+/g, " ").trim()].slice(0, max).join("").trim();
}
export const cleanLabel = (value: string) => cleanName(value, MAX_LABEL);

/** cyrb53: tells one path from another without holding it. */
function hash(value: string): string {
  let a = 0xdeadbeef;
  let b = 0x41c6ce57;
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    a = Math.imul(a ^ code, 2654435761);
    b = Math.imul(b ^ code, 1597334677);
  }
  a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909);
  b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909);
  return (4294967296 * (2097151 & b) + (a >>> 0)).toString(36);
}

/** A service's address as a snapshot keeps it: no user, query or fragment, and its path only as a mark. */
export function addressOf(url: string): { origin: string; path: string } {
  const { origin, pathname } = new URL(url);
  const path = pathname.replace(/\/+$/, "");
  return { origin, path: path && hash(path) };
}

function readTab(value: unknown): SavedTab {
  const tab = object(value);
  const content = cleanContent(tab.content);
  if (content) return { id: text(tab.id, 64), content };
  const kind = isObject(tab.content) ? (tab.content.kind === "unknown" ? tab.content.was : tab.content.kind) : undefined;
  return { id: text(tab.id, 64), content: { kind: "unknown", was: typeof kind === "string" && KIND.test(kind) ? kind : "unknown" } };
}

function readArea(value: unknown, seen: Set<string>): SavedArea | null {
  if (value === null) return null;
  const area = object(value);
  const tabs = list(area.tabs, MAX_TABS).map(readTab);
  if (!tabs.length) return null;
  for (const { id } of tabs) {
    if (seen.has(id)) throw new Damaged();
    seen.add(id);
  }
  if (!tabs.some((tab) => tab.id === area.active)) throw new Damaged();
  return { open: flag(area.open), tabs, active: area.active as string };
}

function readPanels(value: Raw) {
  const widths = { leftWidth: readSide(value.leftWidth), rightWidth: readSide(value.rightWidth) };
  return {
    leftOpen: flag(value.leftOpen),
    rightOpen: flag(value.rightOpen),
    ...(widths.leftWidth === undefined ? {} : { leftWidth: widths.leftWidth }),
    ...(widths.rightWidth === undefined ? {} : { rightWidth: widths.rightWidth }),
  };
}

function readView(value: unknown): SavedView {
  const view = object(value);
  const seen = new Set<string>();
  const split = readSplit(view.split);
  if (view.focused !== "left" && view.focused !== "right") throw new Damaged();
  return {
    feature: matching(view.feature, FEATURE) as FeatureId,
    project: view.project === null ? null : matching(view.project, PROJECT),
    ...readPanels(view),
    ...(split === undefined ? {} : { split }),
    left: readArea(view.left, seen),
    right: readArea(view.right, seen),
    focused: view.focused,
    ...(view.selected === undefined ? {} : { selected: text(view.selected, 200) }),
  };
}

function readService(value: unknown): SavedService {
  const service = object(value);
  const views = list(service.views, MAX_VIEWS).map(readView);
  if (new Set(views.map((view) => view.feature)).size !== views.length) throw new Damaged();
  return {
    connection: text(service.connection, 100),
    origin: matching(service.origin, ORIGIN),
    path: matching(service.path, HASH),
    name: cleanLabel(text(service.name, 1000)),
    feature: matching(service.feature, FEATURE) as FeatureId,
    projects: Object.fromEntries(Object.entries(object(service.projects)).map(([name, at]) => [matching(name, PROJECT), finite(at)])),
    sessions: Object.fromEntries(Object.entries(object(service.sessions)).map(([id, raw]) => {
      const session = object(raw);
      if (typeof session.name !== "string") throw new Damaged();
      return [text(id, 200), { name: cleanLabel(session.name), at: session.at === null ? null : finite(session.at) }];
    })),
    views,
  };
}

/** A snapshot from what was stored, holding only the fields above, or why it is refused. */
export function readSnapshot(stored: string): ReadResult {
  if (stored.length > MAX_CHARS) return { ok: false, reason: "too-large" };
  let raw: unknown;
  try {
    raw = JSON.parse(stored);
  } catch {
    return { ok: false, reason: "damaged" };
  }
  if (!isObject(raw)) return { ok: false, reason: "damaged" };
  const name = typeof raw.name === "string" ? cleanName(raw.name) : "";
  const refuse = (reason: Refusal): ReadResult => ({ ok: false, reason, ...(name ? { name } : {}) });
  if (typeof raw.version !== "number") return refuse("damaged");
  if (raw.version > SNAPSHOT_VERSION) return refuse("newer");
  if (raw.version < SNAPSHOT_VERSION) return refuse("older");
  try {
    if (!name) throw new Damaged();
    const services = list(raw.services, MAX_SERVICES).map(readService);
    if (!services.length || new Set(services.map((s) => s.connection)).size !== services.length) throw new Damaged();
    const snapshot: Snapshot = {
      version: SNAPSHOT_VERSION,
      id: text(raw.id, 64),
      rev: text(raw.rev, 64),
      name,
      savedAt: finite(raw.savedAt),
      active: text(raw.active, 100),
      panels: readPanels(object(raw.panels)),
      services,
    };
    return { ok: true, snapshot };
  } catch {
    return refuse("damaged");
  }
}

export const tabCount = (snapshot: Snapshot): number =>
  snapshot.services.reduce((sum, s) => sum + s.views.reduce((n, v) => n + (v.left?.tabs.length ?? 0) + (v.right?.tabs.length ?? 0), 0), 0);
