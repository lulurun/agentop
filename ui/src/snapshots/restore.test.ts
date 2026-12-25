import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "../api/client";
import type { Connection } from "../connections";
import { connectionClient, layoutIn, projectOf, useApp, type ViewOwner } from "../store";
import { areasOf, type TabContent } from "../tabs";
import { capture } from "./capture";
import { plugin, session } from "./fixtures";
import type { Snapshot } from "./format";
import { askProjects, look } from "./look";
import { plan } from "./plan";
import { restore, undo, useUndo } from "./restore";
import { refreshSaved, saveNew, useSaved } from "./storage";

/** A service as the app asks it: what it holds, and everything it was asked. */
interface Fake {
  projects: Record<string, number>;
  past: Record<string, string>;
  files: string[];
  layouts: Map<string, unknown>;
  down: boolean;
}
const fakes = new Map<string, Fake>();
const requests: { method: string; url: string }[] = [];
const signal = () => new AbortController().signal;
const app = useApp.getState;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  refreshSaved();
  useUndo.setState({ record: null, fragile: false });
  requests.length = 0;
  vi.stubGlobal("fetch", async (address: string, init: RequestInit = {}) => {
    const url = new URL(address);
    const method = init.method ?? "GET";
    requests.push({ method, url: `${url.pathname}${url.search}` });
    const fake = fakes.get(url.origin);
    if (!fake || fake.down) throw new TypeError("no answer");
    const json = (body: unknown, status = 200) => new Response(body === null ? null : JSON.stringify(body), { status });
    const path = decodeURIComponent(url.pathname.replace("/api/v3", ""));
    const layout = path.match(/^\/ui\/layout\/project\/(.+)$/)?.[1];
    if (layout && method === "POST") { fake.layouts.set(layout, JSON.parse(String(init.body))); return json(null, 204); }
    if (layout) return fake.layouts.has(layout) ? json(fake.layouts.get(layout)) : json(null, 204);
    const project = path.match(/^\/core\/projects\/([^/]+)$/)?.[1];
    if (project) return project in fake.projects ? json({ name: project, created_at: fake.projects[project] }) : json({ detail: { message: "No such project" } }, 404);
    if (path === "/core/past_names") return json(url.searchParams.getAll("id").filter((id) => id in fake.past).map((id) => ({ id, name: fake.past[id], cwd: "/SECRET-cwd" })));
    if (path === "/plugin/files/list") return json({ entries: fake.files.map((name) => ({ name })), truncated: false });
    if (path === "/plugin/files/content") return json({ detail: { message: "No such file or directory" } }, 404);
    return json({ detail: "Not Found" }, 404);
  });
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

let n = 0;
function connect(sessions: Session[] = [], label = "box"): { id: string; fake: Fake } {
  const id = `r${++n}`;
  const url = `http://${id}.test`;
  const fake: Fake = { projects: { alpha: 50, beta: 60 }, past: {}, files: ["plan.md"], layouts: new Map(), down: false };
  fakes.set(url, fake);
  const view = {
    ...app().connectionViews.get(id), link: { state: "connected", service: { name: label } }, sessions: Object.fromEntries(sessions.map((s) => [s.id, s])),
    sessionState: "ready", updatedAt: 1, plugins: ["viewer", "relay", "dialogue", "memory"].map((p) => plugin(p)), pluginsLoaded: true,
    history: { ...app().history, projects: {}, lookups: {}, names: {} },
  };
  const connection = { id, url, label, token: "SECRET-token" } as unknown as Connection;
  useApp.setState((s) => ({
    connections: [...s.connections.filter((c) => c.id.startsWith("r")), connection], connectionViews: new Map([...s.connectionViews, [id, view as never]]),
    activeId: id, sessions: view.sessions, sessionsLoaded: true, plugins: view.plugins, pluginsLoaded: true, link: view.link as never, history: view.history as never,
  }));
  return { id, fake };
}
/** Only this test's services are in the app. */
const alone = (...ids: string[]) => useApp.setState((s) => ({ connections: s.connections.filter((c) => ids.includes(c.id)) }));
const setSessions = (id: string, sessions: Session[]) => {
  const rows = Object.fromEntries(sessions.map((s) => [s.id, s]));
  const views = new Map(app().connectionViews);
  views.set(id, { ...views.get(id)!, sessions: rows });
  useApp.setState((s) => ({ connectionViews: views, ...(s.activeId === id ? { sessions: rows } : {}) }));
};

const names = () => Object.fromEntries(app().connections.map((c) => [c.id, c.label ?? c.id]));
const contents = (owner: ViewOwner) => areasOf(layoutIn(app(), owner)).flatMap(([area, g]) => g.tabs.filter((t) => !t.fixed && !t.pinned).map((t) => [area, t.content.kind === "session" ? t.content.sessionId : t.content.kind === "file" ? t.content.file.path : t.content.kind]));
const sessionsOf = (connection: string): ViewOwner => ({ connection, feature: "sessions", project: "default" });
const show = (sessionId: string): TabContent => ({ kind: "session", sessionId });

async function save(name = "one"): Promise<Snapshot> {
  const { fresh } = await capture(names(), signal());
  expect(await saveNew({ ...fresh, name })).toEqual({ ok: true });
  const item = useSaved.getState().list.find((i) => "snapshot" in i && i.snapshot.name === name)!;
  return (item as { snapshot: Snapshot }).snapshot;
}
const preview = async (saved: Snapshot) => plan(saved, await look(saved, signal()));
const run = async (saved: Snapshot) => restore(saved, await preview(saved), signal());

describe("saving, restoring and undoing", () => {
  it("goes back to what was saved, and Undo to exactly what stood before", async () => {
    const { id } = connect([session("s-1"), session("s-2")]);
    alone(id);
    const at = sessionsOf(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    app().openTab(show("s-2"), "right", "tab");
    const saved = await save();
    app().closeTabs("sessions", (c) => c.kind === "session" && c.sessionId === "s-1");
    app().openTab({ kind: "status" }, "left");
    const before = JSON.stringify(layoutIn(app(), at));
    expect(await run(saved)).toEqual({ done: true });
    expect(contents(at)).toEqual([["left", "s-1"], ["right", "s-2"]]);
    expect(await undo(false, names(), signal())).toEqual({ kind: "done", notes: [], rest: false });
    expect(JSON.stringify(layoutIn(app(), at))).toBe(before);
    expect(useUndo.getState().record).toBeNull();
  });

  it("asks nothing but what it needs: no transcript, no start, stop or input; previewing changes nothing", async () => {
    const { id, fake } = connect([session("s-1")]);
    alone(id);
    fake.past["s-2"] = "two";
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    app().openTab({ kind: "file", file: { sessionId: "s-1", source: "workdir", path: "plan.md" } }, "left", "tab");
    app().openTab({ kind: "past", historyId: "s-2" }, "left", "tab");
    const saved = await save();
    // What was opened just now is being saved to layout.json meanwhile.
    await vi.waitFor(() => expect(JSON.stringify(fake.layouts.get("default"))).toContain("past"));
    requests.length = 0;
    const layout = JSON.stringify(layoutIn(app(), sessionsOf(id)));
    const looked = await preview(saved);
    expect(looked.services[0].views[0].tabs.map((t) => t.verdict)).toEqual(["opens", "opens", "opens"]);
    expect(JSON.stringify(layoutIn(app(), sessionsOf(id)))).toBe(layout);
    expect(requests.every((r) => r.method === "GET")).toBe(true);
    expect(requests.filter((r) => /past_names/.test(r.url))).toHaveLength(1);
    expect(requests.filter((r) => /files/.test(r.url))).toHaveLength(1);
    await restore(saved, looked, signal());
    await undo(true, names(), signal());
    for (const { method, url } of requests) {
      expect(url).not.toMatch(/past_sessions|conversation|prompt|terminal|start|stop|close|resume/);
      if (method !== "GET") expect(url).toMatch(/^\/api\/v3\/ui\/layout\/project\//);
    }
  });

  it("restores nothing when things changed since the preview, and gives the plan as it is now", async () => {
    const { id, fake } = connect([session("s-1")]);
    alone(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    const saved = await save();
    app().closeTabs("sessions", () => true);
    const shown = await preview(saved);
    fake.past["s-1"] = "one";
    setSessions(id, []);
    const result = await restore(saved, shown, signal());
    expect(result).toMatchObject({ done: false, plan: { counts: { past: 1 } } });
    expect(contents(sessionsOf(id))).toEqual([]);
    expect(useUndo.getState().record).toBeNull();
  });

  it("asks before Undo closes a tab opened since", async () => {
    const { id } = connect([session("s-1"), session("s-2")]);
    alone(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    const saved = await save();
    await run(saved);
    app().openTab(show("s-2"), "left", "tab");
    expect(await undo(false, names(), signal())).toEqual({ kind: "ask", since: ["name of s-2"] });
    expect(contents(sessionsOf(id))).toHaveLength(2);
    expect(await undo(true, names(), signal())).toMatchObject({ kind: "done" });
    expect(contents(sessionsOf(id))).toEqual([["left", "s-1"]]);
  });

  it("does not bring back the tab of a session that ended since, and says so", async () => {
    const { id } = connect([session("s-1"), session("s-2")]);
    alone(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    const saved = await save();
    app().openTab(show("s-2"), "left", "tab");
    await run(saved);
    setSessions(id, [session("s-1")]);
    const result = await undo(true, names(), signal());
    expect(result).toEqual({ kind: "done", rest: false, notes: ["A session has ended since: look in History."] });
    expect(contents(sessionsOf(id))).toEqual([["left", "s-1"]]);
  });

  it("goes back to a project only while it is the same one", async () => {
    const { id, fake } = connect([session("s-1")]);
    alone(id);
    await app().loadLayout(id, "default");
    await app().setProject("plugin:relay", "alpha");
    const saved = await save();
    await app().setProject("plugin:relay", "beta");
    expect(await run(saved)).toEqual({ done: true });
    expect(projectOf(app(), "plugin:relay")).toBe("alpha");
    fake.projects.beta = 61;
    const result = await undo(true, names(), signal());
    expect(result.kind === "done" && result.notes.join()).toMatch(/project beta on box, shown before, is gone or another now/);
    expect(projectOf(app(), "plugin:relay")).toBeUndefined();
  });

  it("leaves the part of a service that is away for a later Undo", async () => {
    const one = connect([session("s-1")], "one");
    await app().loadLayout(one.id, "default");
    app().openTab(show("s-1"), "left");
    const two = connect([session("s-9")], "two");
    alone(one.id, two.id);
    await app().loadLayout(two.id, "default");
    app().openTab(show("s-9"), "left");
    const saved = await save();
    app().closeTabs("sessions", () => true);
    expect(await run(saved)).toEqual({ done: true });
    const views = app().connectionViews;
    const was = views.get(two.id)!;
    useApp.setState({ connectionViews: new Map([...views, [two.id, { ...was, link: { ...was.link, state: "reconnecting" } as never }]]) });
    const first = await undo(true, names(), signal());
    expect(first).toMatchObject({ kind: "done", rest: true });
    expect(contents(sessionsOf(two.id))).toEqual([["left", "s-9"]]);
    useApp.setState({ connectionViews: new Map([...app().connectionViews, [two.id, was]]) });
    expect(await undo(true, names(), signal())).toEqual({ kind: "done", notes: [], rest: false });
    expect(contents(sessionsOf(two.id))).toEqual([]);
  });

  it("restores nothing onto a connection whose address changed", async () => {
    const { id } = connect([session("s-1")]);
    alone(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    const saved = await save();
    useApp.setState((s) => ({ connections: s.connections.map((c) => (c.id === id ? { ...c, url: "http://elsewhere.test" } : c)) }));
    requests.length = 0;
    expect((await preview(saved)).services[0].out).toMatch(/another address/);
    expect(requests).toEqual([]);
  });

  it("calls gone only what the service says is gone: a failure, or a service without the route, says nothing", async () => {
    const { id, fake } = connect();
    const ask = () => askProjects(connectionClient(app().connections.find((c) => c.id === id)!), ["alpha", "none"], signal());
    expect(await ask()).toEqual({ alpha: 50, none: "gone" });
    fake.down = true;
    expect(await ask()).toEqual({ alpha: "unknown", none: "unknown" });
    fake.down = false;
    for (const status of [404, 500]) {
      vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: "Not Found" }), { status }));
      expect(await ask()).toEqual({ alpha: "unknown", none: "unknown" });
    }
  });

  it("keeps Undo in memory, and says so, when the browser refuses to store it", async () => {
    const { id } = connect([session("s-1")]);
    alone(id);
    await app().loadLayout(id, "default");
    app().openTab(show("s-1"), "left");
    const saved = await save();
    const real = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (this === sessionStorage) throw new DOMException("full", "QuotaExceededError");
      real.call(this, key, value);
    });
    expect(await run(saved)).toEqual({ done: true });
    expect(useUndo.getState()).toMatchObject({ fragile: true, record: { name: "one" } });
  });

  it("puts no secret in a snapshot or in what Undo keeps, wherever one could come from", async () => {
    const live = session("s-1", 100, {
      description: "SECRET-prompt", ai_title: "SECRET-title", error: "SECRET-error", cwd: "/SECRET-cwd", session_id: "SECRET-harness", bridge_url: "https://SECRET-bridge",
      token: "SECRET-field",
    });
    const { id, fake } = connect([live]);
    useApp.setState((s) => ({ connections: s.connections.map((c) => (c.id === id ? { ...c, url: `${c.url}/SECRET-path?key=SECRET-query#SECRET-hash`, password: "SECRET-pw" } as never : c)) }));
    alone(id);
    fakes.set(`http://${id}.test`, fake);
    localStorage.setItem("agentop.input.draft.s-1", "SECRET-draft");
    const { url } = app().connections[0];
    // Requests go to the same place as before, whatever is behind its path.
    vi.stubGlobal("fetch", ((real) => (address: string, init: RequestInit) => real(address.replace(url, `http://${id}.test`), init))(globalThis.fetch as never as (a: string, i: RequestInit) => Promise<Response>));
    connectionClient(app().connections[0]);
    await app().loadLayout(id, "default");
    app().openTab({ ...show("s-1"), title: "SECRET-title", prompt: "SECRET-prompt" } as never, "left");
    app().openTab({ kind: "plugin", plugin: "relay", view: "not-allowed", key: "SECRET-key" } as never, "left", "tab");
    app().openTab({ kind: "plugin", plugin: "relay", view: "SECRET-view" } as never, "left", "tab");
    const saved = await save("clean");
    const keys = Object.keys(localStorage).filter((key) => key.startsWith("agentop.snapshot."));
    expect(keys).toHaveLength(1);
    expect(localStorage.getItem(keys[0])).toContain("s-1");
    expect(localStorage.getItem(keys[0])).not.toContain("SECRET");
    // Undo keeps what was open, so only the tab that is allowed: the other is the app's own layout.
    app().closeTabs("sessions", (c) => c.kind === "plugin");
    expect(await run(saved)).toEqual({ done: true });
    const kept = sessionStorage.getItem("agentop.undoRestore");
    expect(kept).toContain("s-1");
    expect(kept).not.toContain("SECRET");
  });
});
