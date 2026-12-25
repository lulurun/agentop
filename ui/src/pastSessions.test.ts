// @vitest-environment jsdom
import { act, createElement, type ReactElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Session } from "./api/client";
import { HistorySection, PastDetails, PastSessionView } from "./components/HistoryView";
import { SessionSections } from "./components/Sidebar";
import { Workbench } from "./components/Workbench";
import type { Connection } from "./connections";
import { BUSY_RETRIES, CHANGED_DELAY_MS, KEEP_PROJECTS, SHOWN_DELAY_MS } from "./pastSessions";
import { platform } from "./platform";
import { activeClient, useApp } from "./store";
import { holdBack } from "./terminal/settled";

vi.mock("./plugins/registry", () => ({ UI_PLUGINS: {}, pluginsFor: () => [] }));
vi.mock("./plugins/Slot", () => ({ PluginSlot: () => null }));
vi.mock("./components/FilesSection", () => ({ FilesSection: () => null }));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const app = useApp.getState;
const original = useApp.getState();

/** A request the service hasn't answered yet. */
interface Held {
  line: string;
  signal: AbortSignal | undefined;
  answer(body: unknown, status?: number, headers?: Record<string, string>): Promise<void>;
  fail(): Promise<void>;
}

let lines: string[];
/** Requests an older service answered 404 to, for the route it hasn't. */
let probes: string[];
let held: Held[];
let limit: number;
/** Whether the fake service has older pages and search. */
let paging: boolean;

class Socket {
  onopen?: () => void;
  onclose?: (event: { code: number }) => void;
  onmessage?: (event: { data: string }) => void;
  static last: Socket;
  constructor(readonly url: string) {
    Socket.last = this;
  }
  close = vi.fn();
}

const request = vi.fn(async (input: string, init?: RequestInit): Promise<Response> => {
  const url = new URL(input);
  const path = `${url.pathname.split("/api/v3")[1]}${url.search}`;
  const line = `${url.hostname} ${path}`;
  if (!paging && path.includes("/past_sessions/page")) {
    probes.push(line);
    return Response.json({ detail: "Not Found" }, { status: 404 });
  }
  lines.push(line);
  if (path === "/conn/health") return Response.json({ status: "ok" });
  if (path === "/conn/info") return Response.json({ name: url.hostname, max_active_sessions: limit, tools: [] });
  if (path === "/auth/ticket") return Response.json({ ticket: "t" });
  if (path === "/plugin/list") return Response.json([]);
  if (path === "/core/projects") return Response.json([]);
  if (path.startsWith("/conn/harnesses")) return Response.json([]);
  if (path.startsWith("/ui/layout/")) return new Response(null, { status: 204 });
  if (!/\/past_(sessions|names)/.test(path)) return new Response("{}", { status: 404 });
  return new Promise<Response>((resolve, reject) => {
    const signal = init?.signal ?? undefined;
    signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    held.push({
      line,
      signal,
      answer: (body, status = 200, headers) => tick(() => resolve(Response.json(body, { status, headers }))),
      fail: () => tick(() => reject(new TypeError("offline"))),
    });
  });
});

async function tick(run: () => void = () => {}, ms = 0) {
  await act(async () => {
    run();
    await vi.advanceTimersByTimeAsync(ms);
  });
}

const pass = (ms: number) => tick(undefined, ms);

const past = (id: string, project: string, at: number) => ({
  id, project, tool: "claude", conversation_id: `c-${id}`, work_dir: "/w", display_name: id,
  description: "", title: null, started_at: 1, ended_at: 2, last_active: at,
});
const many = (project: string, count: number, prefix = project) =>
  Array.from({ length: count }, (_, n) => past(`${prefix}${n}`, project, 1000 - n));
const detail = (id: string) => ({ ...past(id, "alpha", 5), stats: { prompts: 3, replies: 2, files: 1, bytes: 10 } });

const session = (id: string, project: string) =>
  ({ id, display_name: id, managed: true, attachable: true, status: "running", project, description: "", cwd: "/w" }) as Session;

let n = 0;
let host: HTMLDivElement;
let root: Root;

/** A connected service whose sessions are listed. */
function connect(sessions: Session[] = []): string {
  const id = `h${++n}`;
  const connection = { id, url: `http://${id}.test`, label: id, token: "token" } as Connection;
  useApp.setState((s) => ({ connections: [...s.connections, connection], features: { ...s.features, [id]: "sessions" as never } }));
  show(id, sessions);
  return id;
}

function show(id: string, sessions: Session[]) {
  const map = Object.fromEntries(sessions.map((s) => [s.id, s]));
  const link = { state: "connected", service: { max_active_sessions: limit } } as never;
  const view = app().connectionViews.get(id);
  act(() => useApp.setState((s) => ({
    activeId: id, link, sessions: map, sessionsLoaded: true, pluginsLoaded: true, plugins: [],
    history: view?.history ?? { projects: {}, lookups: {}, names: {} },
    projectViews: { ...s.projectViews, [id]: { default: { ...readyView, ready: true } as never } },
    connectionViews: new Map(s.connectionViews).set(id, {
      link, sessions: map, sessionState: "ready", updatedAt: 1, plugins: [], pluginsLoaded: true,
      history: view?.history ?? { projects: {}, lookups: {}, names: {} },
    }),
  })));
}

const readyView = { layout: { focused: "left" }, leftOpen: true, rightOpen: true };

const render = (element: ReactElement | null) => tick(() => root.render(element));
const list = (project: string) => render(createElement(HistorySection, { project }));
const names = () => [...host.querySelectorAll(".history-row .session-name")].map((e) => e.textContent);
const asked = () => lines.filter((l) => l.includes("past_sessions"));
const pending = () => held.filter((h) => !h.signal?.aborted);
const button = (text: string) => [...host.querySelectorAll("button")].find((b) => b.textContent === text)!;
const click = (text: string) => tick(() => button(text).click());

beforeEach(() => {
  lines = [];
  held = [];
  limit = 20;
  paging = false;
  probes = [];
  vi.useFakeTimers();
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("WebSocket", vi.fn(function (url: string) { return new Socket(url); }));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await tick(() => root.unmount());
  for (const { id } of [...app().connections].reverse()) app().removeConnection(id);
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  useApp.setState(original);
});

it("asks nothing on connect, or for a list that isn't on screen", async () => {
  limit = 3;
  const connection = { id: "c", label: "c", url: "http://c.test", token: "t", clientId: "x", expiresAt: Date.now() + 3_600_000 };
  vi.spyOn(platform, "loadConnections").mockResolvedValue([connection]);
  vi.spyOn(platform, "defaultConnection").mockResolvedValue(null);
  vi.spyOn(platform, "loadActiveId").mockReturnValue("c");
  vi.spyOn(platform, "saveConnections").mockImplementation(() => {});
  await tick(() => void app().init());
  await tick(() => Socket.last.onopen?.());
  await pass(5000);
  app().switchTo("c");
  await pass(5000);
  expect(lines.filter((l) => l.includes("past_sessions") || l.endsWith("/core/projects"))).toEqual([]);
});

it("asks for one project's latest 20, after a moment, at low priority", async () => {
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS - 1);
  expect(asked()).toEqual([]);
  await pass(1);
  expect(asked()).toEqual([`h${n}.test /core/projects/alpha/past_sessions?limit=20`]);
  expect(request.mock.calls.at(-1)![1]).toMatchObject({ priority: "low" });
  expect(host.textContent).toContain("Loading…");
  await held[0].answer(many("alpha", 2));
  expect(names()).toEqual(["alpha0", "alpha1"]);
  expect(host.textContent).not.toContain("Only the latest");
});

it("keeps and shows 20 even of an older service that ignores the limit", async () => {
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(many("alpha", 300).reverse());
  expect(names()).toEqual(many("alpha", 20).map((p) => p.id));
  expect(app().history.projects.alpha.items).toHaveLength(20);
  expect(host.textContent).toContain("latest 20");
  expect(host.textContent).toContain("agentop past-session list --project alpha --limit 1000");
});

it("asks nothing for a project passed through, and ignores late replies across A, B, A", async () => {
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS - 1);
  await list("beta");
  await pass(SHOWN_DELAY_MS - 1);
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  expect(asked()).toHaveLength(1);

  const first = held[0];
  await list("beta");
  await pass(SHOWN_DELAY_MS);
  expect(first.signal?.aborted).toBe(true);
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  expect(pending()).toHaveLength(1);
  expect(held[1].signal?.aborted).toBe(true);
  await held[2].answer(many("alpha", 1, "new"));
  // Replies of the left requests, however late, change nothing.
  await first.answer(many("alpha", 1, "old"));
  await held[1].answer(many("beta", 1));
  expect(names()).toEqual(["new0"]);
  expect(app().history.projects.beta.items).toBeNull();
  expect(app().history.projects.beta.loading).toBe(false);
  await pass(60_000);
  expect(asked()).toHaveLength(3);
});

it("uses no reply of a request it has left, even one that arrives all the same", async () => {
  connect();
  const replies: ((id: string) => Promise<void>)[] = [];
  vi.spyOn(activeClient(app()), "pastSessions").mockImplementation((project) => new Promise((resolve) => {
    replies.push((id) => tick(() => resolve([{ id, name: id, project, tool: "claude", cwd: "/w", description: "", session_id: id, last_active: 1 }])));
  }));
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await list("beta");
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await replies[1]("new");
  await replies[0]("old");
  expect(names()).toEqual(["new"]);
});

it("keeps each service's lists apart across A, B, A", async () => {
  const a = connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  const b = connect();
  await pass(SHOWN_DELAY_MS);
  expect(held[0].signal?.aborted).toBe(true);
  await held[0].answer(many("alpha", 1, "stale"));
  await held[1].answer(many("alpha", 1, "of-b"));
  expect(names()).toEqual(["of-b0"]);
  expect(app().connectionViews.get(a)!.history.projects.alpha.items).toBeNull();
  show(a, []);
  await pass(SHOWN_DELAY_MS);
  await held[2].answer(many("alpha", 1, "of-a"));
  expect(names()).toEqual(["of-a0"]);
  // Back to B: its earlier list shows while it is read again.
  show(b, []);
  await pass(0);
  expect(names()).toEqual(["of-b0"]);
});

it("has one request in flight, one follow-up for changes during it, and none for other projects' sessions", async () => {
  const id = connect([session("s1", "alpha")]);
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  show(id, [session("s2", "alpha")]);
  await pass(CHANGED_DELAY_MS);
  show(id, []);
  await pass(CHANGED_DELAY_MS);
  expect(asked()).toHaveLength(1);
  await held[0].answer(many("alpha", 1));
  await pass(CHANGED_DELAY_MS);
  expect(asked()).toHaveLength(2);
  await held[1].answer(many("alpha", 1));
  await pass(60_000);
  expect(asked()).toHaveLength(2);

  show(id, [session("elsewhere", "beta")]);
  await pass(60_000);
  expect(asked()).toHaveLength(2);
  show(id, [session("elsewhere", "beta"), session("s3", "alpha")]);
  await pass(CHANGED_DELAY_MS);
  expect(asked()).toHaveLength(3);
});

it("asks nothing while folded or while the page is hidden", async () => {
  connect();
  useApp.setState({ folded: ["history"] });
  await list("alpha");
  await pass(5000);
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  act(() => useApp.setState({ folded: [] }));
  await tick(() => document.dispatchEvent(new Event("visibilitychange")));
  await pass(5000);
  expect(asked()).toEqual([]);
  visibility.mockReturnValue("visible");
  await tick(() => document.dispatchEvent(new Event("visibilitychange")));
  await pass(SHOWN_DELAY_MS);
  expect(asked()).toHaveLength(1);
});

it("keeps a bounded number of projects' lists", async () => {
  connect();
  for (let i = 0; i < KEEP_PROJECTS + 3; i++) {
    await list(`p${i}`);
    await pass(SHOWN_DELAY_MS);
    await held[i].answer(many(`p${i}`, 1));
  }
  expect(Object.keys(app().history.projects)).toEqual(Array.from({ length: KEEP_PROJECTS }, (_, i) => `p${i + 3}`));
});

it("keeps a failure in the list, with the earlier rows and a retry", async () => {
  const id = connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].fail();
  expect(host.querySelector('[role="alert"]')!.textContent).toContain("Couldn't load past sessions: Could not reach");
  expect(app().error).toBeNull();
  await click("Retry");
  await pass(0);
  await held[1].answer(many("alpha", 1));
  expect(host.querySelector('[role="alert"]')).toBeNull();
  show(id, [session("s1", "alpha")]);
  await pass(CHANGED_DELAY_MS);
  await held[2].answer({ detail: "boom" }, 500);
  expect(host.textContent).toContain("may be out of date: boom");
  expect(names()).toEqual(["alpha0"]);
});

it("signs out on a 401, as other requests do", async () => {
  const id = connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  vi.spyOn(platform, "loadConnections").mockResolvedValue([]);
  await held[0].answer({ detail: "expired" }, 401);
  await pass(0);
  expect(app().connections.find((c) => c.id === id)!.token).toBeFalsy();
});

it("has the service's limit before any history, and when history fails", async () => {
  limit = 2;
  connect([session("s1", "default"), session("s2", "default")]);
  await render(createElement(SessionSections, { project: "default" }));
  expect(host.querySelector(".session-count")!.textContent).toBe("2/2");
  await pass(SHOWN_DELAY_MS);
  await held[0].fail();
  expect(host.querySelector(".session-count")!.textContent).toBe("2/2");
  await render(createElement(PastSessionView, { historyId: "old", onClose: () => {} }));
  await pass(SHOWN_DELAY_MS);
  await held[1].answer(detail("old"));
  expect(button("Resume").disabled).toBe(true);
});

it("shows a tab's session from its own route when it isn't among the recent ones", async () => {
  connect();
  const close = vi.fn();
  await render(createElement("div", null,
    createElement(HistorySection, { project: "alpha" }),
    createElement(PastSessionView, { historyId: "old", onClose: close }),
    createElement(PastDetails, { historyId: "old" })));
  await pass(SHOWN_DELAY_MS);
  expect(lines.filter((l) => l.endsWith("/core/past_sessions/old"))).toHaveLength(1);
  await held.find((h) => h.line.includes("limit=20"))!.answer(many("alpha", 20));
  expect(host.textContent).not.toContain("no longer");
  await held.find((h) => h.line.endsWith("/core/past_sessions/old"))!.answer(detail("old"));
  expect(host.querySelector(".viewer-path")!.textContent).toContain("old");
  expect(host.textContent).toContain("Prompts3");
  expect(button("Resume").disabled).toBe(false);
  expect(asked().filter((l) => l.includes("limit"))).toHaveLength(1);
});

it("says a session is gone only when the service says so", async () => {
  connect();
  const view = createElement(PastSessionView, { historyId: "old", onClose: () => {} });
  await render(view);
  await pass(SHOWN_DELAY_MS);
  await held[0].fail();
  expect(host.textContent).toContain("Couldn't load this past session");
  expect(host.textContent).not.toContain("no longer");
  await click("Retry");
  await pass(0);
  await held[1].answer({ detail: { message: "No past session called 'old'" } }, 404);
  expect(host.textContent).toContain("no longer in Past sessions");
});

it("forgets a deleted session and reads its project's list again", async () => {
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(many("alpha", 2));
  const [item] = app().history.projects.alpha.items!;
  vi.spyOn(app(), "act").mockResolvedValue({} as never);
  await tick(() => void app().removeHistory(item));
  expect(names()).toEqual(["alpha1"]);
  await pass(0);
  expect(asked()).toHaveLength(2);
});

const details = () => asked().filter((l) => /past_sessions\/[^/?]+$/.test(l));
const transcripts = () => asked().filter((l) => !l.includes("limit="));
const naming = () => held.filter((h) => h.line.includes("past_names"));
const labels = () => [...host.querySelectorAll('[role="tab"]')].map((e) => e.textContent);
const workbench = (hidden = false) =>
  render(createElement(Workbench, { feature: "sessions", hidden, renderSession: () => null, background: null }));
const openPast = (ids: string[]) =>
  act(() => ids.forEach((historyId) => app().openTab({ kind: "past", historyId }, "left", "tab")));
const namesFor = (ids: string[]) => ids.map((id) => ({ id, name: `name of ${id}`, cwd: "/w" }));
const tabs = [...Array.from({ length: 20 }, (_, i) => `alpha${i}`), ...Array.from({ length: 10 }, (_, i) => `old${i}`)];

it("reads no transcript for tab labels, inside the latest 20 or outside, and one for the tab shown", async () => {
  connect();
  openPast(tabs);
  await workbench();
  await pass(SHOWN_DELAY_MS);
  expect(naming()).toHaveLength(1);
  expect(tabs.every((id) => naming()[0].line.includes(`id=${id}`))).toBe(true);
  expect(details()).toEqual([`h${n}.test /core/past_sessions/old9`]);
  await naming()[0].answer(namesFor(tabs));
  expect(labels()).toEqual(tabs.map((id) => `name of ${id}`));
  await held.find((h) => h.line.endsWith("/old9"))!.answer(detail("old9"));
  await pass(60_000);
  expect(transcripts()).toEqual([`h${n}.test /core/past_sessions/old9`, `h${n}.test /core/past_sessions/old9/conversation`]);
  expect(naming()).toHaveLength(1);
});

it("asks nothing for past tabs in a hidden feature", async () => {
  connect();
  openPast(tabs);
  await workbench(true);
  await pass(60_000);
  expect(lines.filter((l) => l.includes("past_"))).toEqual([]);
  await workbench(false);
  await pass(SHOWN_DELAY_MS);
  expect(details()).toHaveLength(1);
});

it("reads no transcript for labels of an older service, which has no names to give", async () => {
  connect();
  openPast(["old1", "old2"]);
  await workbench();
  await pass(SHOWN_DELAY_MS);
  await naming()[0].answer({ detail: "Not Found" }, 404);
  await pass(10_000);
  expect(details()).toEqual([`h${n}.test /core/past_sessions/old2`]);
  await held.find((h) => h.line.endsWith("/old2"))!.answer(detail("old2"));
  expect(labels()).toEqual(["Past session", "old2"]);
  expect(naming()).toHaveLength(1);
});

it("waits for a connecting terminal before reading a transcript or asking for names", async () => {
  connect();
  const connected = holdBack();
  openPast(["old1"]);
  await workbench();
  await pass(5000);
  expect(lines.filter((l) => l.includes("past_"))).toEqual([]);
  await act(async () => connected());
  await pass(0);
  expect(details()).toHaveLength(1);
});

it("reads one transcript at a time, and none for a view left before its turn", async () => {
  connect();
  const view = (historyId: string) => createElement(PastSessionView, { key: historyId, historyId, onClose: () => {} });
  await render(createElement("div", null, view("a"), view("b")));
  await pass(SHOWN_DELAY_MS);
  expect(transcripts()).toHaveLength(1);
  await render(null);
  await pass(60_000);
  expect(held[0].signal?.aborted).toBe(true);
  expect(transcripts()).toHaveLength(1);
  expect(app().history.lookups).toEqual({});
});

/** A list of alpha's latest two beside the view of the first, its detail answered. */
async function listedAndShown(): Promise<void> {
  await render(createElement("div", null,
    createElement(HistorySection, { project: "alpha" }),
    createElement(PastSessionView, { historyId: "alpha0", onClose: () => {} })));
  await pass(SHOWN_DELAY_MS);
  await held.find((h) => h.line.includes("limit=20"))!.answer(many("alpha", 2));
  await held.find((h) => h.line.endsWith("/core/past_sessions/alpha0"))!.answer(detail("alpha0"));
}

it("leaves no Resume or Delete on a tab of a session deleted from another view", async () => {
  connect();
  await listedAndShown();
  vi.spyOn(app(), "act").mockResolvedValue({} as never);
  await tick(() => void app().removeHistory(app().history.projects.alpha.items![0]));
  expect(host.textContent).toContain("no longer in Past sessions");
  expect(button("Resume")).toBeUndefined();
  expect(button("Delete")).toBeUndefined();
});

it("asks again about a shown session that left the list, as one resumed elsewhere does", async () => {
  const id = connect();
  await listedAndShown();
  show(id, [session("s1", "alpha")]);
  await pass(CHANGED_DELAY_MS);
  await held.filter((h) => h.line.includes("limit=20"))[1].answer([many("alpha", 2)[1]]);
  await pass(0);
  expect(details()).toHaveLength(2);
  await held.filter((h) => h.line.endsWith("/core/past_sessions/alpha0"))[1].answer({ detail: "No past session" }, 404);
  expect(host.textContent).toContain("no longer in Past sessions");
});

// Older pages and search, against a service that has them.

const page = (project: string, from: number, count: number, next: string | null, prefix = project) =>
  ({ items: Array.from({ length: count }, (_, k) => past(`${prefix}${from + k}`, project, 1000 - from - k)), next_cursor: next });
const pageLines = () => lines.filter((l) => l.includes("/past_sessions/page"));
const field = (label: string) => host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!;
const type = (label: string, value: string) => tick(() => {
  const input = field(label);
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
});
const submit = () => tick(() => host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
const newest = (h: Held[]) => h[h.length - 1];

async function latestLoaded(project = "alpha", next: string | null = "c20") {
  await list(project);
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(page(project, 0, 20, next));
}

it("loads only the latest 20 by itself, then older pages and search only when asked", async () => {
  paging = true;
  connect();
  await latestLoaded();
  expect(pageLines()).toEqual([`h${n}.test /core/projects/alpha/past_sessions/page?limit=20`]);
  expect(names()).toHaveLength(20);
  await pass(60_000);
  expect(pageLines()).toHaveLength(1);
  expect(button("Older sessions")).toBeDefined();
  expect(host.textContent).not.toContain("agentop past-session list");

  await click("Older sessions");
  expect(pageLines().at(-1)).toContain("cursor=c20");
  expect(button("Loading older sessions…").disabled).toBe(true);
  await tick(() => button("Loading older sessions…").click());
  expect(pageLines()).toHaveLength(2);
  await newest(held).answer(page("alpha", 20, 20, "c40"));
  expect(names()).toHaveLength(40);
  await click("Older sessions");
  await newest(held).answer(page("alpha", 40, 5, null));
  expect(names()).toHaveLength(45);
  expect(button("Older sessions")).toBeUndefined();
});

it("shows an older page's failure inside the section, with Retry from the same place", async () => {
  paging = true;
  connect();
  await latestLoaded();
  await click("Older sessions");
  await newest(held).answer({ detail: { message: "Too many history listings are still running" } }, 503);
  expect(host.textContent).toContain("Couldn't load older sessions: Too many history listings");
  expect(names()).toHaveLength(20);
  await click("Retry");
  expect(pageLines().at(-1)).toContain("cursor=c20");
  await newest(held).answer(page("alpha", 20, 3, null));
  expect(names()).toHaveLength(23);
  expect(host.textContent).not.toContain("Couldn't load older");
});

it("searches everything retained on request, says so, and ignores an earlier query's late reply", async () => {
  paging = true;
  connect();
  await latestLoaded();
  expect(host.textContent).not.toContain("Searching all");
  await type("Search all past sessions", "bill");
  expect(pageLines()).toHaveLength(1);
  await submit();
  const first = newest(held);
  expect(pageLines().at(-1)).toContain("q=bill");
  expect(host.textContent).toContain("Searching…");
  await type("Search all past sessions", "billing");
  await submit();
  expect(first.signal?.aborted).toBe(true);
  await first.answer(page("alpha", 100, 1, null, "stale"));
  await newest(held).answer(page("alpha", 50, 2, null, "hit"));
  expect(names()).toEqual(["hit50", "hit51"]);
  expect(host.textContent).toContain("Searching all past sessions for “billing”");
  await click("Show the latest again");
  expect(names()).toHaveLength(20);
  expect(app().history.projects.alpha.search).toBeNull();
});

it("says so when a search finds nothing or fails, and Retry asks again", async () => {
  paging = true;
  connect();
  await latestLoaded();
  await type("Search all past sessions", "zzz");
  await submit();
  await newest(held).answer({ items: [], next_cursor: null });
  expect(host.textContent).toContain("No past session matches “zzz”.");
  await type("Search all past sessions", "yyy");
  await submit();
  await newest(held).fail();
  expect(host.textContent).toContain("Couldn't search");
  await click("Retry");
  expect(pageLines().at(-1)).toContain("q=yyy");
  await newest(held).answer(page("alpha", 7, 1, "more", "found"));
  await click("More results");
  expect(pageLines().at(-1)).toContain("cursor=more");
  await newest(held).answer(page("alpha", 8, 1, null, "found"));
  expect(names()).toEqual(["found7", "found8"]);
});

it("leaving or switching cancels older pages and search, and nothing of either shows in the next list", async () => {
  paging = true;
  connect();
  await latestLoaded();
  await click("Older sessions");
  const older = newest(held);
  await type("Search all past sessions", "x");
  await submit();
  const searching = newest(held);
  await list("beta");
  await pass(SHOWN_DELAY_MS);
  expect(older.signal?.aborted).toBe(true);
  expect(searching.signal?.aborted).toBe(true);
  await older.answer(page("alpha", 20, 5, null, "zombie"));
  await searching.answer(page("alpha", 0, 5, null, "zombie"));
  expect(app().history.projects.alpha.search).toBeNull();
  expect(app().history.projects.alpha.older?.loading).toBe(false);
  expect(names()).toEqual([]);
  await newest(held).answer(page("beta", 0, 2, null));
  expect(names()).toEqual(["beta0", "beta1"]);
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  expect(host.textContent).not.toContain("zombie");
});

it("keeps the opened older pages, and the ones new sessions pushed past the 20th, when the latest refresh", async () => {
  paging = true;
  const id = connect();
  await latestLoaded();
  await click("Older sessions");
  await newest(held).answer(page("alpha", 20, 20, "c40"));
  const before = names();
  show(id, [session("s1", "alpha")]);
  await pass(CHANGED_DELAY_MS);
  const refresh = newest(held);
  expect(refresh.line).toContain("limit=20");
  expect(refresh.line).not.toContain("cursor=");
  await refresh.answer({ items: [past("fresh", "alpha", 5000), ...page("alpha", 0, 19, "c19").items], next_cursor: "c19" });
  expect(names()).toEqual(["fresh", ...before]);
  expect(names()).toHaveLength(41);
  await click("Older sessions");
  expect(pageLines().at(-1)).toContain("cursor=c40");
});

it("forgets a resumed or deleted session from older pages and search results too", async () => {
  paging = true;
  connect();
  await latestLoaded();
  await click("Older sessions");
  await newest(held).answer(page("alpha", 20, 3, null));
  await type("Search all past sessions", "alpha");
  await submit();
  await newest(held).answer(page("alpha", 21, 2, null));
  vi.spyOn(app(), "act").mockResolvedValue({} as never);
  await tick(() => void app().removeHistory(app().history.projects.alpha.search!.items[0]));
  expect(names()).toEqual(["alpha22"]);
  expect(app().history.projects.alpha.older!.items.map((i) => i.id)).toEqual(["alpha20", "alpha22"]);
});

it("keeps at most 200 older sessions and offers search for the rest", async () => {
  paging = true;
  connect();
  await latestLoaded();
  for (let k = 0; k < 10; k++) {
    await click("Older sessions");
    await newest(held).answer(page("alpha", 20 + k * 20, 20, `c${k}`));
  }
  expect(app().history.projects.alpha.older!.items).toHaveLength(200);
  expect(button("Older sessions")).toBeUndefined();
  expect(host.textContent).toContain("Search to find others");
});

it("takes an older service for what it is: no controls, today's list, one probe", async () => {
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  expect(probes).toHaveLength(1);
  await held[0].answer(many("alpha", 20));
  expect(button("Older sessions")).toBeUndefined();
  expect(field("Search all past sessions")).toBeNull();
  expect(app().history.projects.alpha.paged).toBe(false);
  show("h" + n, []);
  await list("beta");
  await pass(SHOWN_DELAY_MS);
  expect(probes).toHaveLength(1);
});

it("does not take a project's own 404 for an older service", async () => {
  paging = true;
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer({ detail: { message: "No project 'alpha'" } }, 404);
  expect(host.textContent).toContain("No project 'alpha'");
  expect(app().history.projects.alpha.paged).not.toBe(false);
  expect(asked().filter((l) => !l.includes("/page"))).toEqual([]);
});

const busy = { detail: { message: "Too many history listings are waiting", code: "busy" } };

it("asks again by itself when the visible project's listing is refused as busy, and shows the error only if that goes on", async () => {
  paging = true;
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(busy, 503, { "Retry-After": "2" });
  expect(host.querySelector(".history-error")).toBeNull();
  await pass(1999);
  expect(pageLines()).toHaveLength(1);
  await pass(1);
  expect(pageLines()).toHaveLength(2);
  await newest(held).answer(busy, 503, { "Retry-After": "2" });
  await pass(2000);
  await newest(held).answer(busy, 503);
  await pass(2000);
  expect(pageLines()).toHaveLength(1 + BUSY_RETRIES);
  expect(host.querySelector(".history-error")).toBeNull();
  await newest(held).answer(busy, 503);
  expect(host.textContent).toContain("Too many history listings are waiting");
  await pass(60_000);
  expect(pageLines()).toHaveLength(1 + BUSY_RETRIES);
});

it("shows the list when a refused listing is answered on the retry", async () => {
  paging = true;
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(busy, 503, { "Retry-After": "1" });
  await pass(1000);
  await newest(held).answer(page("alpha", 0, 2, null));
  expect(names()).toEqual(["alpha0", "alpha1"]);
  expect(host.querySelector(".history-error")).toBeNull();
});

it("does not retry a refused listing for a project that is no longer shown", async () => {
  paging = true;
  connect();
  await list("alpha");
  await pass(SHOWN_DELAY_MS);
  await held[0].answer(busy, 503, { "Retry-After": "1" });
  await render(null);
  await pass(60_000);
  expect(pageLines()).toHaveLength(1);
  await list("beta");
  await pass(SHOWN_DELAY_MS);
  await newest(held).answer(busy, 503, { "Retry-After": "1" });
  await list("alpha");
  await pass(60_000);
  expect(pageLines().filter((l) => l.includes("/beta/"))).toHaveLength(1);
});
