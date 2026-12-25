import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session } from "../api/client";
import type { Connection } from "../connections";
import { connectionClient, useApp } from "../store";
import { MAX_TERMINALS, poolCounts } from "../terminal/pool";
import { connectTerminal, PAUSE_DELAY_MS } from "../terminal/transport";
import { platform } from "../platform";
import { MainArea } from "./MainArea";
import { SIGNED_OUT } from "../connections";
import { saveSettings, loadSettings } from "../settings";
import { TerminalView } from "../terminal/TerminalView";
import { AreaHidden } from "../terminal/areaHidden";

/** Everything the fake terminals, renderers, observers and sockets have open, to check it all goes. */
const world = vi.hoisted(() => ({
  terminals: [] as any[],
  live: 0,
  webgl: 0,
  observers: new Set<object>(),
  watching: 0,
  cols: 120,
  clipboard: [] as { writeText(selection: string, text: string): Promise<void> }[],
}));

vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    options: Record<string, unknown>;
    cols = 80;
    rows = 24;
    unicode = { activeVersion: "" };
    element?: HTMLElement;
    textarea?: HTMLTextAreaElement;
    selected = false;
    written: string[] = [];
    data: ((data: string) => void)[] = [];
    resized: (() => void)[] = [];
    constructor(options: Record<string, unknown>) {
      // As the real one: a change of disableStdin, and nothing else, sets the textarea's readOnly.
      this.options = new Proxy<Record<string, unknown>>({ disableStdin: false, ...options }, {
        set: (target, name, value) => {
          const changed = target[name as string] !== value;
          target[name as string] = value;
          if (changed && name === "disableStdin" && this.textarea) this.textarea.readOnly = !!value;
          return true;
        },
      });
      world.terminals.push(this);
      world.live++;
    }
    open(parent: HTMLElement) {
      this.element = document.createElement("div");
      this.textarea = document.createElement("textarea");
      this.textarea.readOnly = !!this.options.disableStdin;
      this.element.append(this.textarea);
      parent.append(this.element);
    }
    loadAddon(addon: { activate?(t: unknown): void }) { addon.activate?.(this); }
    focus() { this.textarea?.focus(); }
    blur() { this.textarea?.blur(); }
    write(data: Uint8Array, parsed?: () => void) {
      if (data.length) this.written.push(new TextDecoder().decode(data));
      if (parsed) queueMicrotask(parsed);
    }
    reset() { this.written = []; }
    resize(cols: number, rows: number) { this.cols = cols; this.rows = rows; this.resized.forEach((r) => r()); }
    refresh() {}
    clearTextureAtlas() {}
    hasSelection() { return this.selected; }
    clearSelection() { this.selected = false; }
    getSelection() { return ""; }
    attachCustomKeyEventHandler() {}
    onData(listener: (data: string) => void) { this.data.push(listener); return { dispose: () => {} }; }
    onBinary() { return { dispose: () => {} }; }
    onResize(listener: () => void) { this.resized.push(listener); return { dispose: () => {} }; }
    dispose() { world.live--; this.element?.remove(); }
  },
}));
vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    terminal: any;
    activate(terminal: unknown) { this.terminal = terminal; }
    fit() { if (this.terminal.element?.isConnected && this.terminal.cols !== world.cols) this.terminal.resize(world.cols, 40); }
  },
}));
vi.mock("@xterm/addon-webgl", () => ({
  WebglAddon: class {
    activate() { world.webgl++; }
    onContextLoss() {}
    dispose() { world.webgl--; }
  },
}));
vi.mock("@xterm/addon-search", () => ({
  SearchAddon: class {
    terminal: any;
    /** The text whose matches are marked. As the real one, a match is also selected. */
    marked = "";
    private report?: (matches: { resultIndex: number; resultCount: number }) => void;
    activate(terminal: any) { this.terminal = terminal; terminal.search = this; }
    onDidChangeResults(report: any) { this.report = report; return { dispose: () => {} }; }
    findNext(query: string) { this.marked = query; this.terminal.selected = true; this.report?.({ resultIndex: 0, resultCount: 3 }); }
    findPrevious(query: string) { this.findNext(query); }
    clearDecorations() { this.marked = ""; }
  },
}));
vi.mock("@xterm/addon-clipboard", () => ({
  ClipboardAddon: class { constructor(_: unknown, provider: any) { world.clipboard.push(provider); } },
}));
vi.mock("@xterm/addon-unicode11", () => ({ Unicode11Addon: class {} }));
vi.mock("@xterm/addon-web-links", () => ({ WebLinksAddon: class {} }));
vi.mock("../theme/apply", async (original) => {
  const real = await original<typeof import("../theme/apply")>();
  return { ...real, watchTerminal: () => { world.watching++; return () => { world.watching--; }; } };
});

class Socket {
  static OPEN = 1;
  static all: Socket[] = [];
  readyState = 0;
  binaryType = "";
  onopen?: () => void;
  onmessage?: (event: MessageEvent) => void;
  onclose?: (event: CloseEvent) => void;
  sent: (string | Uint8Array)[] = [];
  constructor(readonly url: string) { Socket.all.push(this); }
  get session() { return decodeURIComponent(this.url.match(/sessions\/([^/]+)\/terminal/)![1]); }
  send(data: string | Uint8Array) { this.sent.push(data); }
  close(code = 1000) {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.onclose?.(new CloseEvent("close", { code }));
  }
  open() {
    this.readyState = 1;
    this.onopen?.();
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "ready", input_protocol: 1 }) }));
  }
  text(value: object) { this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(value) })); }
  resizes() { return this.sent.filter((d): d is string => typeof d === "string" && d.includes('"resize"')); }
  typed() { return this.sent.filter((d) => typeof d !== "string").map((d) => new TextDecoder().decode(d as Uint8Array)); }
}

const open = () => Socket.all.filter((s) => s.readyState !== 3);
const socketsOf = (session: string) => open().filter((s) => s.session === session);

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", { configurable: true, get() { return this.isConnected ? 800 : 0; } });
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", { configurable: true, get() { return this.isConnected ? 600 : 0; } });
});
afterAll(() => {
  delete (HTMLElement.prototype as any).offsetWidth;
  delete (HTMLElement.prototype as any).offsetHeight;
});

let tickets: string[] = [];
const files = new Map<string, any>();
/** Layout reads held back until released. */
let held: (() => void)[] | null = null;
let host: HTMLDivElement;
let root: Root;
let n = 0;

const flush = async () => {
  await act(async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0)); });
};

beforeEach(async () => {
  tickets = [];
  Socket.all = [];
  files.clear();
  held = null;
  world.terminals.length = 0;
  world.clipboard.length = 0;
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("ResizeObserver", class {
    observe(element: Element) { if (element.classList.contains("terminal-root")) world.observers.add(this); }
    disconnect() { world.observers.delete(this); }
  });
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  Object.defineProperty(document, "fonts", { configurable: true, value: { ready: Promise.resolve(), load: () => Promise.resolve([]) } });
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const { pathname } = new URL(url);
    if (pathname.endsWith("/auth/ticket")) {
      tickets.push(JSON.parse(String(init.body)).session_id);
      return new Response(JSON.stringify({ ticket: "once" }));
    }
    const project = pathname.match(/\/ui\/layout\/project\/([^/]+)$/)?.[1];
    if (!project) return new Response("{}", { status: 404 });
    if (init.method === "POST") {
      files.set(`${new URL(url).origin}/${project}`, JSON.parse(String(init.body)));
      return new Response(null, { status: 204 });
    }
    if (held) await new Promise<void>((resolve) => held!.push(resolve));
    const found = files.get(`${new URL(url).origin}/${project}`);
    return found ? new Response(JSON.stringify(found)) : new Response(null, { status: 204 });
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  act(() => root.unmount());
  for (const c of useApp.getState().connections) useApp.getState().removeConnection(c.id);
  await flush();
  host.remove();
  // Everything goes with the connections: nothing carries to the next test.
  expect([world.live, world.webgl, world.observers.size, world.watching, open().length]).toEqual([0, 0, 0, 0, 0]);
  expect(poolCounts()).toEqual({ held: 0, terminals: 0, bound: 0 });
  vi.unstubAllGlobals();
});

const row = (id: string, extra: Partial<Session> = {}) =>
  ({ id, display_name: id, managed: true, attachable: true, status: "running", created_at: 1, description: "", cwd: "/w", ...extra }) as Session;

/** A connection whose sessions are all listed, showing Sessions. */
function connect(sessions: Session[]) {
  const id = `t${++n}`;
  const connection = { id, url: `http://t${n}.test`, label: id, token: "token" } as Connection;
  useApp.setState((s) => ({
    connections: [...s.connections, connection],
    activeId: id,
    features: { ...s.features, [id]: "sessions" as never },
    link: { state: "connected", service: {} as never },
    plugins: [],
    pluginsLoaded: true,
  }));
  // As on a real connect, the client is there before the sessions are listed.
  connectionClient(connection);
  list(id, sessions);
  return connection;
}

/** What the events socket would make of the store. */
function list(id: string, sessions: Session[]) {
  const map = Object.fromEntries(sessions.map((s) => [s.id, s]));
  act(() => useApp.setState((s) => ({
    ...(s.activeId === id ? { sessions: map, sessionsLoaded: true } : {}),
    connectionViews: new Map(s.connectionViews).set(id, {
      link: { state: "connected", service: {} as never }, sessions: map, sessionState: "ready",
      updatedAt: 1, plugins: [], pluginsLoaded: true, history: { projects: {}, lookups: {}, names: {} },
    }),
  })));
}

async function mount() {
  await act(async () => { await useApp.getState().setProject("sessions", "default"); });
  await act(async () => root.render(createElement(MainArea)));
  await flush();
}

async function select(id: string, mode: "replace" | "tab" | "also" = "replace", area: "left" | "right" = "left") {
  act(() => useApp.getState().select(id, mode, area));
  await flush();
  const opening = socketsOf(id).filter((s) => s.readyState === 0);
  act(() => opening.forEach((s) => s.open()));
  await flush();
}

const shownPanes = () => [...host.querySelectorAll<HTMLElement>(".tab-pane:not([hidden])")].filter((p) => !p.closest("[hidden]"));
const terminalIn = (element: Element) => world.terminals.find((t) => element.contains(t.element));
const shown = () => terminalIn(shownPanes()[0]);

const names = (count: number) => Array.from({ length: count }, (_, i) => `s${i}`);

describe("kept terminals", () => {
  // A plugin's terminal, as a dialogue agent's, is told nothing of being on screen: its hidden area parks it.
  it("attaches no terminal in a hidden area, and parks one whose area is hidden", async () => {
    const client = connectionClient(connect([row("a")]));
    const draw = async (areaHidden: boolean) => {
      await act(async () => root.render(createElement(AreaHidden.Provider, { value: areaHidden }, createElement(TerminalView, { client, sessionId: "a", focusRequest: 0, readOnly: true }))));
      await flush();
    };
    await draw(true);
    expect([tickets, world.terminals.length]).toEqual([[], 0]);
    await draw(false);
    act(() => socketsOf("a")[0].open());
    const terminal = world.terminals[0];
    expect(host.contains(terminal.element)).toBe(true);
    await draw(true);
    expect(host.contains(terminal.element)).toBe(false);
    await draw(false);
    expect(host.contains(terminal.element)).toBe(true);
    expect([tickets, world.terminals.length]).toEqual([["a"], 1]);
  });

  it("cycling among sessions within the budget makes no new ticket, socket or xterm", async () => {
    connect(names(5).map((id) => row(id)));
    await mount();
    for (const id of names(5)) await select(id, "tab");
    expect([tickets.length, Socket.all.length, world.terminals.length]).toEqual([5, 5, 5]);
    for (let round = 0; round < 4; round++) for (const id of names(5)) await select(id);
    expect([tickets.length, Socket.all.length, world.terminals.length]).toEqual([5, 5, 5]);
    // Only the shown one draws with WebGL or is on the page.
    expect(world.webgl).toBe(1);
    expect(world.terminals.filter((t) => t.element.isConnected)).toHaveLength(1);
  });

  it("evicts the least recently shown over the budget, releasing all of it, however often it switches", async () => {
    connect(names(MAX_TERMINALS + 3).map((id) => row(id)));
    await mount();
    for (let i = 0; i < 4; i++) for (const id of names(MAX_TERMINALS + 3)) await select(id, "tab");
    expect(open()).toHaveLength(MAX_TERMINALS);
    expect([world.live, world.webgl, world.observers.size, world.watching]).toEqual([MAX_TERMINALS, 1, MAX_TERMINALS, MAX_TERMINALS]);
    expect(open().map((s) => s.session).sort()).toEqual(names(MAX_TERMINALS + 3).slice(3).sort());
    // The oldest comes back as a new one, and takes the place of the next oldest.
    const before = tickets.length;
    await select("s0");
    expect(tickets.length).toBe(before + 1);
    expect(socketsOf("s3")).toEqual([]);
    expect(open()).toHaveLength(MAX_TERMINALS);
  });

  it("never evicts a visible pane, the oldest included", async () => {
    connect(names(MAX_TERMINALS + 3).map((id) => row(id)));
    await mount();
    await select("s0", "replace", "right");
    const kept = socketsOf("s0")[0];
    for (const id of names(MAX_TERMINALS + 3).slice(1)) await select(id, "tab");
    expect(kept.readyState).toBe(1);
    expect(shownPanes()).toHaveLength(2);
    expect(open()).toHaveLength(MAX_TERMINALS);
  });

  it("opens what is visible even when that alone is over the budget, and keeps nothing hidden then", async () => {
    const connection = connect(names(MAX_TERMINALS + 1).map((id) => row(id)));
    const client = connectionClient(connection);
    const views = (count: number) => act(() => root.render(createElement("div", null, names(count).map((id) =>
      createElement(TerminalView, { key: id, client, sessionId: id, focusRequest: 0 })))));
    views(MAX_TERMINALS + 1);
    await flush();
    act(() => Socket.all.forEach((s) => s.open()));
    expect([open().length, world.live]).toEqual([MAX_TERMINALS + 1, MAX_TERMINALS + 1]);
    expect(poolCounts().bound).toBe(MAX_TERMINALS + 1);
    views(MAX_TERMINALS - 1);
    await flush();
    expect([open().length, world.live]).toEqual([MAX_TERMINALS, MAX_TERMINALS]);
  });

  it("sends no size while hidden, and sends one as a new attach would when a new view adopts it", async () => {
    const connection = connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    const socket = socketsOf("a")[0];
    const hidden = shown();
    expect(socket.resizes()).toHaveLength(1);
    await select("b", "tab");
    world.cols = 100;
    act(() => { socket.text({ type: "size", cols: 10, rows: 10 }); hidden.resize(90, 30); });
    expect(socket.resizes()).toHaveLength(1);
    await select("a");
    expect(socket.resizes()).toHaveLength(2);
    expect(JSON.parse(socket.resizes()[1])).toMatchObject({ cols: 100 });
    // A view made anew, as on coming back from another service's page, sends its size even unchanged.
    act(() => root.render(null));
    await flush();
    act(() => root.render(createElement(MainArea)));
    await flush();
    expect(socketsOf("a")[0]).toBe(socket);
    expect(socket.resizes()).toHaveLength(3);
    expect(tickets.filter((id) => id === "a")).toHaveLength(1);
    expect(connection.id).toBe(useApp.getState().activeId);
    world.cols = 120;
  });

  it("gives the keyboard to the terminal shown and no other, and hidden ones are not on the page", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    const a = shown();
    expect(document.activeElement).toBe(a.textarea);
    await select("b", "tab");
    const b = shown();
    expect(document.activeElement).toBe(b.textarea);
    expect(a.element.isConnected).toBe(false);
    a.textarea.focus();
    expect(document.activeElement).toBe(b.textarea);
    await select("a");
    expect(document.activeElement).toBe(a.textarea);
    act(() => shown().data.forEach((send: (d: string) => void) => send("x")));
    expect(socketsOf("a")[0].typed()).toEqual(["x"]);
    expect(socketsOf("b")[0].typed()).toEqual([]);
  });

  it("keeps sessions of other projects and services apart, and reuses them across both", async () => {
    const one = connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    const two = connect([row("a")]);
    await mount();
    await select("a", "tab");
    expect(open()).toHaveLength(3);
    const other = shown();
    act(() => useApp.getState().switchTo(one.id));
    list(one.id, [row("a"), row("b")]);
    await select("a");
    expect(shown()).not.toBe(other);
    expect(other.element.isConnected).toBe(false);
    expect(open()).toHaveLength(3);
    expect(tickets).toHaveLength(3);
    act(() => useApp.getState().removeConnection(two.id));
    expect(open()).toHaveLength(2);
    expect(world.live).toBe(2);
  });

  it("drops a parked terminal whose session ends or is replaced under its ID", async () => {
    const { id } = connect([row("a"), row("b"), row("c")]);
    await mount();
    for (const s of ["a", "b", "c"]) await select(s, "tab");
    const old = socketsOf("a")[0];
    list(id, [row("a", { created_at: 2 }), row("c")]);
    await flush();
    expect(old.readyState).toBe(3);
    expect(socketsOf("b")).toEqual([]);
    expect(world.live).toBe(1);
    await select("a");
    expect(socketsOf("a")).toHaveLength(1);
    expect(tickets.filter((s) => s === "a")).toHaveLength(2);
  });

  it("keeps shown and parked terminals when a session's title and usage arrive after it", async () => {
    const connection = connect([row("a"), row("b")]);
    await mount();
    await select("a");
    const a = shown();
    await select("b");
    const b = shown();
    const late = { ai_title: "Named", session_id: "c1", token_usage: { input_tokens: 5 } } as Partial<Session>;
    list(connection.id, [row("a", late), row("b", late)]);
    await flush();
    expect([shown(), socketsOf("a").length, socketsOf("b").length]).toEqual([b, 1, 1]);
    await select("a");
    expect([shown(), tickets]).toEqual([a, ["a", "b"]]);
  });

  it("forgets a session whose tab is closed, but keeps one its tab switched from", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a");
    await select("b");
    expect(open()).toHaveLength(2);
    act(() => useApp.getState().closeActiveTab());
    await flush();
    expect(open()).toEqual([]);
    expect([world.live, world.observers.size, world.watching]).toEqual([0, 0, 0]);
  });

  it("drops a parked terminal whose socket drops, without retrying until it is shown", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    act(() => socketsOf("a")[0].close(1006));
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    expect(tickets).toHaveLength(2);
    expect(world.live).toBe(1);
    await select("a");
    expect(tickets).toHaveLength(3);
    expect(shownPanes()[0].querySelector(".terminal")!.getAttribute("data-status")).toBe("live");
  });

  it("shows a parked terminal that was detached as detached, and attaches only when asked", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    const socket = socketsOf("a")[0];
    act(() => { socket.text({ type: "closed", reason: "detached" }); socket.close(); });
    await select("a");
    expect(shownPanes()[0].querySelector(".terminal")!.getAttribute("data-status")).toBe("detached");
    expect(tickets).toHaveLength(2);
    act(() => [...shownPanes()[0].querySelectorAll("button")].find((b) => b.textContent === "Attach again")!.click());
    await flush();
    expect(tickets).toHaveLength(3);
  });

  it("opens a socket anew for an xterm when only SDK input has used it, as tmux would not resend its modes", async () => {
    const connection = connect([row("a")]);
    await mount();
    const transport = await connectTerminal(connectionClient(connection), "a");
    const first = transport.socket as unknown as Socket;
    first.open();
    first.onmessage?.(new MessageEvent("message", { data: new ArrayBuffer(4) }));
    transport.keepAfterInput = true;
    await select("a");
    expect(first.readyState).toBe(3);
    expect(socketsOf("a")).toHaveLength(1);
  });

  it("bounds sockets kept after SDK input", async () => {
    const connection = connect(names(MAX_TERMINALS + 2).map((id) => row(id)));
    await mount();
    const client = connectionClient(connection);
    for (const id of names(MAX_TERMINALS + 2)) {
      const transport = await connectTerminal(client, id);
      const socket = transport.socket as unknown as Socket;
      socket.open();
      const sending = transport.input("hi", false, 0, () => {});
      await flush();
      const frame = JSON.parse(socket.sent.at(-1) as string);
      socket.text({ type: "input-ack", id: frame.id, status: "accepted" });
      await sending;
    }
    expect(open().map((s) => s.session)).toEqual(names(MAX_TERMINALS + 2).slice(2));
  });

  const answer = (socket: Socket) => socket.text({ type: "input-ack", id: JSON.parse(socket.sent.filter((d) => typeof d === "string" && d.includes('"input"')).at(-1) as string).id, status: "accepted" });

  it.each(["no xterm", "a parked xterm"])("never evicts a socket with input on its way and %s", async (kind) => {
    const connection = connect(names(MAX_TERMINALS + 2).map((id) => row(id)));
    await mount();
    if (kind === "a parked xterm") await select("s0", "tab");
    const transport = await connectTerminal(connectionClient(connection), "s0");
    const socket = transport.socket as unknown as Socket;
    if (socket.readyState === 0) socket.open();
    const first = transport.input("hi", false, 0, () => {}, undefined, true);
    await flush();
    answer(socket);
    await first;
    const second = transport.input("more", false, 0, () => {}, undefined, true);
    await flush();
    for (const id of names(MAX_TERMINALS + 2).slice(1)) await select(id, "tab");
    expect(socket.readyState).toBe(1);
    answer(socket);
    await second;
    expect(open()).toHaveLength(MAX_TERMINALS);
  });

  it("releases parked terminals as the page is left", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    act(() => { window.dispatchEvent(new Event("pagehide")); });
    expect(world.live).toBe(1);
    expect(socketsOf("a")).toEqual([]);
  });

  it("reuses both terminals of a session split over two areas", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("a", "also", "right");
    const built = world.terminals.length;
    expect(shownPanes()).toHaveLength(2);
    act(() => root.render(null));
    act(() => root.render(createElement(MainArea)));
    await flush();
    expect(world.terminals).toHaveLength(built);
    expect(shownPanes()).toHaveLength(2);
    expect(tickets).toHaveLength(1);
  });

  it("draws a project gone back to before its file is read, and shows none of another's, however fast", async () => {
    const { id, url } = connect([row("a", { project: "one" }), row("b", { project: "two" })]);
    const view = (session: string) => ({
      version: 1,
      "mid-panel": { left: { open: true, tabs: [{ id: "tab", content: { kind: "session", sessionId: session } }], active: "tab" } },
    });
    files.set(`${url}/one`, view("a"));
    files.set(`${url}/two`, view("b"));
    act(() => useApp.setState({ plugins: [{ id: "dialogue", state: "enabled", ui: ["feature"] }] as never, features: { [id]: "plugin:dialogue" as never } }));
    await act(async () => root.render(createElement(MainArea)));
    const goTo = (project: string) => act(() => { void useApp.getState().setProject("plugin:dialogue", project); });
    const openSockets = () => act(() => Socket.all.filter((s) => s.readyState === 0).forEach((s) => s.open()));
    const onScreen = () => shownPanes().map((pane) => terminalIn(pane));
    for (const project of ["one", "two"]) {
      goTo(project);
      await flush();
      openSockets();
    }
    const two = onScreen()[0];
    goTo("one");
    await flush();
    const one = onScreen()[0];

    held = [];
    for (let i = 0; i < 6; i++) {
      // Both tabs are "tab": nothing of the project left may stay under it.
      const [project, mine, other] = i % 2 ? ["one", one, two] : ["two", two, one];
      goTo(project as string);
      expect(onScreen()).toEqual([mine]);
      expect((other as any).element.isConnected).toBe(false);
      expect(host.querySelectorAll(".tab-pane")).toHaveLength(1);
      expect(document.activeElement).toBe((mine as any).textarea);
    }
    expect(tickets).toEqual(["a", "b"]);
    const waiting = held.splice(0);
    held = null;
    waiting.forEach((r) => r());
    await flush();
    expect(onScreen()).toEqual([one]);
    expect(world.terminals).toHaveLength(2);
  });

  it("never gives a watched terminal to a typed one, or the other way", async () => {
    const connection = connect([row("a")]);
    const client = connectionClient(connection);
    const show = async (readOnly: boolean | null) => {
      act(() => root.render(readOnly === null ? null : createElement(TerminalView, { key: String(readOnly), client, sessionId: "a", focusRequest: 0, readOnly })));
      await flush();
      act(() => Socket.all.filter((s) => s.readyState === 0).forEach((s) => s.open()));
      return world.terminals.find((t) => t.element?.isConnected);
    };
    const watched = await show(true);
    const typed = await show(false);
    expect(typed).not.toBe(watched);
    expect(open().map((s) => s.url.includes("readonly=true"))).toEqual([true, false]);
    expect(await show(true)).toBe(watched);
    act(() => { watched.data.forEach((send: (d: string) => void) => send("x")); watched.resize(10, 10); });
    expect([open()[0].typed(), open()[0].resizes()]).toEqual([[], []]);
    expect(tickets).toHaveLength(2);
  });

  it("keeps nothing through a sign-out, and takes a new ticket after signing in", async () => {
    const { id } = connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    act(() => useApp.getState().updateConnection(id, SIGNED_OUT));
    await flush();
    expect([open().length, world.live]).toEqual([0, 0]);
    act(() => useApp.getState().updateConnection(id, { token: "again" }));
    connectionClient(useApp.getState().connections.find((c) => c.id === id)!);
    act(() => useApp.setState({ link: { state: "connected", service: {} as never } }));
    list(id, [row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    expect(tickets.filter((s) => s === "a")).toHaveLength(2);
  });

  it("builds another terminal on a new socket when its drawing settings change", async () => {
    connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    await select("b", "tab");
    const before = socketsOf("a")[0];
    const settings = loadSettings();
    saveSettings({ ...settings, fontSize: settings.fontSize + 1 });
    await select("a");
    expect(before.readyState).toBe(3);
    expect(socketsOf("a")).toHaveLength(1);
    saveSettings(settings);
  });
});

describe("a terminal parked and shown again", () => {
  type Props = Partial<Parameters<typeof TerminalView>[0]>;
  /** One view of session "a", or none: going to none parks its terminal. */
  async function view() {
    const client = connectionClient(connect([row("a")]));
    const keyboard = { current: null as ((data: string) => boolean) | null };
    const draw = async (props: Props | null) => {
      await act(async () => root.render(props && createElement(TerminalView, { client, sessionId: "a", focusRequest: 0, keyboard, ...props })));
      await flush();
      act(() => open().filter((s) => s.readyState === 0).forEach((s) => s.open()));
      await flush();
    };
    await draw({});
    const terminal = world.terminals[0];
    const press = (data: string) => act(() => terminal.data.forEach((send: (d: string) => void) => send(data)));
    const typed = () => socketsOf("a").flatMap((s) => s.typed());
    /** A plugin's input, which the service acknowledges if it was let through. */
    const plugin = async () => {
      const transport = await connectTerminal(client, "a");
      const socket = transport.socket as unknown as Socket;
      if (socket.readyState === 0) socket.open();
      const frames = () => socket.sent.filter((d): d is string => typeof d === "string" && d.includes('"input"'));
      const before = frames().length;
      const sending = transport.input("hi", false, 0, () => {}, undefined, true).then(() => "accepted", (e) => String(e.message));
      await flush();
      if (frames().length > before) socket.text({ type: "input-ack", id: JSON.parse(frames().at(-1)!).id, status: "accepted" });
      return sending;
    };
    /** Keys go nowhere while there is no view. */
    const unreachable = async () => {
      expect(terminal.element.isConnected).toBe(false);
      expect(keyboard.current).toBeNull();
      terminal.textarea.focus();
      expect(document.activeElement).not.toBe(terminal.textarea);
    };
    return { draw, terminal, press, typed, plugin, keyboard, unreachable };
  }

  it.each<[string, Props]>([
    ["locked by its owner", { protectedInput: true, typing: false }],
    ["taken by a plugin", { typing: false }],
    ["exited", { locked: true }],
  ])("takes no key while %s, and types again once free", async (_, props) => {
    const { draw, terminal, press, typed, keyboard, unreachable } = await view();
    await draw(null);
    await unreachable();
    await draw(props);
    expect(world.terminals).toHaveLength(1);
    press("x");
    press("\r");
    expect(typed()).toEqual([]);
    expect(document.activeElement).not.toBe(terminal.textarea);
    // An input bar's keys go through `keyboard`, which only a lock refuses.
    if (props.protectedInput || props.locked) expect(keyboard.current!("k")).toBe(false);
    if (!props.locked) expect(terminal.textarea.readOnly).toBe(true);
    expect(typed()).toEqual([]);
    await draw(null);
    await draw({});
    press("y");
    expect(typed()).toEqual(["y"]);
    expect(terminal.textarea.readOnly).toBe(false);
    expect(document.activeElement).toBe(terminal.textarea);
  });

  it.each<[string, Props]>([
    ["is locked by its owner", { protectedInput: true, typing: false }],
    ["is taken by a plugin", { typing: false }],
    ["has exited", { locked: true }],
  ])("takes no key once shown if its session %s while its pane is hidden, and types again if that ends there", async (_, props) => {
    const { draw, terminal, press, typed } = await view();
    await draw({ visible: false });
    await draw({ visible: false, ...props });
    await draw(props);
    press("x");
    expect(typed()).toEqual([]);
    if (!props.locked) expect(terminal.textarea.readOnly).toBe(true);
    await draw({ visible: false, ...props });
    await draw({ visible: false });
    await draw({});
    press("y");
    expect(typed()).toEqual(["y"]);
    expect([terminal.textarea.readOnly, terminal.options.disableStdin]).toEqual([false, false]);
    expect(world.terminals).toHaveLength(1);
  });

  it.each<[string, Props]>([
    ["locked by its owner", { protectedInput: true, typing: false }],
    ["taken by a plugin", { typing: false }],
  ])("stays closed to keys as the agent of a session %s is found running", async (_, props) => {
    const { draw, terminal, press, typed } = await view();
    // Until its agent is found, a session just started is listed as exited.
    await draw({ ...props, locked: true });
    expect(terminal.textarea.readOnly).toBe(true);
    await draw(props);
    expect([terminal.textarea.readOnly, terminal.textarea.getAttribute("inputmode")]).toEqual([true, "none"]);
    press("x");
    expect(typed()).toEqual([]);
    await draw({});
    expect([terminal.textarea.readOnly, terminal.textarea.getAttribute("inputmode")]).toEqual([false, null]);
    press("y");
    expect(typed()).toEqual(["y"]);
  });

  it("keeps an exited or watched terminal read-only, however its input is taken", async () => {
    const { draw, terminal } = await view();
    await draw({ locked: true, typing: false });
    await draw({ locked: true });
    expect(terminal.textarea.readOnly).toBe(true);
    await draw({});
    expect(terminal.textarea.readOnly).toBe(false);
    await draw(null);
    await draw({ readOnly: true });
    expect(world.terminals.at(-1).textarea.readOnly).toBe(true);
  });

  it("keeps a draft, which refuses a plugin's input until it is sent", async () => {
    const { draw, press, typed, plugin } = await view();
    press("dra");
    await draw(null);
    expect(await plugin()).toContain("draft");
    await draw({});
    expect(await plugin()).toContain("draft");
    press("\r");
    expect(typed()).toEqual(["dra", "\r"]);
    expect(await plugin()).toBe("accepted");
  });

  it("keeps copy mode, which refuses a plugin's input until it is left", async () => {
    const { draw, press, plugin } = await view();
    press("\x1b[<64;1;1M");
    await draw(null);
    expect(await plugin()).toContain("copy mode");
    await draw({});
    expect(await plugin()).toContain("copy mode");
    press("q");
    expect(await plugin()).toBe("accepted");
  });

  it("lets a selection own input only while it can be seen", async () => {
    const { draw, terminal, plugin } = await view();
    terminal.selected = true;
    expect(await plugin()).toContain("selection");
    await draw({ visible: false });
    expect(await plugin()).toBe("accepted");
    // The same pane shown again keeps it, and it owns input again.
    await draw({});
    expect(terminal.selected).toBe(true);
    expect(await plugin()).toContain("selection");
    await draw(null);
    expect(await plugin()).toBe("accepted");
    // A new view starts with none.
    await draw({});
    expect(terminal.selected).toBe(false);
    expect(await plugin()).toBe("accepted");
  });

  it("does the same for a pane hidden in its own project", async () => {
    const connection = connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    const a = shown();
    a.selected = true;
    await select("b", "tab");
    const transport = await connectTerminal(connectionClient(connection), "a");
    const sending = transport.input("hi", false, 0, () => {}, undefined, true).then(() => "accepted", (e) => String(e.message));
    await flush();
    const socket = socketsOf("a")[0];
    socket.text({ type: "input-ack", id: JSON.parse(socket.sent.at(-1) as string).id, status: "accepted" });
    expect(await sending).toBe("accepted");
  });

  it("does not let a hidden terminal replace the clipboard", async () => {
    const copy = vi.spyOn(platform, "copyText").mockResolvedValue();
    const { draw } = await view();
    await draw(null);
    await world.clipboard[0].writeText("", "hidden");
    expect(copy).not.toHaveBeenCalled();
    await draw({});
    await world.clipboard[0].writeText("", "seen");
    expect(copy.mock.calls).toEqual([["seen"]]);
    copy.mockRestore();
  });

  it("drops a copy that comes with the catch-up after a pause, and keeps one after it", async () => {
    const copy = vi.spyOn(platform, "copyText").mockResolvedValue();
    const { draw } = await view();
    const socket = socketsOf("a")[0];
    socket.text({ type: "ready", input_protocol: 1, output_protocol: 1 });
    await draw(null);
    await act(() => new Promise((resolve) => setTimeout(resolve, PAUSE_DELAY_MS + 50)));
    expect(socket.sent).toContain(JSON.stringify({ type: "pause" }));
    await draw({});
    const resume = socket.sent.filter((d): d is string => typeof d === "string").map((d) => JSON.parse(d)).find((d) => d.type === "resume");
    expect(resume).toMatchObject({ type: "resume" });
    await world.clipboard[0].writeText("", "held back");
    expect(copy).not.toHaveBeenCalled();
    socket.text({ type: "caught-up", id: resume.id });
    await flush();
    await world.clipboard[0].writeText("", "after");
    expect(copy.mock.calls).toEqual([["after"]]);
    copy.mockRestore();
  });

  const searchFor = async (query: string) => {
    act(() => host.querySelector<HTMLButtonElement>(".terminal-search-open")!.click());
    const input = shownInput();
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, query);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
  };
  const shownInput = () => host.querySelector<HTMLInputElement>('input[aria-label="Search terminal"]')!;
  const count = () => host.querySelector('.pane-search [role="status"]')?.textContent;

  it("shows nothing of an earlier view's search, nor lets its match own input", async () => {
    const { draw, terminal, plugin, press, typed } = await view();
    await searchFor("needle");
    expect([terminal.search.marked, count()]).toEqual(["needle", "1 of 3"]);
    await draw(null);
    expect(terminal.search.marked).toBe("");
    await draw({});
    expect([terminal.search.marked, terminal.selected, shownInput(), count()]).toEqual(["", false, null, undefined]);
    expect(await plugin()).toBe("accepted");
    press("z");
    expect(typed().at(-1)).toBe("z");
  });

  it.each(["open", "closed"])("comes back to its own pane with the search form %s as it was", async (form) => {
    const connection = connect([row("a"), row("b")]);
    await mount();
    await select("a", "tab");
    const a = shown();
    await searchFor("needle");
    if (form === "closed") {
      act(() => host.querySelector<HTMLButtonElement>('[aria-label="Close search"]')!.click());
      await flush();
    }
    await select("b", "tab");
    expect(a.search.marked).toBe("");
    await select("a");
    const pane = shownPanes()[0];
    expect(a.search.marked).toBe(form === "open" ? "needle" : "");
    expect(pane.querySelector('.pane-search [role="status"]')?.textContent).toBe(form === "open" ? "1 of 3" : undefined);
    expect(connection.id).toBe(useApp.getState().activeId);
  });
});
