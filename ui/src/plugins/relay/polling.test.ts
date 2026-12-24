import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, NetworkError, ServiceClient, type ServiceInfo } from "../../api/client";
import { useApp } from "../../store";
import type { PluginContext, PluginRequestOptions } from "../types";
import { ClosedProjects } from "./ClosedProjects";
import { plugin as relayPlugin } from "./index";
import { NewProject } from "./NewProject";
import { ProgressViewer } from "./ProgressViewer";
import { listing, type Project } from "./state";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface Call {
  path: string;
  signal?: AbortSignal;
  resolve(value: unknown): void;
  reject(error: unknown): void;
}

function makeClient() {
  const calls: Call[] = [];
  const client = {
    get: (path: string, options?: PluginRequestOptions) =>
      new Promise((resolve, reject) => calls.push({ path, signal: options?.signal, resolve, reject })),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  };
  return { calls, plugin: { id: "relay", client, info: { id: "relay", state: "enabled", ui: ["feature"] }, onEvent: () => () => {} } as unknown as PluginContext };
}

function serviceInfo(fields: Partial<ServiceInfo> = {}): ServiceInfo {
  return { version: "5.0.1", commit: "old", started_at: 100, pid: 10, ...fields } as ServiceInfo;
}

async function settle() {
  await act(async () => {
    for (let i = 0; i < 6; i++) await Promise.resolve();
  });
}

let container: HTMLDivElement;
let root: Root;
const originalState = useApp.getState();

beforeEach(() => {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  vi.useFakeTimers();
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  act(() => useApp.setState(originalState));
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("listing deduplication, serialization and cancellation", () => {
  it("deduplicates concurrent mounts across Left, Right and Background and serializes polls", async () => {
    const service = `dedup-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const Left = relayPlugin.feature!.left!;
    const Right = relayPlugin.feature!.right!;
    const Background = relayPlugin.feature!.background!;
    act(() => useApp.setState({ activeId: service, scopes: {} }));

    act(() => root.render(createElement("div", null,
      createElement(Left, { plugin }),
      createElement(Right, { plugin }),
      createElement(Background, { plugin }),
    )));
    await settle();
    expect(calls.map((c) => c.path)).toEqual(["/projects"]);

    // Advance past several intervals while request 1 is still pending: no overlap.
    await act(async () => { vi.advanceTimersByTime(15_000); });
    await settle();
    expect(calls).toHaveLength(1);

    calls[0].resolve([{ name: "alpha", owner: "relay", folder: "/alpha", created_at: 1 } as Project]);
    await settle();
    expect(listing.snapshot(service)?.map((p) => p.name)).toEqual(["alpha"]);

    // After settling, the next poll runs 5 s later.
    await act(async () => { vi.advanceTimersByTime(4_999); });
    expect(calls).toHaveLength(1);
    await act(async () => { vi.advanceTimersByTime(1); });
    await settle();
    expect(calls).toHaveLength(2);
  });

  it("cancels obsolete polls on A/B/A switching and ignores out-of-order responses", async () => {
    const sA = `aba-a-${Math.random()}`;
    const sB = `aba-b-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const Left = relayPlugin.feature!.left!;

    act(() => useApp.setState({ activeId: sA }));
    act(() => root.render(createElement(Left, { plugin })));
    await settle();
    expect(calls).toHaveLength(1);

    act(() => useApp.setState({ activeId: sB }));
    await settle();
    expect(calls[0].signal?.aborted).toBe(true);
    expect(calls).toHaveLength(2);

    act(() => useApp.setState({ activeId: sA }));
    await settle();
    expect(calls[1].signal?.aborted).toBe(true);
    expect(calls).toHaveLength(3);

    // Resolve fresh A first, then late B, then late first A (even if the transport ignored abort).
    calls[2].resolve([{ name: "a-fresh" } as Project]);
    await settle();
    calls[1].resolve([{ name: "b-stale" } as Project]);
    await settle();
    calls[0].resolve([{ name: "a-stale" } as Project]);
    await settle();
    expect(listing.snapshot(sA)?.map((p) => p.name)).toEqual(["a-fresh"]);
    expect(listing.snapshot(sB)).toBeNull();
  });

  it("refreshes for a panel that opens after the first request settled", async () => {
    const service = `late-${Math.random()}`;
    const { calls, plugin } = makeClient();
    act(() => useApp.setState({ activeId: service, scopes: {} }));
    const Background = relayPlugin.feature!.background!;
    act(() => root.render(createElement("div", null, createElement(Background, { plugin }))));
    calls[0].resolve([]);
    await settle();
    expect(calls).toHaveLength(1);
    act(() => root.render(createElement("div", null, createElement(Background, { plugin }), createElement(relayPlugin.feature!.left!, { plugin }))));
    await settle();
    expect(calls).toHaveLength(2);
  });

  it("gives up on a request that never settles, then polls again", async () => {
    const service = `hung-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const honest = plugin.client.get;
    plugin.client.get = (path, options) => Promise.race([honest(path, options), new Promise((_, reject) =>
      options!.signal!.addEventListener("abort", () => reject(options!.signal!.reason)))]) as Promise<never>;
    act(() => useApp.setState({ activeId: service, scopes: {} }));
    act(() => root.render(createElement(relayPlugin.feature!.left!, { plugin })));
    await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
    expect(calls).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_001); });
    expect(calls[0].signal?.aborted).toBe(true);
    expect(calls).toHaveLength(2);
  });

  it("never answers a post-mutation load with an older in-flight poll", async () => {
    const service = `post-mut-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const poll = listing.poll(plugin, service);
    expect(calls).toHaveLength(1);

    const fresh = listing.load(plugin, service);
    expect(calls).toHaveLength(2);
    expect(calls[0].signal?.aborted).toBe(true);

    // Even if the older poll resolves before the fresh load, it must not publish stale data.
    calls[0].resolve([{ name: "old" } as Project]);
    await poll;
    expect(listing.snapshot(service)).toBeNull();

    calls[1].resolve([{ name: "created" } as Project]);
    // A poll while the reload is out waits for it instead of adding a request.
    const joined = listing.poll(plugin, service);
    expect((await fresh).map((p) => p.name)).toEqual(["created"]);
    expect((await joined).map((p) => p.name)).toEqual(["created"]);
    expect(calls).toHaveLength(2);
    expect(listing.snapshot(service)?.map((p) => p.name)).toEqual(["created"]);
  });

  it("keeps the newest of two reloads that answer out of order", async () => {
    const service = `two-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const first = listing.load(plugin, service);
    const second = listing.load(plugin, service);
    calls[1].resolve([{ name: "second" } as Project]);
    await second;
    calls[0].resolve([{ name: "first" } as Project]);
    await first;
    expect(listing.snapshot(service)?.map((p) => p.name)).toEqual(["second"]);
  });
});

describe("RelayStatus polling, cancellation and fallback", () => {
  const Right = relayPlugin.feature!.right!;

  function mount(plugin: PluginContext, service: string, project: string, link?: unknown) {
    const projects = [{ name: project, owner: "relay", folder: `/${project}`, created_at: 1 } as Project];
    // Pre-populate listing so Right renders RelayStatus without waiting for /projects.
    act(() => useApp.setState({
      activeId: service,
      scopes: { [service]: { "plugin:relay": project } },
      sessions: {},
      selected: {},
      ...(link ? { link: link as typeof originalState.link } : {}),
    }));
    const get = plugin.client.get;
    vi.spyOn(plugin.client, "get").mockImplementation((path, options) => {
      if (path === "/projects") return Promise.resolve(projects) as Promise<never>;
      return get(path, options);
    });
    act(() => root.render(createElement(Right, { plugin })));
  }

  it("polls /status/summary serially and aborts obsolete requests across A/B/A and unmount", async () => {
    const service = `st-aba-${Math.random()}`;
    const { calls, plugin } = makeClient();
    const alpha = [{ name: "alpha", owner: "relay", folder: "/alpha", created_at: 1 },
      { name: "beta", owner: "relay", folder: "/beta", created_at: 2 }] as Project[];
    act(() => useApp.setState({
      activeId: service,
      scopes: { [service]: { "plugin:relay": "alpha" } },
      sessions: {},
      selected: {},
      link: { state: "connected", service: serviceInfo() },
    }));
    const origGet = plugin.client.get;
    plugin.client.get = (path, options) => path === "/projects" ? Promise.resolve(alpha) as Promise<never> : origGet(path, options);

    act(() => root.render(createElement(Right, { plugin })));
    await settle();
    expect(calls.map((c) => c.path)).toEqual(["/projects/alpha/status/summary"]);

    // While pending, timer advances do not overlap another poll.
    await act(async () => { vi.advanceTimersByTime(15_000); });
    await settle();
    expect(calls).toHaveLength(1);

    // Switch alpha -> beta -> alpha.
    act(() => useApp.setState({ scopes: { [service]: { "plugin:relay": "beta" } } }));
    await settle();
    expect(calls[0].signal?.aborted).toBe(true);
    expect(calls[1].path).toBe("/projects/beta/status/summary");

    act(() => useApp.setState({ scopes: { [service]: { "plugin:relay": "alpha" } } }));
    await settle();
    expect(calls[1].signal?.aborted).toBe(true);
    expect(calls[2].path).toBe("/projects/alpha/status/summary");

    calls[2].resolve({ run_state: "running", open_questions: 3, roles: { paxton: { tool: "codex", effective_model: "m2" } } });
    await settle();
    calls[1].resolve({ run_state: "closed", open_questions: 9, roles: { paxton: { tool: "claude", effective_model: "beta-model" } } });
    calls[0].resolve({ run_state: "paused", open_questions: 1, roles: { paxton: { tool: "claude", effective_model: "stale-alpha" } } });
    await settle();
    expect(container.textContent).toContain("Run: running · Open questions: 3");
    expect(container.textContent).toContain("m2");

    // Next poll runs 5 s after resolution; unmount aborts it.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    await settle();
    expect(calls).toHaveLength(4);
    act(() => root.unmount());
    expect(calls[3].signal?.aborted).toBe(true);
    root = createRoot(container);
  });

  it("falls back per service on missing summary route, remembers it, and recovers after service update", async () => {
    const oldService = `old-${Math.random()}`;
    const newService = `new-${Math.random()}`;
    const { calls, plugin } = makeClient();
    mount(plugin, oldService, "alpha", { state: "connected", service: serviceInfo({ commit: "v1", pid: 1, started_at: 10 }) });
    await settle();
    expect(calls[0].path).toBe("/projects/alpha/status/summary");
    calls[0].reject(new ApiError(404, "Not Found"));
    await settle();
    expect(calls[1].path).toBe("/projects/alpha/status");
    calls[1].resolve({ run_state: "running", decisions: [{ answer: null }, { answer: "yes" }], roles: { paxton: { tool: "codex", effective_model: "d" } } });
    await settle();
    expect(container.textContent).toContain("Run: running · Open questions: 1");

    // Next poll on the same old service skips /status/summary.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    await settle();
    expect(calls[2].path).toBe("/projects/alpha/status");
    calls[2].resolve({ run_state: "idle", decisions: [], roles: { paxton: { tool: "codex", effective_model: "d" } } });
    await settle();

    // Another service is unaffected and uses /status/summary.
    act(() => useApp.setState({
      activeId: newService,
      scopes: { [newService]: { "plugin:relay": "alpha" }, [oldService]: { "plugin:relay": "alpha" } },
      link: { state: "connected", service: serviceInfo({ commit: "v2", pid: 2, started_at: 20 }) },
    }));
    await settle();
    expect(calls[3].path).toBe("/projects/alpha/status/summary");
    calls[3].resolve({ run_state: "running", open_questions: 2, roles: { paxton: { tool: "codex", effective_model: "d2" } } });
    await settle();

    // Updating the old service clears the remembered fallback and recovers to /status/summary.
    act(() => useApp.setState({
      activeId: oldService,
      link: { state: "connected", service: serviceInfo({ commit: "v2", pid: 3, started_at: 30 }) },
    }));
    await settle();
    expect(calls[4].path).toBe("/projects/alpha/status/summary");
    calls[4].resolve({ run_state: "running", open_questions: 0, roles: { paxton: { tool: "codex", effective_model: "new" } } });
    await settle();
    expect(container.textContent).toContain("Run: running · Open questions: 0");
  });

  it("does not treat missing project, closed project, or transient errors as a missing route", async () => {
    const service = `nofb-${Math.random()}`;
    const { calls, plugin } = makeClient();
    mount(plugin, service, "alpha", { state: "connected", service: serviceInfo({ pid: 99 }) });
    await settle();

    // Missing/foreign project 404 does not fall back or poison the cache.
    calls[0].reject(new ApiError(404, "No such project"));
    await settle();
    expect(calls).toHaveLength(1);

    // Transient 503 and NetworkError do not fall back or poison the cache.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    calls[1].reject(new ApiError(503, "Service Unavailable"));
    await settle();
    expect(calls).toHaveLength(2);
    await act(async () => { vi.advanceTimersByTime(5_000); });
    calls[2].reject(new NetworkError("offline"));
    await settle();
    expect(calls).toHaveLength(3);

    // Older service returning 404 Not Found on summary AND 404 No such project on /status does not poison cache.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    calls[3].reject(new ApiError(404, "Not Found"));
    await settle();
    expect(calls[4].path).toBe("/projects/alpha/status");
    calls[4].reject(new ApiError(404, "No such project"));
    await settle();

    // None of those was remembered: the summary is asked for again.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(calls[5].path).toBe("/projects/alpha/status/summary");
    calls[5].resolve({ run_state: "closed", open_questions: 0, roles: { paxton: { tool: "codex", effective_model: "d" } } });
    await settle();
    expect(container.textContent).toContain("Run: closed · Open questions: 0");
  });

  it("keeps the last status shown while the link is down, and finds the summary once the service returns updated", async () => {
    const service = `reconn-${Math.random()}`;
    const { calls, plugin } = makeClient();
    mount(plugin, service, "alpha", { state: "connected", service: serviceInfo({ pid: 1 }) });
    await settle();
    calls[0].reject(new ApiError(404, "Not Found"));
    await settle();
    calls[1].resolve({ run_state: "idle", decisions: [], roles: { paxton: { tool: "codex", effective_model: "d" } } });
    await settle();

    act(() => useApp.setState({ link: { state: "reconnecting", service: serviceInfo({ pid: 1 }) } }));
    await act(async () => { vi.advanceTimersByTime(5_000); });
    await settle();
    expect(calls[2].path).toBe("/projects/alpha/status");
    calls[2].reject(new NetworkError("Could not reach it"));
    await settle();
    expect(container.textContent).toContain("Could not reach it");
    expect(container.textContent).toContain("Run: idle");

    act(() => useApp.setState({ link: { state: "connected", service: serviceInfo({ pid: 2 }) } }));
    await act(async () => { vi.advanceTimersByTime(5_000); });
    await settle();
    expect(calls[3].path).toBe("/projects/alpha/status/summary");
  });
});

describe("AbortSignal propagation across PluginClient and Relay views", () => {
  it("passes signal from PluginClient.get to fetch and preserves abort errors", async () => {
    const controller = new AbortController();
    const abortError = new DOMException("Aborted", "AbortError");
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((_url, init) => {
      expect(init?.signal).toBe(controller.signal);
      controller.abort();
      return Promise.reject(abortError);
    });
    const client = new ServiceClient("http://localhost", "tok").plugin("relay");
    await expect(client.get("/projects", { signal: controller.signal })).rejects.toBe(abortError);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });

  it("aborts ProgressViewer, ClosedProjects and NewProject requests on change and unmount", async () => {
    const pv = makeClient();
    act(() => root.render(createElement(ProgressViewer, { key: "a", plugin: pv.plugin, project: "alpha" })));
    await settle();
    act(() => root.render(createElement(ProgressViewer, { key: "b", plugin: pv.plugin, project: "beta" })));
    await settle();
    expect(pv.calls[0].signal?.aborted).toBe(true);
    act(() => root.unmount());
    expect(pv.calls[1].signal?.aborted).toBe(true);
    root = createRoot(container);

    const cp = makeClient();
    act(() => useApp.setState({ activeId: "cp-1" }));
    act(() => root.render(createElement(ClosedProjects, { plugin: cp.plugin, busy: false })));
    await settle();
    act(() => useApp.setState({ activeId: "cp-2" }));
    await settle();
    expect(cp.calls[0].signal?.aborted).toBe(true);
    act(() => root.unmount());
    expect(cp.calls[1].signal?.aborted).toBe(true);
    root = createRoot(container);

    const np = makeClient();
    act(() => useApp.setState({ activeId: "np-1" }));
    act(() => root.render(createElement(NewProject, { plugin: np.plugin })));
    await settle();
    act(() => root.unmount());
    expect(np.calls.every((c) => c.signal?.aborted)).toBe(true);
    root = createRoot(container);
  });
});
