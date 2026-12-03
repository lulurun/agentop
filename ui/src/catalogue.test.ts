import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Connection } from "./connections";
import { platform } from "./platform";
import { activeClient, useApp } from "./store";

vi.mock("./plugins/registry", () => ({ UI_PLUGINS: {}, pluginsFor: () => [] }));

const app = useApp.getState;
const settle = () => vi.advanceTimersByTimeAsync(0);

class Socket {
  onopen?: () => void;
  onclose?: (event: { code: number }) => void;
  onmessage?: (event: { data: string }) => void;
  constructor(readonly url: string) {}
  close = vi.fn((code = 1006) => this.onclose?.({ code }));
}

let refreshes: { host: string; done: (ok: boolean) => void }[];
let order: string[];
const request = vi.fn(async (input: string, options?: RequestInit) => {
  const url = new URL(input);
  const host = url.hostname;
  const path = url.pathname.split("/api/v2")[1];
  order.push(`${options?.method ?? "GET"} ${host}${path}`);
  switch (path) {
    case "/health": return Response.json({ status: "ok" });
    case "/service": return Response.json({ name: `Service ${host}` });
    case "/tickets": return Response.json({ ticket: "t" });
    case "/plugins": return Response.json([]);
    case "/history": return Response.json({ items: [], max_active: 20, window_seconds: 3600 });
    case "/projects/default/layout": return new Response(null, { status: 204 });
    case "/sessions": return Response.json([]);
    case "/start/models": return Response.json([{ name: "codex", installed: true, can_probe: true, ask_model: null, quota: null, models: [] }]);
    case "/start/models/refresh":
      return new Promise<Response>((resolve) => {
        refreshes.push({ host, done: (ok) => resolve(ok ? Response.json([]) : Response.json({ detail: "boom" }, { status: 500 })) });
      });
    default:
      throw new Error(`Unmocked request ${input}`);
  }
});

function connection(id: string, fields: Partial<Connection> = {}): Connection {
  return {
    id, label: id, url: `https://${id}/service`, token: `bearer ${id}`, clientId: `client-${id}`,
    expiresAt: Date.now() + 3_600_000, issuedAt: Date.now(), ttl: 3600, ...fields,
  };
}

async function start(...connections: Connection[]) {
  vi.spyOn(platform, "loadConnections").mockResolvedValue(connections);
  vi.spyOn(platform, "defaultConnection").mockResolvedValue(null);
  vi.spyOn(platform, "loadActiveId").mockReturnValue(connections[0].id);
  vi.spyOn(platform, "saveConnections").mockImplementation(() => {});
  await app().init();
  await settle();
}

const refreshCalls = () => order.filter((line) => line.startsWith("POST") && line.endsWith("/start/models/refresh"));

beforeEach(() => {
  refreshes = [];
  order = [];
  vi.useFakeTimers();
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("WebSocket", vi.fn(function (url: string) { return new Socket(url); }));
});

afterEach(() => {
  for (const { id } of [...app().connections].reverse()) app().removeConnection(id);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  request.mockClear();
});

it("refreshes the model catalogue once as the app connects, and the catalogue waits for it", async () => {
  await start(connection("a"), connection("signed-out", { token: "", serviceToken: "" }));
  expect(refreshCalls()).toEqual(["POST a/start/models/refresh"]);
  expect(app().connectionViews.get("a")?.link.state).not.toBe("failed");

  const client = activeClient(app());
  let models: unknown;
  void client.startModels().then((rows) => { models = rows; });
  await settle();
  expect(order).not.toContain("GET a/start/models");

  refreshes[0].done(true);
  await settle();
  expect(order.indexOf("GET a/start/models")).toBeGreaterThan(order.indexOf("POST a/start/models/refresh"));
  expect(models).toEqual([expect.objectContaining({ name: "codex" })]);

  app().retry();
  await settle();
  await vi.advanceTimersByTimeAsync(1000);
  expect(order.filter((line) => line === "GET a/health").length).toBeGreaterThan(1);
  expect(refreshCalls()).toHaveLength(1);
});

it("a failed refresh blocks neither the connection nor the saved catalogue", async () => {
  await start(connection("b"));
  const client = activeClient(app());
  const models = client.startModels();
  refreshes[0].done(false);
  await settle();
  await expect(models).resolves.toEqual([expect.objectContaining({ name: "codex" })]);
  expect(order).toContain("GET b/history");
  expect(app().connectionViews.get("b")?.link.state).not.toBe("failed");
});

it("signing in again is a new client, which refreshes again", async () => {
  await start(connection("c"));
  refreshes[0].done(true);
  await settle();
  app().updateConnection("c", { token: "" });
  await settle();
  app().updateConnection("c", { token: "bearer again" });
  app().retry();
  await settle();
  expect(refreshCalls()).toHaveLength(2);
});
