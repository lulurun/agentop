import type { SessionRef, SessionView, Snapshot } from "./sdk";

export interface SessionScope {
  readonly where?: string;
  readonly project?: string;
}

export interface SessionRegistration extends SessionRef {
  readonly name: string;
  readonly where: string;
  readonly project?: string;
}

export interface RegisteredSession extends SessionView {
  readonly where: string;
  readonly prefix: string;
}

export class SessionLookupError extends Error {
  constructor(readonly code: "unavailable" | "ambiguous", message: string) {
    super(message);
    this.name = "SessionLookupError";
  }
}

export class TmuxSessionRegistry {
  private entries = new Map<symbol, SessionRegistration>();
  private incarnations = new Map<string, ReadonlyMap<string, unknown>>();

  register(entry: SessionRegistration): () => void {
    if (!entry.hostId || !entry.sessionId || !entry.name || !entry.where) throw new Error("Incomplete session registration");
    const key = Symbol();
    this.entries.set(key, Object.freeze({ hostId: entry.hostId, sessionId: entry.sessionId, name: entry.name, where: entry.where, ...(entry.project === undefined ? {} : { project: entry.project }) }));
    return () => { this.entries.delete(key); };
  }

  reconcile(hostId: string, snapshot: Snapshot<SessionView>, incarnations: ReadonlyMap<string, unknown> = new Map()): void {
    if (snapshot.state !== "ready" && snapshot.state !== "disconnected") return;
    const live = new Set(snapshot.items.map((item) => item.sessionId));
    const previous = this.incarnations.get(hostId);
    for (const [key, entry] of this.entries) {
      if (entry.hostId === hostId && (snapshot.state === "disconnected" || !live.has(entry.sessionId)
        || (previous?.has(entry.sessionId) && previous.get(entry.sessionId) !== incarnations.get(entry.sessionId)))) this.entries.delete(key);
    }
    if (snapshot.state === "disconnected") this.incarnations.delete(hostId);
    else this.incarnations.set(hostId, incarnations);
  }

  getSession(hostId: string, name: string, scope: SessionScope, snapshot: Snapshot<SessionView>): RegisteredSession | undefined {
    if (snapshot.state !== "ready") throw new SessionLookupError("unavailable", `Session data for ${hostId} is ${snapshot.state}`);
    const where = scope.where ?? "Sessions";
    const matches = new Map<string, RegisteredSession>();
    for (const entry of this.entries.values()) {
      if (entry.hostId !== hostId || entry.name !== name || entry.where !== where || entry.project !== scope.project) continue;
      const live = snapshot.items.find((item) => item.sessionId === entry.sessionId);
      if (!live) continue;
      matches.set(entry.sessionId, Object.freeze({ ...live, name: entry.name, where,
        prefix: JSON.stringify([where, entry.project ?? null]), project: entry.project ?? null }));
    }
    if (matches.size > 1) throw new SessionLookupError("ambiguous", `Ambiguous session "${name}" in ${where}${scope.project ? `/${scope.project}` : ""}`);
    return matches.values().next().value;
  }
}
