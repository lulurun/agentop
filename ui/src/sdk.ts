import type { TerminalInputApi } from "./terminal/input";
import { TmuxSessionRegistry, type RegisteredSession, type SessionRegistration, type SessionScope } from "./sessionRegistry";
export type { RegisteredSession, SessionRegistration, SessionScope } from "./sessionRegistry";

export type SnapshotState = "ready" | "not_loaded" | "stale" | "disconnected";

export interface Snapshot<T> {
  readonly state: SnapshotState;
  readonly items: readonly T[];
  readonly updatedAt: number | null;
}

export interface HostView {
  readonly id: string;
  readonly name: string;
  readonly alias?: string;
  readonly connected: boolean;
}

export interface SessionRef {
  readonly hostId: string;
  readonly sessionId: string;
}

export interface SessionView extends SessionRef {
  readonly name: string;
  readonly tool: string | null;
  readonly running: boolean;
  readonly writable: boolean;
  readonly project: string | null;
}

export interface PluginExports {}

export interface AgentopClient {
  readonly terminal: TerminalInputApi;
  readonly plugin: PluginExports;
  readonly apiVersion: 1;
  getHosts(): readonly HostView[];
  getSessions(host: string): Snapshot<SessionView>;
  getSession(host: string, name: string, scope?: SessionScope): RegisteredSession | undefined;
  register(entry: SessionRegistration): () => void;
}

export class HostLookupError extends Error {
  readonly candidateIds: readonly string[];

  constructor(readonly selector: string, ids: readonly string[] = []) {
    super(ids.length ? `Ambiguous host "${selector}": ${ids.join(", ")}` : `Unknown host "${selector}"`);
    this.name = "HostLookupError";
    this.candidateIds = Object.freeze([...ids]);
  }
}

export function resolveHost(hosts: readonly HostView[], selector: string): HostView {
  const byId = hosts.find((host) => host.id === selector);
  if (byId) return byId;
  const matches = hosts.filter((host) => host.name === selector || host.alias === selector);
  if (matches.length !== 1) throw new HostLookupError(selector, matches.map((host) => host.id));
  return matches[0];
}

export function createAgentop(
  readHosts: () => readonly HostView[],
  readSessions: (id: string) => Snapshot<SessionView>,
  registry = new TmuxSessionRegistry(),
  terminal: TerminalInputApi = {
    paste: async () => { throw new Error("Terminal input unavailable"); },
    pressKey: async () => { throw new Error("Terminal input unavailable"); },
    sendText: async () => { throw new Error("Terminal input unavailable"); },
  },
  plugin: PluginExports = {},
): AgentopClient {
  return Object.freeze({
    apiVersion: 1,
    terminal,
    plugin,
    getHosts: readHosts,
    register(entry: SessionRegistration) {
      const id = resolveHost(readHosts(), entry.hostId).id;
      const snapshot = readSessions(id);
      if (snapshot.state !== "ready" || !snapshot.items.some((item) => item.sessionId === entry.sessionId)) {
        throw new Error(`Session ${id}/${entry.sessionId} is unavailable`);
      }
      return registry.register({ ...entry, hostId: id });
    },
    getSession(host: string, name: string, scope: SessionScope = {}) {
      const id = resolveHost(readHosts(), host).id;
      return registry.getSession(id, name, scope, readSessions(id));
    },
    getSessions: (host: string) => readSessions(resolveHost(readHosts(), host).id),
  });
}
