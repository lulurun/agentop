import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "./api/client";
import type { Connection } from "./connections";
import { platform } from "./platform";
import { HostLookupError } from "./sdk";
import { activeClient, agentop, currentFeature, useApp } from "./store";

vi.mock("./plugins/registry", () => ({ UI_PLUGINS: {}, pluginsFor: () => [] }));

class EventSocket {
  onopen?: () => void;
  onclose?: (event: { code: number }) => void;
  onmessage?: (event: { data: string }) => void;

  constructor(readonly url: string) {}

  close = vi.fn((code = 1006) => this.onclose?.({ code }));

  message(event: object) {
    this.onmessage?.({ data: JSON.stringify(event) });
  }

  snapshot(...sessions: Session[]) {
    this.message({ type: "snapshot", sessions });
  }
}

const app = useApp.getState;
const settle = () => vi.advanceTimersByTimeAsync(0);
const flushEvents = () => vi.advanceTimersByTimeAsync(30);
const socket = (id: string) => sockets.filter((ws) => new URL(ws.url).hostname === id).at(-1)!;

function session(name: string, fields: Partial<Session> = {}): Session {
  return {
    id: "same", display_name: name, tool: "codex", project: "default", status: "running",
    managed: true, attachable: true, readonly: false, created_at: 42, description: "private description",
    cwd: "/private/path", bridge_url: "https://private/attachment", session_id: "private transcript",
    ...fields,
  } as Session;
}

function connection(id: string, fields: Partial<Connection> = {}): Connection {
  return {
    id, label: id, url: `https://${id}/service`, token: `private bearer ${id}`, clientId: `client-${id}`,
    expiresAt: Date.now() + 3_600_000, issuedAt: Date.now(), ttl: 3600,
    ...fields,
  };
}

const sockets: EventSocket[] = [];
const openSocket = vi.fn(function (url: string) {
  const ws = new EventSocket(url);
  sockets.push(ws);
  return ws;
});
let holdTicket: ((id: string) => Promise<void>) | undefined;
const ticketAuth = new Map<string, string | null>();
const request = vi.fn(async (input: string, options?: RequestInit) => {
  const url = new URL(input);
  const id = url.hostname;
  switch (url.pathname.split("/api/v2")[1]) {
    case "/health": return Response.json({ status: "ok" });
    case "/service": return Response.json({ name: `Service ${id}` });
    case "/tickets":
      await holdTicket?.(id);
      ticketAuth.set(id, new Headers(options?.headers).get("Authorization"));
      return Response.json({ ticket: `private ticket ${id}` });
    case "/plugins": return Response.json([]);
    case "/history": return Response.json({ items: [], max_active: 20, window_seconds: 3600 });
    case "/projects/default/layout": return new Response(null, { status: 204 });
    case "/auth/renew": return Response.json({ token: "renewed", client_id: `client-${id}`, expires_in: 3600, ttl: 3600 });
    default:
      if (options?.method === "DELETE") return new Response(null, { status: 204 });
      throw new Error(`Unmocked request ${input}`);
  }
});

async function start(...connections: Connection[]) {
  vi.spyOn(platform, "loadConnections").mockResolvedValue(connections);
  vi.spyOn(platform, "defaultConnection").mockResolvedValue(null);
  vi.spyOn(platform, "loadActiveId").mockReturnValue(connections[0].id);
  vi.spyOn(platform, "saveConnections").mockImplementation(() => {});
  await app().init();
  await settle();
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("WebSocket", openSocket);
});

afterEach(() => {
  for (const { id } of [...app().connections].reverse()) app().removeConnection(id);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  request.mockClear();
  openSocket.mockClear();
  sockets.length = 0;
  ticketAuth.clear();
  holdTicket = undefined;
});

describe("UI-backed agentop v1", () => {
  it("reads immutable sanitized UI data without connection, network, refresh or storage effects", async () => {
    await start(connection("a", { alias: "  Studio  " }), connection("saved", { token: "", serviceToken: "private service token" }));
    expect(sockets).toHaveLength(1);
    expect(agentop.getSessions("a")).toEqual({ state: "not_loaded", items: [], updatedAt: null });
    socket("a").onopen?.();
    await settle();
    socket("a").snapshot(
      session("Builder"),
      session("Watcher", { id: "watched", readonly: true, project: "another-project" }),
      session("No terminal", { id: "notmux", attachable: false }),
      session("Unmanaged", { id: "outside", managed: false, ai_title: "Private external conversation" }),
    );
    await flushEvents();

    const counts = [request.mock.calls.length, openSocket.mock.calls.length, vi.getTimerCount()];
    const load = vi.mocked(platform.loadConnections).mock.calls.length;
    const refresh = vi.spyOn(app(), "retry");
    const history = vi.spyOn(app(), "loadHistory");
    const listener = vi.fn();
    const unsubscribe = useApp.subscribe(listener);
    try {
      expect(agentop.apiVersion).toBe(1);
      expect(Object.keys(agentop).sort()).toEqual(["apiVersion", "getHosts", "getSession", "getSessions", "plugin", "register", "terminal"]);
      expect(currentFeature(app())).toBe("sessions");
      expect(app().plugins).toEqual([]);
      expect(app().pluginsLoaded).toBe(true);
      const hosts = agentop.getHosts();
      expect(hosts).toEqual([
        { id: "a", name: "Service a", alias: "Studio", connected: true },
        { id: "saved", name: "saved", connected: false },
      ]);
      expect(Object.isFrozen(hosts) && hosts.every(Object.isFrozen)).toBe(true);
      const snapshot = agentop.getSessions("Studio");
      expect(snapshot).toEqual(agentop.getSessions("Service a"));
      expect(snapshot).toEqual(agentop.getSessions("a"));
      expect(snapshot).toMatchObject({ state: "ready", updatedAt: Date.now() });
      expect(snapshot.items).toEqual([
        { hostId: "a", sessionId: "same", name: "Builder", tool: "codex", running: true, writable: true, project: "default" },
        { hostId: "a", sessionId: "watched", name: "Watcher", tool: "codex", running: true, writable: false, project: "another-project" },
      ]);
      expect(Object.isFrozen(snapshot) && Object.isFrozen(snapshot.items) && snapshot.items.every(Object.isFrozen)).toBe(true);
      expect(() => Object.assign(snapshot.items[0], { name: "changed" })).toThrow(TypeError);
      expect(app().sessions.same.display_name).toBe("Builder");
      expect(agentop.getSessions("saved")).toEqual({ state: "disconnected", items: [], updatedAt: null });
      expect(() => agentop.getSessions("studio")).toThrow(HostLookupError);
      expect(() => agentop.getSessions("https://saved/service")).toThrow(HostLookupError);
      expect([request.mock.calls.length, openSocket.mock.calls.length, vi.getTimerCount()]).toEqual(counts);
      expect(platform.loadConnections).toHaveBeenCalledTimes(load);
      expect(refresh).not.toHaveBeenCalled();
      expect(history).not.toHaveBeenCalled();
      expect(listener).not.toHaveBeenCalled();
    } finally {
      unsubscribe();
    }
  });

  it("looks up registered names by scope and removes closed, renamed and replaced sessions", async () => {
    await start(connection("a", { alias: "Desk" }));
    socket("a").onopen?.();
    socket("a").snapshot(session("Builder"), session("Builder", { id: "project-worker", project: "xyz" }));
    await flushEvents();
    expect(agentop.getSession("Desk", "Builder")).toMatchObject({ sessionId: "same", where: "Sessions", project: null });
    expect(agentop.getSession("Desk", "Builder", { where: "Sessions" })).toEqual(agentop.getSession("Desk", "Builder"));
    expect(agentop.getSession("Desk", "Builder", { where: "Projects", project: "xyz" })).toBeUndefined();
    const unregister = agentop.register({ hostId: "a", sessionId: "project-worker", name: "Builder", where: "Projects", project: "xyz" });
    expect(agentop.getSession("a", "Builder", { where: "Projects", project: "xyz" })).toMatchObject({ sessionId: "project-worker" });
    const counts = [request.mock.calls.length, openSocket.mock.calls.length];
    agentop.getSession("Desk", "Builder");
    agentop.getSession("Desk", "Builder", { where: "Projects", project: "xyz" });
    expect([request.mock.calls.length, openSocket.mock.calls.length]).toEqual(counts);

    socket("a").message({ type: "session.removed", id: "project-worker" });
    await flushEvents();
    expect(agentop.getSession("a", "Builder", { where: "Projects", project: "xyz" })).toBeUndefined();
    socket("a").message({ type: "session.upserted", session: session("Replacement", { id: "project-worker", project: "xyz", created_at: 99 }) });
    await flushEvents();
    expect(agentop.getSession("a", "Builder", { where: "Projects", project: "xyz" })).toBeUndefined();
    unregister();

    socket("a").message({ type: "session.upserted", session: session("Renamed") });
    await flushEvents();
    expect(agentop.getSession("a", "Builder")).toBeUndefined();
    expect(agentop.getSession("a", "Renamed")).toMatchObject({ sessionId: "same" });
    agentop.register({ hostId: "a", sessionId: "same", name: "Old role", where: "Custom" });
    socket("a").snapshot(session("Reused ID", { created_at: 100 }));
    await flushEvents();
    expect(agentop.getSession("a", "Old role", { where: "Custom" })).toBeUndefined();
    socket("a").close();
    expect(() => agentop.getSession("a", "Reused ID")).toThrow("stale");
    await app().signOut();
    expect(() => agentop.getSession("a", "Reused ID")).toThrow("disconnected");
  });

  it("lets a slow host finish in the background and keeps duplicate IDs scoped through switching and rename", async () => {
    let release!: () => void;
    holdTicket = (id) => id === "a" ? new Promise((resolve) => { release = resolve; }) : Promise.resolve();
    await start(connection("a", { alias: "Source" }), connection("b", { alias: "Target" }));
    expect(sockets).toHaveLength(0);
    const sourceClient = activeClient(app());
    app().switchTo("b");
    await settle();
    socket("b").onopen?.();
    socket("b").snapshot(session("On B"));
    await flushEvents();

    release();
    await settle();
    socket("a").onopen?.();
    socket("a").snapshot(session("On A"));
    await flushEvents();
    expect(app().activeId).toBe("b");
    expect(app().sessions.same.display_name).toBe("On B");
    const source = agentop.getSessions("Source").items[0];
    const destination = agentop.getSessions("Target").items[0];
    expect(() => app().pinRequest(source, destination, activeClient(app()))).toThrow("Source client");
    const context = app().pinRequest(source, destination, sourceClient);

    app().switchTo("a");
    expect(app().sessions.same.display_name).toBe("On A");
    app().updateConnection("b", { alias: "Renamed" });
    app().updateConnection("a", { alias: "Target" });
    expect(agentop.getSessions("Target").items[0].hostId).toBe("a");
    expect(context.source).toEqual({ hostId: "a", sessionId: "same" });
    expect(context.destination).toEqual({ hostId: "b", sessionId: "same" });
    expect(() => context.assertCurrent()).not.toThrow();
    app().updateConnection("a", { alias: "Renamed" });
    expect(() => agentop.getSessions("Renamed")).toThrow(expect.objectContaining({ candidateIds: ["a", "b"] }));
    app().updateConnection("b", { alias: "a" });
    expect(agentop.getSessions("a").items[0].hostId).toBe("a");

    socket("b").message({ type: "session.upserted", session: session("B updated offscreen") });
    await flushEvents();
    expect(agentop.getSessions("b").items[0].name).toBe("B updated offscreen");
    expect(app().sessions.same.display_name).toBe("On A");
    app().switchTo("b");
    expect(app().sessions.same.display_name).toBe("B updated offscreen");
    expect(openSocket).toHaveBeenCalledTimes(2);
  });

  it("retains a stale view during interrupted synchronization and drops it when signed out", async () => {
    await start(connection("a"), connection("b"));
    const old = socket("a");
    const sourceClient = activeClient(app());
    old.onopen?.();
    old.snapshot(session("Cached"));
    await flushEvents();
    const ready = agentop.getSessions("a");
    app().switchTo("b");
    await settle();
    socket("b").onopen?.();
    socket("b").snapshot();
    await flushEvents();
    expect(agentop.getSessions("b")).toMatchObject({ state: "ready", items: [] });

    old.message({ type: "session.removed", id: "same" });
    old.close();
    await flushEvents();
    expect(agentop.getSessions("a")).toEqual({ ...ready, state: "stale" });
    expect(agentop.getHosts().find(({ id }) => id === "a")?.connected).toBe(false);
    expect(() => app().pinRequest(ready.items[0], ready.items[0], sourceClient)).toThrow("unavailable");
    await vi.advanceTimersByTimeAsync(500);

    const replacement = socket("a");
    replacement.onopen?.();
    old.snapshot(session("Late frame"));
    replacement.message({ type: "session.upserted", session: session("Delta without a baseline") });
    await flushEvents();
    expect(agentop.getSessions("a")).toEqual({ ...ready, state: "stale" });
    replacement.snapshot(session("Reconnected"));
    await flushEvents();
    expect(agentop.getSessions("a")).toMatchObject({ state: "ready", items: [{ name: "Reconnected" }] });
    replacement.close(4403);
    expect(agentop.getSessions("a")).toEqual({ state: "disconnected", items: [], updatedAt: null });
    expect(app().activeId).toBe("b");
    expect(ready.items[0].name).toBe("Cached");
  });

  it("keeps the client instance on renewal and invalidates pinned requests on sign-out or replacement", async () => {
    await start(connection("a", { issuedAt: Date.now() - 600_000, serviceToken: "desktop startup token" }));
    socket("a").onopen?.();
    socket("a").snapshot(session("Previous client"));
    await flushEvents();
    const client = activeClient(app());
    expect(client.token).toBe("renewed");
    const ref = agentop.getSessions("a").items[0];
    const pinned = app().pinRequest(ref, ref, client);
    socket("a").close();
    await vi.advanceTimersByTimeAsync(500);
    expect(ticketAuth.get("a")).toBe("Bearer renewed");
    socket("a").onopen?.();
    socket("a").snapshot(session("Same client"));
    await flushEvents();
    expect(() => pinned.assertCurrent()).not.toThrow();

    await app().signOut();
    expect(client.token).toBe("");
    expect(agentop.getSessions("a")).toEqual({ state: "disconnected", items: [], updatedAt: null });
    app().signIn({ token: "new sign-in", client_id: "another-client", expires_in: 3600, ttl: 3600 }, activeClient(app()), "a");
    await settle();
    socket("a").onopen?.();
    socket("a").snapshot(session("Same ID, different client"));
    await flushEvents();
    expect(activeClient(app())).not.toBe(client);
    expect(() => app().pinRequest(ref, ref, client)).toThrow("Source client");
    expect(() => pinned.assertCurrent()).toThrow("no longer available");
  });
});
