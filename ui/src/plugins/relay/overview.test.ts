import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type Connection } from "../../connections";
import { AreaHidden } from "../../terminal/areaHidden";
import { useApp } from "../../store";
import { merged, openWorker, rowKey, serviceNames, useOverview, type Loaded, type ProjectBody } from "./overview";
import { ageWords, healthWords, Overview, planUsage, secondsSince } from "./OverviewPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

interface Call {
  url: URL;
  signal: AbortSignal;
  answer(body: unknown, status?: number): Promise<void>;
  fail(): Promise<void>;
}

let calls: Call[];
/** An answer that was already in when its request was cancelled. */
let deaf = false;
let container: HTMLDivElement;
let root: Root;
const app = useApp.getState();
const page = useOverview.getState();
const NOW = 1_800_000_000;

/** Runs what is due now, without moving the time. */
async function flush() {
  await act(async () => {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  });
}

async function pass(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function connection(id: string, fields: Partial<Connection> = {}): Connection {
  return { id, label: "desk", url: `http://${id}.test`, token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: Date.now(), ttl: 1e6, ...fields };
}

function body(name: string, fields: Partial<Loaded> & { revision?: number } = {}): ProjectBody {
  return {
    name, created_at: 1, problem: null, as_of: null, revision: 1, loaded: true, run_state: "running", queued_plan: null,
    plan: { id: "P1", direction: `Direction of ${name}`, created_at: NOW }, actions: [], actions_more: 0, workers: [], workers_more: 0, consultations_ended: 0,
    usage: { noncached: null, unknown: 0, unassigned: 0, budgets: [] },
    coverage: { actions: { accepted: 0, skipped: 0, total: 2 }, workers: { measured: 0, partial: 0, unmeasured: 0 } },
    issues: [], roles: {}, attention: [], attention_more: 0, ...fields,
  };
}

const answer = (changed: ProjectBody[], fields: object = {}) =>
  ({ cursor: "run.1", now: NOW, full: true, projects: changed.map((p) => p.name), closed: 0, pending: [], changed, ...fields });
const waiting = (text: string, fields: object = {}) => ({ kind: "question", needs: "owner", text, since: NOW - 120, question: "Q1", ...fields });

const to = (id: string) => calls.filter((c) => c.url.host === `${id}.test`);
const last = (id: string) => to(id).at(-1)!;
const section = (label: string) => container.querySelector<HTMLElement>(`[aria-label="${label}"]`)!;

async function show(connections: Connection[], hidden = false) {
  await act(async () => {
    useApp.setState({ connections, activeId: connections[0].id, features: { [connections[0].id]: "plugin:relay" }, scopes: {}, connectionViews: new Map() });
    root.render(createElement(AreaHidden.Provider, { value: hidden }, createElement(Overview)));
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  calls = [];
  deaf = false;
  vi.stubGlobal("fetch", (url: string, init: RequestInit) => new Promise<Response>((resolve, reject) => {
    const signal = init.signal!;
    signal.addEventListener("abort", () => deaf || reject(new DOMException("Aborted", "AbortError")));
    calls.push({
      url: new URL(url), signal,
      answer: async (found, status = 200) => {
        resolve(new Response(JSON.stringify(found), { status }));
        await flush();
      },
      fail: async () => {
        reject(new TypeError("refused"));
        await flush();
      },
    });
  }));
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  act(() => {
    useApp.setState(app, true);
    useOverview.setState(page, true);
  });
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("the services", () => {
  it("keeps same-named projects of same-named services apart, and says which is which", async () => {
    await show([connection("a1"), connection("a2")]);
    await last("a1").answer(answer([body("site", { attention: [waiting("From one")] })]));
    await last("a2").answer(answer([body("site", { run_state: "paused", attention: [waiting("From two", { since: NOW - 500 })] })]));
    expect(section("Service desk (a1.test)").textContent).toContain("running");
    expect(section("Service desk (a2.test)").textContent).toContain("paused");
    const needs = [...section("What needs you").children].map((e) => e.textContent!);
    expect(needs).toHaveLength(2);
    // The longest waiting first.
    expect(needs[0]).toContain("desk (a2.test) › site");
    expect(needs[0]).toContain("From two");
    expect(needs[1]).toContain("desk (a1.test) › site");
  });

  it("shows what answered while another service is slow, then gives up on it and asks again", async () => {
    await show([connection("b1"), connection("b2")]);
    await last("b1").answer(answer([body("ready")]));
    expect(section("Project ready")).not.toBeNull();
    expect(section("Service desk (b2.test)").dataset.state).toBe("loading");
    await pass(29_000);
    expect(to("b2")).toHaveLength(1);
    await pass(1500);
    expect(last("b2").signal.aborted).toBe(true);
    expect(section("Service desk (b2.test)").textContent).toContain("Cannot be reached: No answer within 30 s");
    await pass(5000);
    expect(to("b2")).toHaveLength(2);
  });

  it("keeps an unreachable service's last answer with its age, and opens nothing of it", async () => {
    await show([connection("c1")]);
    const worker = { id: "W1", action: "M1A1", question: null, coordinator: "fox", tool: "claude", model: "opus", status: "open", opened_at: NOW - 60, closed_at: null,
      tokens: null, coverage: "unmeasured" as const, state: "working", round: 1, reported_at: null, health: null };
    await last("c1").answer(answer([body("kept", { workers: [worker] })]));
    expect(section("Open Workers of kept").textContent).toContain("usage not measured");
    await pass(5000);
    await last("c1").fail();
    await pass(180_000);
    const service = section("Service desk");
    expect(service.textContent).toMatch(/Cannot be reached.*What follows is from its last answer, 3m ago/);
    expect(section("Open Workers of kept").textContent).toContain("W1");
    const button = section("Open W1 of M1A1 in kept") as HTMLButtonElement;
    expect(button.getAttribute("aria-disabled")).toBe("true");
    const before = calls.length;
    await act(async () => button.click());
    expect(calls).toHaveLength(before);
    // It returns: its answer replaces the old one.
    while (last("c1").signal.aborted) await pass(1000);
    await last("c1").answer(answer([body("kept", { run_state: "paused" })]));
    expect(service.dataset.state).toBe("ok");
    expect(service.textContent).toContain("paused");
  });

  it("tells an older service, one without Relay and a signed-out one apart", async () => {
    await show([connection("d1"), connection("d2"), connection("d3", { token: "" }), connection("d4")]);
    await last("d1").answer({ detail: "Not Found" }, 404);
    expect(last("d1").url.pathname).toBe("/api/v3/plugin/relay/projects");
    await last("d1").answer([{ name: "old" }]);
    await last("d2").answer({ detail: "Not Found" }, 404);
    await last("d2").answer({ detail: "Not Found" }, 404);
    await last("d4").answer({ detail: "Unknown token" }, 401);
    const states = ["d1", "d2", "d3", "d4"].map((id) => section(`Service desk (${id}.test)`).dataset.state);
    expect(states).toEqual(["older", "off", "signed-out", "signed-out"]);
    expect(section("Project old").textContent).not.toContain("0 of");
    expect(to("d3")).toHaveLength(0);
    expect(container.textContent).toContain("Not known yet.");
    await pass(29_000);
    expect(to("d1")).toHaveLength(2);
  });

  it("asks only while it is on screen, one request at a time, and drops what comes too late", async () => {
    const one = [connection("e1")];
    await show(one);
    const first = last("e1");
    deaf = true;
    await pass(20_000);
    expect(to("e1")).toHaveLength(1);
    await show(one, true);
    expect(first.signal.aborted).toBe(true);
    await first.answer(answer([body("late")]));
    expect(useOverview.getState().services.e1.projects).toEqual([]);
    deaf = false;
    await pass(60_000);
    expect(to("e1")).toHaveLength(1);
    await show(one);
    expect(to("e1")).toHaveLength(2);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    await act(async () => document.dispatchEvent(new Event("visibilitychange")));
    expect(last("e1").signal.aborted).toBe(true);
    await pass(60_000);
    expect(to("e1")).toHaveLength(2);
  });

  it("never shows one address's answer under another", async () => {
    await show([connection("f1")]);
    await last("f1").answer(answer([body("first")]));
    await act(async () => useApp.getState().updateConnection("f1", { url: "http://f9.test" }));
    expect(section("Project first")).toBeNull();
    await last("f9").answer(answer([body("second")]));
    expect(last("f9").url.search).toBe("");
    expect(section("Project second")).not.toBeNull();
  });

  it("asks with its cursor, keeps unchanged projects as they are, and hurries while some are pending", async () => {
    await show([connection("g1")]);
    await last("g1").answer(answer([body("x"), body("y")], { projects: ["x", "y", "z"], pending: ["z"] }));
    expect(section("Project z").textContent).toContain("Still being read");
    const x = useOverview.getState().services.g1.bodies.x;
    await pass(600);
    expect(last("g1").url.searchParams.get("since")).toBe("run.1");
    await last("g1").answer(answer([body("z")], { cursor: "run.2", full: false, projects: ["x", "z"] }));
    const now = useOverview.getState().services.g1;
    expect(Object.keys(now.bodies)).toEqual(["x", "z"]);
    expect(now.bodies.x).toBe(x);
    await pass(4000);
    expect(to("g1")).toHaveLength(2);
  });
});

describe("what it says", () => {
  it("never shows unknown as zero or as complete", () => {
    const usage = (noncached: number | null, unknown = 0) => ({ noncached, unknown, unassigned: 0, budgets: [] });
    const actions = { accepted: 0, skipped: 0, total: 1 };
    const say = (noncached: number | null, workers: [number, number, number], unknown = 0) =>
      planUsage(body("p", { usage: usage(noncached, unknown), coverage: { actions, workers: { measured: workers[0], partial: workers[1], unmeasured: workers[2] } } }) as Loaded);
    expect(say(null, [0, 0, 2])).toBe("Usage not measured; measured in full for 0 of 2 Workers, not at all for 2");
    expect(say(1500, [1, 1, 1])).toBe("At least 1.5k noncached tokens; measured in full for 1 of 3 Workers, in part for 1, not at all for 1");
    expect(say(0, [1, 0, 0])).toBe("0 noncached tokens; measured in full for 1 of 1 Workers");
    expect(say(5, [1, 0, 0], 3)).toMatch(/^At least 5 /);
  });

  it("names a project without a plan or with damaged records as that", async () => {
    await show([connection("h1")]);
    const broken: ProjectBody = { name: "broken", created_at: 2, loaded: false, problem: { kind: "damaged", text: "not JSON" }, as_of: null, revision: 2 };
    const stale = { ...body("stale"), problem: { kind: "damaged", text: "cut short" }, as_of: NOW - 600 } as ProjectBody;
    await last("h1").answer(answer([body("new", { plan: null, coverage: { actions: null, workers: { measured: 0, partial: 0, unmeasured: 0 } } }), broken, stale]));
    expect(section("Project new").textContent).toContain("No plan yet, so no progress to show");
    expect(section("Project broken").textContent).toContain("Its records cannot be read: not JSON");
    expect(section("Project stale").textContent).toContain("What follows was read 10m ago");
  });

  it("tells a health nobody looked at from one seen and not understood", () => {
    const seen = { state: "unknown", detail: "no_signal", sure: "certain", since: null, observed_at: NOW, last: null };
    expect(healthWords(null)).toBe("Health not looked at");
    expect(healthWords(seen)).toBe("Health unknown, no signal");
    expect(healthWords({ ...seen, observed_at: null })).toBe("Health unknown, nobody has looked yet");
    expect(healthWords({ ...seen, observed_at: NOW, detail: "not_observed", last: { state: "active", detail: "working" } })).toBe("Health unknown now, last active");
    expect(healthWords({ ...seen, state: "quota_exhausted", detail: "usage_limit", sure: "likely" })).toBe("Out of quota, usage limit (likely)");
  });

  it("counts ages by the service's clock", () => {
    expect(secondsSince({ at: Date.now() - 30_000, now: 100 }, 90)).toBeCloseTo(40, 0);
    expect([3, 45, 60, 7300].map(ageWords)).toEqual(["just now", "40s ago", "1m ago", "2h 1m ago"]);
  });

  it("calls a service by the user's name, else its own", () => {
    const connections = [connection("i1", { alias: "Lab" }), connection("i2"), connection("i3")];
    expect(serviceNames({ connections, connectionViews: new Map() })).toEqual({ i1: "Lab", i2: "desk (i2.test)", i3: "desk (i3.test)" });
  });

  it("drops the projects a full answer no longer has", () => {
    expect(Object.keys(merged({ a: body("a") }, answer([body("b")], { projects: ["a", "b"] }) as Parameters<typeof merged>[1]))).toEqual(["b"]);
  });
});

describe("the way to a session", () => {
  const row = rowKey("worker", "j1", "p", "W1");
  const found = (state: string, report: string | null = null) => ({ project: "p", worker: "W1", state, session: "s-1", report });

  async function open(state: string, report: string | null = null, only = false) {
    const switchTo = vi.fn((id: string) => useApp.setState({ activeId: id }));
    const openTabIn = vi.fn();
    const setProject = vi.fn(async (_f: string, project: string | null) => useApp.setState((s) => ({ scopes: { ...s.scopes, [s.activeId]: { "plugin:relay": project! } } })));
    const setFeature = vi.fn((feature) => useApp.setState((s) => ({ features: { ...s.features, [s.activeId]: feature } })));
    useApp.setState({ connections: [connection("j0"), connection("j1")], activeId: "j0", features: { j0: "plugin:relay" }, scopes: {}, switchTo, openTabIn, setProject, setFeature, focusAreaIn: vi.fn() });
    const done = openWorker("j1", "p", "W1", row, only);
    await flush();
    expect(last("j1").url.pathname).toBe("/api/v3/plugin/relay/projects/p/workers/W1/session");
    return { done, switchTo, openTabIn, answer: () => last("j1").answer(found(state, report)) };
  }

  it("opens the report alone when that is asked for, though the Worker still runs", async () => {
    const some = await open("running", "results/r.md", true);
    await some.answer();
    await some.done;
    expect(some.openTabIn.mock.calls[0]).toContainEqual({ kind: "file", file: { sessionId: "p", source: "project", path: "results/r.md" } });
    const none = await open("running", null, true);
    await none.answer();
    await none.done;
    expect(none.openTabIn).not.toHaveBeenCalled();
    expect(useOverview.getState().opening?.error).toContain("no report");
  });

  it.each([
    ["running", null, { kind: "session", sessionId: "s-1" }],
    ["past", "results/r.md", { kind: "past", historyId: "s-1" }],
    ["missing", "results/r.md", { kind: "file", file: { sessionId: "p", source: "project", path: "results/r.md" } }],
  ])("opens a %s one on its own service and project, as a tab of its own", async (state, report, content) => {
    const { done, openTabIn, answer } = await open(state, report);
    await answer();
    await done;
    expect(openTabIn).toHaveBeenCalledWith({ connection: "j1", feature: "plugin:relay", project: "p" }, content, "left", "tab");
    expect(useOverview.getState()).toMatchObject({ origin: "j0", row, opening: null });
  });

  it("says so when nothing is left, and stays", async () => {
    const { done, switchTo, answer } = await open("missing");
    await answer();
    await done;
    expect(switchTo).not.toHaveBeenCalled();
    expect(useOverview.getState().opening?.error).toMatch(/W1 left nothing to open/);
  });

  it("does not move someone who went elsewhere, or opened another meanwhile", async () => {
    const { done, switchTo, answer } = await open("running");
    useApp.setState({ features: { j0: "sessions" } });
    await answer();
    await done;
    expect(switchTo).not.toHaveBeenCalled();
    const first = await open("running");
    const older = last("j1");
    void openWorker("j1", "p", "W2", "other");
    await flush();
    await older.answer(found("running"));
    await first.done;
    expect(first.openTabIn).not.toHaveBeenCalled();
    expect(useOverview.getState().opening?.key).toBe("other");
  });
});
