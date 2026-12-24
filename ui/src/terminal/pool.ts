/**
 * The page's one budget for live terminals: xterms with their sockets, shown or kept, and sockets
 * left open with no xterm. Over it, the least recently shown that nothing is using goes first.
 */
import { createContext } from "react";
import type { ServiceClient } from "../api/client";

export const MAX_TERMINALS = 8;

export interface Held {
  evictable(): boolean;
  evict(): void;
}

/** An xterm kept by the pool, bound to a view or parked until one asks for its session again. */
export interface PooledTerminal extends Held {
  readonly client: ServiceClient;
  readonly session: string;
  readonly readOnly: boolean;
  /** The settings it was built with. */
  readonly variant: string;
  readonly bound: boolean;
  /** The tabs that have shown it; it goes once all of them are closed. */
  readonly tags: Set<string>;
  /** Goes now if parked, else when its view lets it go. */
  forget(): void;
}

/** The tab a terminal is drawn in. */
export const TerminalTab = createContext<string | undefined>(undefined);

export const tabTag = (connection: string, view: string, tab: string) => `${connection}\n${view}\n${tab}`;

/** Least recently shown first. */
const held = new Set<Held>();
const terminals = new Set<PooledTerminal>();
let trimming = false;

export function trim(): void {
  if (trimming) return;
  trimming = true;
  for (const entry of [...held]) {
    if (held.size <= MAX_TERMINALS) break;
    if (held.has(entry) && entry.evictable()) entry.evict();
  }
  trimming = false;
}

/** Count it, as the most recently shown. */
export function hold(entry: Held): void {
  held.delete(entry);
  held.add(entry);
  trim();
}

export function drop(entry: Held): void {
  held.delete(entry);
}

/** Known from now on; it is counted once shown, so it can't be evicted before it is. */
export function register(terminal: PooledTerminal): void {
  terminals.add(terminal);
}

export function unregister(terminal: PooledTerminal): void {
  terminals.delete(terminal);
  held.delete(terminal);
}

/** The parked terminal to show again, if there is one. */
export function takeParked(client: ServiceClient, session: string, readOnly: boolean, variant: string): PooledTerminal | undefined {
  const same = [...terminals].filter((t) => !t.bound && t.client === client && t.session === session && t.readOnly === readOnly);
  const found = same.reverse().find((t) => t.variant === variant);
  // One built with other settings would hold the socket, and a new xterm on it gets none of tmux's modes.
  if (!found) same.forEach((t) => t.forget());
  return found;
}

export function forgetWhere(matches: (terminal: PooledTerminal) => boolean): void {
  for (const terminal of [...terminals]) if (matches(terminal)) terminal.forget();
}

export function forgetTabs(tags: readonly string[]): void {
  if (!tags.length) return;
  for (const terminal of [...terminals]) {
    let closed = false;
    for (const tag of tags) closed = terminal.tags.delete(tag) || closed;
    if (closed && !terminal.tags.size) terminal.forget();
  }
}

export function poolCounts(): { held: number; terminals: number; bound: number } {
  return { held: held.size, terminals: terminals.size, bound: [...terminals].filter((t) => t.bound).length };
}

if (typeof window !== "undefined") window.addEventListener("pagehide", () => forgetWhere((t) => !t.bound));
