import { isMouseReport } from "./mouse";
import type { ServiceClient } from "../api/client";
import { drop, forgetWhere, hold, trim } from "./pool";

function randomId() { return crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join(""); }
type Control = Record<string, unknown>;
type Listener = { onopen?: () => void; onmessage?: (event: MessageEvent) => void; onclose?: (event: CloseEvent) => void };
const pools = new Map<ServiceClient, Map<string, SharedTerminal>>();
/** How long output nobody sees keeps flowing before the service is told to pause it, so a quick switch back costs nothing. */
export const PAUSE_DELAY_MS = 500;
let pageShown = typeof document === "undefined" || document.visibilityState !== "hidden";
if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    pageShown = document.visibilityState !== "hidden";
    for (const pool of pools.values()) for (const connection of pool.values()) connection.updateFlow();
  });
}
const retained = new Set<ServiceClient>();
const incarnations = new WeakMap<ServiceClient, ReadonlyMap<string, unknown>>();
const drafts = new WeakMap<ServiceClient, Set<string>>();
const copyModes = new WeakMap<ServiceClient, Set<string>>();
const pastedDrafts = new WeakMap<ServiceClient, Set<string>>();
function draftSet(map: WeakMap<ServiceClient, Set<string>>, client: ServiceClient) {
  let set = map.get(client);
  if (!set) map.set(client, set = new Set());
  return set;
}

export function retainTerminals(client: ServiceClient, retain: boolean) {
  if (retain) retained.add(client);
  else {
    retained.delete(client);
    for (const connection of pools.get(client)?.values() ?? []) if (!connection.listeners.size && !connection.keepAfterInput) connection.dispose();
  }
}

export function reconcileTerminals(client: ServiceClient, ids: ReadonlySet<string>, versions?: ReadonlyMap<string, unknown>) {
  const previous = incarnations.get(client);
  const gone = (id: string) => !ids.has(id) || !!(versions && previous?.has(id) && versions.get(id) !== previous.get(id));
  for (const connection of pools.get(client)?.values() ?? []) if (gone(connection.session)) connection.dispose();
  forgetWhere((terminal) => terminal.client === client && gone(terminal.session));
  if (versions) incarnations.set(client, versions);
  if (!ids.size) incarnations.delete(client);
  for (const map of [drafts, pastedDrafts, copyModes]) for (const id of map.get(client) ?? []) if (!ids.has(id)) map.get(client)!.delete(id);
}

/** The client is signed out or gone: nothing of it stays open, nor opens later. */
export function closeTerminals(client: ServiceClient) {
  closed.add(client);
  for (const connection of pools.get(client)?.values() ?? []) connection.dispose();
  forgetWhere((terminal) => terminal.client === client);
}
const closed = new WeakSet<ServiceClient>();

export function terminalGuard(client: ServiceClient, session: string, guard: () => string | undefined): () => void {
  const key = {};
  let bySession = guards.get(client);
  if (!bySession) guards.set(client, bySession = new Map());
  let entries = bySession.get(session);
  if (!entries) bySession.set(session, entries = new Map());
  entries.set(key, guard);
  return () => { entries!.delete(key); if (!entries!.size) bySession!.delete(session); };
}
const guards = new WeakMap<ServiceClient, Map<string, Map<object, () => string | undefined>>>();

export class InputError extends Error {
  constructor(readonly outcome: "rejected" | "unknown", message: string) { super(message); this.name = "InputError"; }
}

export class TerminalLease implements Listener {
  onopen?: () => void;
  onmessage?: (event: MessageEvent) => void;
  onclose?: (event: CloseEvent) => void;
  /** Output stops being live when paused, and is live again once what predates a resume has passed. */
  onlive?: (live: boolean) => void;
  watching = false;
  constructor(readonly connection: SharedTerminal) { connection.listeners.add(this); }
  get readyState() { return this.connection.socket.readyState; }
  send(data: string | Uint8Array<ArrayBuffer>) { return this.connection.manual(data); }
  /** Whether its output is on screen. */
  watch(on: boolean) {
    this.watching = on;
    this.connection.updateFlow();
  }
  close() {
    if (!this.connection.listeners.delete(this)) return;
    this.connection.release();
    this.connection.updateFlow();
  }
}

export class SharedTerminal {
  readonly listeners = new Set<TerminalLease>();
  readonly socket: WebSocket;
  private pending = new Map<string, { resolve: () => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  private tail: Promise<unknown> = Promise.resolve();
  private ready: Promise<void>;
  private markReady?: () => void;
  busy = false;
  keepAfterInput = false;
  private ended = false;
  private inputs = 0;
  private drew = false;
  private outputProtocol = false;
  /** A pause has been sent and no resume since. */
  private paused = false;
  private pauseTimer: ReturnType<typeof setTimeout> | undefined;
  private resumes = 0;
  private catchingUp: string | undefined;

  constructor(readonly client: ServiceClient, readonly session: string, readonly readonly: boolean, url: string) {
    this.socket = new WebSocket(url);
    this.socket.binaryType = "arraybuffer";
    this.ready = new Promise<void>((resolve, reject) => {
      this.markReady = resolve;
      this.socket.onopen = () => { for (const listener of this.listeners) listener.onopen?.(); };
      this.socket.onclose = (event) => {
        reject(new InputError("rejected", "Terminal disconnected"));
        this.ended = true;
        clearTimeout(this.pauseTimer);
        drop(this);
        this.remove();
        for (const entry of this.pending.values()) { clearTimeout(entry.timer); entry.reject(new InputError("unknown", "Terminal input acknowledgement lost")); }
        this.pending.clear();
        for (const listener of this.listeners) listener.onclose?.(event);
      };
    });
    void this.ready.catch(() => {});
    this.socket.onmessage = (event: MessageEvent) => {
      if (typeof event.data === "string") {
        let control: Control;
        try { control = JSON.parse(event.data); } catch { return; }
        if (control.type === "ready" && control.input_protocol === 1) this.markReady?.();
        if (control.type === "ready" && control.output_protocol === 1) {
          this.outputProtocol = true;
          this.updateFlow();
        }
        if (control.type === "caught-up") {
          if (this.catchingUp !== undefined && control.id === this.catchingUp) {
            this.catchingUp = undefined;
            for (const listener of this.listeners) listener.onlive?.(true);
          }
          return;
        }
        if (control.type === "input-ack" && typeof control.id === "string") {
          const entry = this.pending.get(control.id);
          if (entry) {
            this.pending.delete(control.id); clearTimeout(entry.timer);
            if (control.status === "accepted") entry.resolve();
            else entry.reject(new InputError(control.status === "rejected" ? "rejected" : "unknown", String(control.reason ?? "Input not confirmed")));
          }
          return;
        }
      } else this.drew = true;
      for (const listener of this.listeners) listener.onmessage?.(event);
    };
  }

  /** No input of the SDK's is waiting or on its way. */
  get idle() { return !this.inputs && !this.pending.size; }

  /** It drew a screen that nothing now shows, so a new xterm would get no modes from it. */
  get undisplayed() { return this.drew && !this.listeners.size && this.idle; }

  /**
   * Output nobody sees is paused at the service, which then reads it only slowly, so tmux discards it
   * and redraws once read again: hidden terminals cost a bounded trickle, however long they stay hidden.
   */
  updateFlow() {
    if (this.ended || this.socket.readyState !== WebSocket.OPEN) return;
    if (this.watched) {
      clearTimeout(this.pauseTimer);
      this.pauseTimer = undefined;
      if (!this.paused) return;
      this.paused = false;
      this.catchingUp = String(++this.resumes);
      this.socket.send(JSON.stringify({ type: "resume", id: this.catchingUp }));
    } else if (this.outputProtocol && !this.paused && this.pauseTimer === undefined) {
      this.pauseTimer = setTimeout(() => {
        this.pauseTimer = undefined;
        if (this.ended || this.socket.readyState !== WebSocket.OPEN || this.watched) return;
        this.paused = true;
        this.catchingUp = undefined;
        this.socket.send(JSON.stringify({ type: "pause" }));
        for (const listener of this.listeners) listener.onlive?.(false);
      }, PAUSE_DELAY_MS);
    }
  }

  private get watched() { return pageShown && [...this.listeners].some((listener) => listener.watching); }

  /** Not paused, and nothing that predates a resume is still on its way. */
  get live() { return !this.paused && this.catchingUp === undefined; }

  evictable() { return !this.listeners.size && this.idle; }
  evict() { this.dispose(); }

  release() {
    if (this.listeners.size || this.ended) return;
    if (retained.has(this.client) || this.inputs || this.keepAfterInput) hold(this);
    else this.dispose();
  }

  attach(): TerminalLease {
    drop(this);
    const lease = new TerminalLease(this);
    if (this.socket.readyState === WebSocket.OPEN) queueMicrotask(() => {
      if (!this.listeners.has(lease)) return;
      lease.onopen?.();
      if (lease.onmessage) this.socket.send(JSON.stringify({ type: "refresh" }));
    });
    return lease;
  }

  manual(data: string | Uint8Array<ArrayBuffer>): boolean {
    if (this.socket.readyState !== WebSocket.OPEN || (this.busy && typeof data !== "string")) return false;
    if (typeof data !== "string") {
      const text = new TextDecoder().decode(data);
      const reply = /^(?:\x1b\[[?>]?[0-9;]*[cRn]|\x1b\][0-9]+;[^\x07]*(?:\x07|\x1b\\))$/.test(text);
      const copy = draftSet(copyModes, this.client);
      if (reply) {
        this.socket.send(data);
        return true;
      }
      if (isMouseReport(text)) {
        const buttons = [...text.matchAll(/\x1b\[<?(\d+);\d+;\d+[mM]/g)].map((match) => Number(match[1]));
        buttons.push(...[...text.matchAll(/\x1b\[M([\s\S])/g)].map((match) => match[1].charCodeAt(0) - 32));
        if (buttons.some((button) => (button & 64) || (button & 32))) copy.add(this.session);
      } else if (copy.has(this.session) && ["\r", "\x1b", "q", "\x03"].includes(text)) {
        copy.delete(this.session);
      } else {
        const known = draftSet(drafts, this.client);
        if (text.endsWith("\r") || text === "\x03") { known.delete(this.session); draftSet(pastedDrafts, this.client).delete(this.session); }
        else known.add(this.session);
      }
    }
    this.socket.send(data);
    return true;
  }

  private guard(assertCurrent: () => void, raw = false) {
    assertCurrent();
    if (copyModes.get(this.client)?.has(this.session)) throw new InputError("rejected", "Terminal may be in copy mode after UI scrolling or selection");
    if (this.readonly || drafts.get(this.client)?.has(this.session) || (!raw && pastedDrafts.get(this.client)?.has(this.session))) throw new InputError("rejected", this.readonly ? "Session is read-only" : "Terminal has a known draft");
    for (const guard of guards.get(this.client)?.get(this.session)?.values() ?? []) {
      const reason = guard();
      if (reason) throw new InputError("rejected", reason);
    }
  }

  private write(data: string): Promise<void> {
    if (this.ended || this.socket.readyState !== WebSocket.OPEN) throw new InputError("rejected", "Terminal is disconnected");
    const id = randomId();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new InputError("unknown", "Terminal input acknowledgement timed out")); }, 10_000);
      this.pending.set(id, { resolve, reject, timer });
      try { this.socket.send(JSON.stringify({ type: "input", id, data })); }
      catch { clearTimeout(timer); this.pending.delete(id); reject(new InputError("unknown", "Terminal input was not confirmed")); }
    });
  }

  input(text: string, submit: boolean, settleMs: number, assertCurrent: () => void, signal?: AbortSignal, raw = false): Promise<void> {
    const run = async () => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        await Promise.race([this.ready, new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new InputError("rejected", "Terminal input protocol is not ready")), 10_000);
        })]);
      } finally { clearTimeout(timer); }
      if (signal?.aborted) throw new InputError("rejected", "Request cancelled");
      this.guard(assertCurrent, raw);
      this.busy = true;
      this.keepAfterInput = true;
      let pasted = false;
      try {
        await this.write(raw ? text : `\x1b[200~${text}\x1b[201~`);
        pasted = true;
        if (submit) {
          if (settleMs) await new Promise((resolve) => setTimeout(resolve, settleMs));
          if (signal?.aborted) throw new InputError("unknown", "Request cancelled after paste");
          this.guard(assertCurrent, raw);
          await this.write("\r");
        }
        if (!submit && !raw) draftSet(pastedDrafts, this.client).add(this.session);
        if (raw && text === "\r") draftSet(pastedDrafts, this.client).delete(this.session);
      } catch (error) {
        if (pasted || (error instanceof InputError && error.outcome === "unknown")) draftSet(drafts, this.client).add(this.session);
        if (pasted) throw new InputError("unknown", error instanceof Error ? error.message : "Input not confirmed");
        throw error;
      } finally { this.busy = false; }
    };
    this.inputs++;
    const result = this.tail.then(run).finally(() => {
      this.inputs--;
      if (!this.listeners.size && !this.ended) hold(this);
      else trim();
    });
    this.tail = result.catch(() => {});
    return result;
  }

  private remove() {
    const pool = pools.get(this.client);
    const key = `${this.readonly}/${this.session}`;
    if (pool?.get(key) === this) pool.delete(key);
    if (!pool?.size) pools.delete(this.client);
  }
  dispose() { this.ended = true; clearTimeout(this.pauseTimer); drop(this); this.remove(); this.socket.close(); }
}

const openings = new WeakMap<ServiceClient, Map<string, Promise<SharedTerminal>>>();
export async function connectTerminal(client: ServiceClient, session: string, cols = 80, rows = 24, readonly = false): Promise<SharedTerminal> {
  const key = `${readonly}/${session}`;
  const existing = pools.get(client)?.get(key);
  if (existing) return existing;
  let pending = openings.get(client);
  if (!pending) openings.set(client, pending = new Map());
  const current = pending.get(key);
  if (current) return current;
  const opening = (async () => {
    const url = new URL(await client.terminalUrl(session, cols, rows, readonly, AbortSignal.timeout(10_000)));
    if (closed.has(client)) throw new InputError("rejected", "Terminal disconnected");
    const connection = new SharedTerminal(client, session, readonly, url.href);
    let pool = pools.get(client);
    if (!pool) pools.set(client, pool = new Map());
    pool.set(key, connection);
    return connection;
  })();
  pending.set(key, opening);
  try { return await opening; } finally { pending.delete(key); }
}

/** For an xterm to show: a socket already drawing with none attached is opened again instead. */
export async function displayTerminal(client: ServiceClient, session: string, cols: number, rows: number, readonly: boolean): Promise<SharedTerminal> {
  const connection = await connectTerminal(client, session, cols, rows, readonly);
  // `refresh` repaints but never resends the mouse, paste and screen modes tmux set on attach.
  if (!connection.undisplayed) return connection;
  connection.dispose();
  return connectTerminal(client, session, cols, rows, readonly);
}
