/** A project's activity: the answers of the service, how pages join, and the ways into the list. */
import { useApp, type ViewOwner } from "../../store";
import type { TabContent } from "../../tabs";
import { FEATURE, PLUGIN_ID } from "./state";

/** A record a step names, as it is now. */
export interface ActivityRecord {
  label: string;
  state: string;
  title?: string;
  tool?: string | null;
  plan?: string;
  /** A file of the project that can be opened. */
  path?: string;
  commit?: string;
  gone?: boolean;
}

export interface Step {
  id: string;
  at: number | null;
  clock_back: boolean;
  text: string;
  by: string | null;
  decision: boolean;
  trouble: boolean;
  about: string | null;
  why: string | null;
  why_missing: string | null;
  result: string | null;
  story: string | null;
  links: string[];
}

export interface ActivityPage {
  about: string[];
  items: Step[];
  older: string | null;
  looked_back_to: number | null;
  records: Record<string, ActivityRecord>;
}

export type Show = "main" | "decisions" | "trouble" | "all";
export const SHOWS: { value: Show; label: string }[] = [
  { value: "main", label: "Main steps" },
  { value: "decisions", label: "Decisions" },
  { value: "trouble", label: "Trouble and recovery" },
  { value: "all", label: "Everything" },
];

export interface Filter {
  show: Show;
  /** An action, Worker or question ID; empty for all. */
  about: string;
}

/** The query for an ID as typed, or null for what is none: `m1a2`, `P1/M1A2`, `W3`, `Q4`. */
export function aboutQuery(about: string): Record<string, string> | null {
  const id = about.trim().toUpperCase();
  if (!id) return {};
  if (/^(P[1-9]\d*\/)?M[1-9]\d*A[1-9]\d*$/.test(id)) return { action: id };
  if (/^W[1-9]\d*$/.test(id)) return { worker: id };
  return /^Q[1-9]\d*$/.test(id) ? { question: id } : null;
}

export function activityPath(project: string, filter: Filter, before?: string): string {
  const query = new URLSearchParams({ show: filter.show, ...aboutQuery(filter.about), ...(before ? { before } : {}) });
  return `/projects/${encodeURIComponent(project)}/activity?${query}`;
}

/** The newest page put on what is shown: older pages stay where the two meet, else it starts anew. */
export function withNewest(shown: ActivityPage | null, newest: ActivityPage): ActivityPage {
  const known = new Map(shown?.items.map((s, i) => [s.id, i]));
  const meets = newest.items.findIndex((s) => known.has(s.id));
  if (!shown || meets < 0) return newest;
  const rest = shown.items.slice(known.get(newest.items[meets].id)! + newest.items.length - meets);
  const kept = rest.length > 0;
  return {
    ...newest, items: [...newest.items, ...rest], records: { ...shown.records, ...newest.records },
    older: kept ? shown.older : newest.older, looked_back_to: kept ? shown.looked_back_to : newest.looked_back_to,
  };
}

export function withOlder(shown: ActivityPage, older: ActivityPage): ActivityPage {
  const known = new Set(shown.items.map((s) => s.id));
  return { ...older, items: [...shown.items, ...older.items.filter((s) => !known.has(s.id))], records: { ...shown.records, ...older.records } };
}

/** What the last list held, so that coming back to its tab finds the same place. */
interface Kept {
  key: string;
  filter: Filter;
  page: ActivityPage | null;
  scroll: number;
}
let last: Kept | null = null;
export const kept = (key: string): Kept | null => (last?.key === key ? last : null);
export const keep = (state: Kept) => { last = state; };

/** Open the list beside Paxton, in the project's own tabs. */
export function openActivity(connection: string, project: string): void {
  const app = useApp.getState;
  const owner: ViewOwner = { connection, feature: FEATURE, project };
  const content: TabContent = { kind: "plugin", plugin: PLUGIN_ID, view: "activity", key: project };
  app().openTabIn(owner, content, "right", "tab");
  app().focusAreaIn(owner, "right");
  // On a narrow screen the left panel covers the list.
  if (window.innerWidth < 900 && app().leftOpen) app().toggleLeft();
}
