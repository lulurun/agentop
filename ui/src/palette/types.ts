import type { Session } from "../api/client";
import type { FeatureId } from "../features";
import type { Area, TabContent } from "../tabs";

/** Where a choice leads: a feature of a service, one of its projects, and a tab there. */
export interface Destination {
  connection: string;
  /** Left as it is there when not given. */
  feature?: FeatureId;
  /** The project to show, null for none; left as it is when not given. */
  project?: string | null;
  content?: TabContent;
  area?: Area;
  /** Goes the last part itself, once its service and feature show, by the code its button runs. */
  enter?(): unknown;
}

/** One thing to find in the command palette. Exactly one of `to`, `find` and `act` says what choosing it does. */
export interface PaletteItem {
  /** What it stands for, by ID and never by name: unique among the items of its plugin and service. */
  id: string;
  /** In a word or two, such as Session or Relay project: it tells two of the same name apart. */
  kind: string;
  name: string;
  /** The project it is in, as the person knows it. */
  project?: string;
  state?: string;
  /** More to find it by, not shown. */
  keywords?: string;
  /** Changes when the ID comes to mean something else: a choice made before that is refused. */
  stamp?: string;
  /** Why it can't be chosen now. It then only shows. */
  off?: string;
  /** Asked first, with the words its button asks with. */
  ask?: { text: string; yes: string; no: string };
  to?: Destination;
  /** Look it up first, while the palette waits: where to go, why it can't be, or nothing when the list has only grown. */
  find?(signal: AbortSignal): Promise<Destination | string | void>;
  /** Do it on the service shown, by the code its button runs. */
  act?(): unknown;
}

/** A project of a plugin's feature. Its sessions open in it. */
export interface PaletteProject extends PaletteItem {
  projectName: string;
}

/** What a plugin's entries are made from, for one service. */
export interface PaletteService {
  connection: string;
  sessions: Record<string, Session>;
  /** The service the app shows now. */
  current: boolean;
  /** Connected or reconnecting. Otherwise its entries only show, with the reason. */
  linked: boolean;
  /** Projects of the plugin's own the person has had looked up. The plugin may know of others, and these may be among them. */
  projects: readonly string[];
}

/**
 * A plugin's part of the command palette. Both functions read only what the app already has: opening the palette and
 * typing in it ask a service nothing. What needs asking goes in an item's `find`, which runs when it is chosen.
 */
export interface PaletteSource {
  items(service: PaletteService): (PaletteItem | PaletteProject)[];
  /** Listen for changes of what `items` reads, besides the store's. Returns a function that stops listening. */
  subscribe?(changed: () => void): () => void;
}
