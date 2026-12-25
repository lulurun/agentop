import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "../api/client";
import type { Connection } from "../connections";
import { runLayoutKey } from "../layoutActions";
import { useDialogues } from "../plugins/dialogue/state";
import { UI_PLUGINS } from "../plugins/registry";
import { useOverview, type Loaded } from "../plugins/relay/overview";
import { connectionClient, useApp, type AppState } from "../store";
import { collect } from "./entries";
import { closePalette, openPalette, usePalette } from "./open";
import { Palette } from "./Palette";
import type { PaletteItem } from "./types";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };

type ConnectionView = AppState["connectionViews"] extends ReadonlyMap<string, infer V> ? V : never;

interface Call {
  url: URL;
  method: string;
  signal?: AbortSignal | null;
  answer(body: unknown, status?: number): Promise<void>;
}

let calls: Call[];
let container: HTMLDivElement;
let root: Root;
const app = useApp.getState();
const overview = useOverview.getState();

const settle = (ms = 0) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });

const connection = (id: string, label = id, fields: Partial<Connection> = {}): Connection =>
  ({ id, label, url: `http://${id}.test`, token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: Date.now(), ttl: 1e6, ...fields });

const session = (id: string, fields: Partial<Session> = {}): Session => ({
  id, display_name: id, project: "default", managed: true, readonly: false, status: "running", tool: "claude", cwd: "/work", description: "", created_at: 100, ...fields,
} as Session);

const plugin = (id: string) => ({ id, name: id, state: "enabled", ui: ["feature"] }) as ConnectionView["plugins"][number];

const view = (sessions: Session[], fields: Partial<ConnectionView> = {}): ConnectionView => ({
  link: { state: "connected", service: { version: "1" } }, sessions: Object.fromEntries(sessions.map((s) => [s.id, s])), sessionState: "ready",
  plugins: [plugin("relay"), plugin("dialogue")], pluginsLoaded: true, history: { projects: {}, lookups: {} }, ...fields,
} as unknown as ConnectionView);

/** The state for these services, the first one shown. */
async function serve(...services: [Connection, ConnectionView][]) {
  await act(async () => {
    const [[first, shown]] = services;
    useApp.setState({
      connections: services.map(([c]) => c), activeId: first.id, connectionViews: new Map(services.map(([c, v]) => [c.id, v])),
      features: {}, scopes: {}, selected: {}, link: shown.link, sessions: shown.sessions, sessionsLoaded: true, plugins: shown.plugins, pluginsLoaded: true, history: shown.history,
    } as Partial<typeof app>);
  });
}

const update = (sessions: Session[], id = useApp.getState().activeId) => act(async () => {
  const views = new Map(useApp.getState().connectionViews);
  views.set(id, { ...views.get(id)!, sessions: Object.fromEntries(sessions.map((s) => [s.id, s])) });
  useApp.setState({ connectionViews: views, ...(id === useApp.getState().activeId ? { sessions: views.get(id)!.sessions } : {}) });
});

const input = () => container.querySelector<HTMLInputElement>("[role=combobox]")!;
const options = () => [...container.querySelectorAll<HTMLElement>("[role=option]")];
const words = () => options().map((o) => o.textContent!);
const chosen = () => container.querySelector("[aria-selected=true]")?.textContent ?? null;
const status = () => container.querySelector("[role=status]")!.textContent!;

async function open() {
  await act(async () => openPalette());
  await settle();
}

async function type(text: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input(), text);
    input().dispatchEvent(new Event("input", { bubbles: true }));
  });
}

const press = (key: string, init: KeyboardEventInit = {}) => act(async () => {
  document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key, code: key, bubbles: true, cancelable: true, ...init }));
  window.dispatchEvent(new KeyboardEvent("keyup", { key, code: key }));
});

const Host = () => (usePalette((s) => s.open) ? createElement(Palette) : null);

beforeEach(async () => {
  calls = [];
  vi.stubGlobal("fetch", (url: string, init: RequestInit = {}) => new Promise<Response>((resolve, reject) => {
    init.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
    calls.push({
      url: new URL(url), method: init.method ?? "GET", signal: init.signal,
      answer: async (body, code = 200) => {
        resolve(new Response(JSON.stringify(body), { status: code, headers: { "content-type": "application/json" } }));
        await settle(5);
      },
    });
  }));
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root.render(createElement(Host)));
});

afterEach(() => {
  act(() => void closePalette({ leave: true }));
  act(() => root.unmount());
  container.remove();
  act(() => {
    useApp.setState(app, true);
    useOverview.setState(overview, true);
    useDialogues.setState({ items: null });
  });
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("asking the service", () => {
  it("opening, typing and moving through the list send no request at all", async () => {
    await serve([connection("a"), view([session("one"), session("two")])], [connection("b"), view([session("one")])]);
    calls = [];
    await open();
    for (const text of ["o", "on", "one", "past", "session", "relay", ""]) await type(text);
    for (const key of ["ArrowDown", "ArrowUp", "End", "Home", "PageDown", "Escape"]) await press(key);
    await settle(150);
    expect(calls.map((c) => c.url.href)).toEqual([]);
  });

  it("past sessions are searched once they are chosen, a page at a time, and given up on close", async () => {
    await serve([connection("a"), view([])]);
    await open();
    await type("login");
    calls = [];
    expect(words().at(-1)).toContain("Search past sessions in Sessions for “login”");
    await press("End");
    await press("Enter");
    expect(calls).toHaveLength(1);
    expect(calls[0].url.pathname).toMatch(/\/past_sessions\/page$/);
    expect(Object.fromEntries(calls[0].url.searchParams)).toMatchObject({ q: "login" });
    expect(status()).toContain("Searching past sessions");
    await calls[0].answer({ items: [{ id: "p1", display_name: "Login work", description: "", tool: "claude", project: "default", last_active: 100, work_dir: "/w" }], next_cursor: "c2" });
    expect(words()[0]).toContain("Login work");
    // Enter pressed again as they come in opens none of them.
    expect(chosen()).toBeNull();
    await press("End");
    await press("Enter");
    expect(calls).toHaveLength(2);
    expect(calls[1].url.searchParams.get("cursor")).toBe("c2");
    expect(calls[1].signal!.aborted).toBe(false);
    await act(async () => void closePalette());
    expect(calls[1].signal!.aborted).toBe(true);
  });

  it("typing on gives a past search up, and its late answer shows nowhere", async () => {
    await serve([connection("a"), view([session("one")])]);
    await open();
    await type("on");
    calls = [];
    await press("End");
    await press("Enter");
    await type("one");
    expect(calls[0].signal!.aborted).toBe(true);
    await calls[0].answer({ items: [{ id: "p1", display_name: "one before", description: "", tool: "claude", project: "default", last_active: 1 }], next_cursor: null });
    expect(words().join()).not.toContain("one before");
  });
});

describe("names", () => {
  it("the same one is told apart by kind, project, service and state", async () => {
    const live = { loaded: true, name: "site", run_state: "running", plan: null, workers: [], actions: [] } as unknown as Loaded;
    await serve(
      [connection("a", "desk"), view([session("s1", { display_name: "site" }), session("s2", { display_name: "site", project: "shop", status: "exited" })])],
      [connection("b", "desk"), view([session("s1", { display_name: "site" })])],
    );
    act(() => useOverview.setState({ services: { b: { url: "http://b.test", state: "current", projects: ["site"], bodies: { site: live } } } as never }));
    await open();
    await type("site");
    const rows = words().filter((w) => w.startsWith("site"));
    expect(rows).toHaveLength(4);
    expect(new Set(rows).size).toBe(4);
    expect(rows.some((w) => /Session · in Sessions · on desk \(a\.test\) · running/.test(w))).toBe(true);
    expect(rows.some((w) => /Session · in shop · on desk \(a\.test\) · agent exited/.test(w))).toBe(true);
    expect(rows.some((w) => /Session · in Sessions · on desk \(b\.test\) · running/.test(w))).toBe(true);
    expect(rows.some((w) => /Relay project · on desk \(b\.test\) · running/.test(w))).toBe(true);
  });

  it("two which every word leaves the same show their IDs", async () => {
    await serve([connection("a"), view([session("s1", { display_name: "twin" }), session("s2", { display_name: "twin" })])]);
    await open();
    await type("twin");
    expect(words().filter((w) => w.startsWith("twin")).map((w) => w.match(/ID (\w+)/)?.[1]).sort()).toEqual(["s1", "s2"]);
  });
});

describe("choosing", () => {
  it("goes by ID to the other service's session of the same name", async () => {
    await serve([connection("a"), view([session("s1", { display_name: "same" })])], [connection("b"), view([session("s9", { display_name: "same" })])]);
    const openTabIn = vi.fn();
    const switchTo = vi.fn((id: string) => useApp.setState({ activeId: id }));
    act(() => useApp.setState({ openTabIn, switchTo } as never));
    await open();
    await type("same b");
    await press("Enter");
    expect(switchTo).toHaveBeenCalledWith("b");
    expect(openTabIn).toHaveBeenCalledWith({ connection: "b", feature: "sessions", project: "default" }, { kind: "session", sessionId: "s9" }, "left");
    expect(usePalette.getState().open).toBe(false);
  });

  it("says so and does nothing else when it went away or became another before Enter", async () => {
    await serve([connection("a"), view([session("s1"), session("s2")])]);
    const openTabIn = vi.fn();
    act(() => useApp.setState({ openTabIn } as never));
    await open();
    await type("s1");
    await update([session("s2")]);
    await press("Enter");
    expect(status()).toContain("s1 is no longer there. Nothing was done.");
    await type("s2");
    // The same name and ID, started anew.
    await update([session("s2", { created_at: 999 })]);
    await press("Enter");
    expect(status()).toContain("s2 has changed since it was listed. Nothing was done");
    expect(openTabIn).not.toHaveBeenCalled();
    await press("Enter");
    expect(openTabIn).toHaveBeenCalledOnce();
  });

  it("keeps the chosen row chosen, and in its place, while others come and go", async () => {
    await serve([connection("a"), view([session("ab"), session("ac")])]);
    await open();
    await type("a");
    await press("ArrowDown");
    const row = chosen();
    const at = words().indexOf(row!);
    await update([session("a"), session("ab"), session("ac"), session("ad")]);
    await settle(150);
    expect(words().some((w) => w.startsWith("ad"))).toBe(true);
    expect(chosen()).toBe(row);
    expect(words().indexOf(row!)).toBe(at);
  });

  it("with no match nothing is chosen, so Enter asks nothing, and what arrives later is listed first", async () => {
    await serve([connection("a"), view([])]);
    await open();
    await type("w1");
    calls = [];
    expect(chosen()).toBeNull();
    await press("Enter");
    expect(calls).toEqual([]);
    await update([session("w1")]);
    await settle(150);
    expect(words()[0]).toContain("w1 Session");
    expect(chosen()).toBe(words()[0]);
  });

  it("an Enter which ends a composition, or is held down, runs nothing", async () => {
    await serve([connection("a"), view([session("s1")])]);
    const openTabIn = vi.fn();
    act(() => useApp.setState({ openTabIn } as never));
    await open();
    await type("s1");
    await press("Enter", { isComposing: true });
    await press("Enter", { keyCode: 229 });
    await press("Enter", { repeat: true });
    await press("Escape", { isComposing: true });
    expect(openTabIn).not.toHaveBeenCalled();
    expect(usePalette.getState().open).toBe(true);
  });

  it("offline and signed-out services show what is known, marked, and nothing of theirs runs", async () => {
    const failed = (kind: string) => ({ link: { state: "failed", failure: { kind } } }) as unknown as Partial<ConnectionView>;
    await serve([connection("a"), view([])], [connection("b"), view([session("known")], failed("unreachable"))], [connection("c"), view([session("known")], failed("token_expired"))]);
    const switchTo = vi.fn();
    act(() => useApp.setState({ switchTo } as never));
    await open();
    await type("known");
    const rows = options().filter((o) => o.textContent!.startsWith("known"));
    expect(rows).toHaveLength(2);
    for (const row of rows) expect(row.getAttribute("aria-disabled")).toBe("true");
    expect(rows.map((row) => row.textContent!.match(/service (.*)$/)?.[1]).sort()).toEqual(["can't be reached", "signed out"]);
    await press("Enter");
    expect(status()).toMatch(/b is can't be reached|b can't be reached/);
    expect(switchTo).not.toHaveBeenCalled();
    const theirs = collect().entries.map((e) => e.entry).filter((e) => e.connection === "b" || e.connection === "c");
    expect(theirs.filter((e) => e.act || e.ask)).toEqual([]);
  });
});

it("a service out of touch is marked on every row, can be gone to, and nothing is done on it", async () => {
  await serve([connection("a"), view([session("s1")], { link: { state: "reconnecting", service: { version: "1" } } } as never)]);
  act(() => useApp.setState({ selected: { a: "s1" } }));
  const all = collect().entries.map((e) => e.entry);
  expect(all.find((e) => e.name === "s1")).toMatchObject({ words: expect.stringContaining("service reconnecting"), off: undefined });
  expect(all.find((e) => e.name === "Stop s1")!.off).toContain("a is reconnecting");
});

describe("confirmations", () => {
  async function withStop() {
    await serve([connection("a"), view([session("s1")])]);
    const stop = vi.spyOn(connectionClient(useApp.getState().connections[0]), "stop").mockResolvedValue({ forced: false } as never);
    act(() => useApp.setState({ selected: { a: "s1" } }));
    await open();
    await type("stop s1");
    return stop;
  }

  it("Enter twice does not confirm; the yes button does, once", async () => {
    const stop = await withStop();
    expect(chosen()).toContain("Stop s1");
    await press("Enter");
    expect(container.textContent).toContain("Stop s1? Anything typed in its input is cleared");
    const focused = document.activeElement as HTMLButtonElement;
    expect(focused.textContent).toBe("Cancel");
    // What a browser does for Enter on a button.
    await act(async () => focused.click());
    expect(stop).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(input());

    await press("Enter");
    const yes = [...container.querySelectorAll("button")].find((b) => b.textContent === "Stop s1")!;
    await act(async () => { yes.click(); yes.click(); });
    expect(stop).toHaveBeenCalledOnce();
    expect(stop).toHaveBeenCalledWith("s1");
  });

  it("looks again at the moment of yes", async () => {
    const stop = await withStop();
    await press("Enter");
    await update([session("s1", { status: "exited" })]);
    await act(async () => [...container.querySelectorAll("button")].find((b) => b.textContent === "Stop s1")!.click());
    expect(stop).not.toHaveBeenCalled();
    expect(status()).toContain("Stop s1 is no longer there. Nothing was done.");
  });
});

describe("the keyboard", () => {
  it("returns to what had it, with its selection", async () => {
    await serve([connection("a"), view([])]);
    const box = document.createElement("textarea");
    box.value = "half a prompt";
    document.body.append(box);
    box.focus();
    box.setSelectionRange(2, 6, "backward");
    await open();
    expect(document.activeElement).toBe(input());
    await press("Escape");
    expect(document.activeElement).toBe(box);
    expect([box.selectionStart, box.selectionEnd, box.selectionDirection]).toEqual([2, 6, "backward"]);
    box.remove();
  });

  it("a key still down as the palette closes types nowhere until it is let go", async () => {
    await serve([connection("a"), view([])]);
    const box = document.createElement("textarea");
    document.body.append(box);
    box.focus();
    const heard: string[] = [];
    box.addEventListener("keydown", (e) => heard.push(e.key));
    await open();
    await act(async () => { input().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true, cancelable: true })); });
    expect(document.activeElement).toBe(box);
    const again = new KeyboardEvent("keydown", { key: "Escape", code: "Escape", repeat: true, bubbles: true, cancelable: true });
    box.dispatchEvent(again);
    expect(again.defaultPrevented).toBe(true);
    window.dispatchEvent(new KeyboardEvent("keyup", { key: "Escape", code: "Escape" }));
    box.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }));
    expect(heard).toEqual(["Escape"]);
    box.remove();
  });

  it("its key opens and closes it, but not during a composition or over a dialog", async () => {
    await serve([connection("a"), view([])]);
    const hit = (init: KeyboardEventInit = {}) => act(async () => {
      runLayoutKey(new KeyboardEvent("keydown", { key: "O", code: "KeyO", ctrlKey: true, shiftKey: true, cancelable: true, ...init }));
      window.dispatchEvent(new KeyboardEvent("keyup", { code: "KeyO" }));
    });
    await hit({ isComposing: true });
    expect(usePalette.getState().open).toBe(false);
    const other = document.createElement("dialog");
    other.setAttribute("open", "");
    document.body.append(other);
    await hit();
    expect(usePalette.getState().open).toBe(false);
    other.remove();
    await hit();
    expect(usePalette.getState().open).toBe(true);
    await hit();
    expect(usePalette.getState().open).toBe(false);
  });

  it("the roles say what is listed, how many and which is chosen", async () => {
    await serve([connection("a"), view([session("s1"), session("s2")])]);
    await open();
    await type("s");
    expect(input().getAttribute("aria-controls")).toBe(container.querySelector("[role=listbox]")!.id);
    const active = () => document.getElementById(input().getAttribute("aria-activedescendant")!)!;
    expect(active().getAttribute("aria-posinset")).toBe("1");
    expect(active().getAttribute("aria-setsize")).toBe(String(options().length));
    await press("End");
    expect(active()).toBe(options().at(-1));
    await press("ArrowDown");
    expect(active()).toBe(options()[0]);
    expect(status()).toMatch(/^\d+ results/);
  });
});

describe("a plugin's entries", () => {
  const original = UI_PLUGINS.relay.palette;
  afterEach(() => { UI_PLUGINS.relay = { ...UI_PLUGINS.relay, palette: original }; });
  const give = (items: () => PaletteItem[]) => { UI_PLUGINS.relay = { ...UI_PLUGINS.relay, palette: { items } }; };

  it("show only where it is enabled, and one that throws takes no other with it", async () => {
    give(() => [{ id: "x", kind: "Thing", name: "thing of relay", act: () => undefined }]);
    await serve([connection("a"), view([session("s1")])]);
    expect(collect().entries.some((e) => e.entry.name === "thing of relay")).toBe(true);
    await serve([connection("a"), view([session("s1")], { plugins: [] })]);
    expect(collect().entries.some((e) => e.entry.name === "thing of relay")).toBe(false);
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    give(() => { throw new Error("broken"); });
    await serve([connection("a"), view([session("s1")])]);
    expect(collect().entries.some((e) => e.entry.name === "s1")).toBe(true);
  });

  it("a lookup goes nowhere once the person has typed on", async () => {
    let answer!: (to: string) => void;
    let signal!: AbortSignal;
    give(() => [{ id: "w", kind: "Worker", name: "W9", find: (s) => { signal = s; return new Promise((r) => { answer = r; }); } }]);
    await serve([connection("a"), view([])]);
    await open();
    await type("w9");
    await press("Enter");
    expect(words()[0]).toContain("Asking the service");
    await type("w");
    expect(signal.aborted).toBe(true);
    await act(async () => answer("W9 left nothing"));
    expect(status()).not.toContain("left nothing");
  });
});

it("takes 2,000 sessions in, and every key typed, without a wait", async () => {
  await serve([connection("a"), view(Array.from({ length: 2000 }, (_, i) => session(`s${i}`, { display_name: `Fix the login page ${i}` })))]);
  const start = performance.now();
  collect();
  console.info(`2,000 sessions gathered in ${(performance.now() - start).toFixed(1)} ms`);
  await open();
  await type("login 19");
  expect(options().length).toBeLessThanOrEqual(101);
  expect(words()[0]).toContain("login page 19");
});
