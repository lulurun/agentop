import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Connection } from "./connections";
import { openHostFor, openFile, selectDialogue } from "./plugins/dialogue/state";
import { openProject } from "./plugins/relay/index";
import { UI_PLUGINS } from "./plugins/registry";
import { currentFeature, layoutIn, layoutOf, panelsOf, parseLayouts, selectedId, splitOf, tabSession, useApp, widthsOf } from "./store";
import { areasOf, type TabContent } from "./tabs";

const RELAY = "plugin:relay" as const;
const DIALOGUES = "plugin:dialogue" as const;
/** The core's per-project layouts, on a project feature without fixed tabs: Relay's own are tested below. */
const LAYOUT = DIALOGUES;

/** Each connection's service: its projects' layout.json files, and replies held back when asked. */
const services = new Map<string, Map<string, unknown>>();
const requests: string[] = [];
/** Services older than panel widths, whose check refuses them. */
const olderService = new Set<string>();
let holdReads: ((url: string) => boolean) | null = null;
/** Any other request held back, by `METHOD origin/path`. */
let holdRequests: ((request: string) => boolean) | null = null;
let failReads = false;
const held: (() => void)[] = [];
/** Each service's sessions, for `GET /sessions` and the dialogue Host route. */
const rows = new Map<string, Record<string, unknown>[]>();

function serviceAt(url: string) {
  if (!services.has(url)) services.set(url, new Map());
  return services.get(url)!;
}

beforeEach(() => {
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const { origin, pathname } = new URL(url);
    const method = init?.method ?? "GET";
    const match = pathname.match(/^\/api\/v3\/ui\/layout\/project\/([^/]+)$/);
    requests.push(`${method} ${origin}${pathname}`);
    if (!match) {
      if (holdRequests?.(`${method} ${origin}${pathname}`)) await new Promise<void>((resolve) => held.push(resolve));
      const listed = rows.get(origin) ?? [];
            const host = pathname.match(/^\/api\/v3\/plugin\/dialogue\/dialogues\/([^/]+)\/host$/);
      const found = host && listed.find((r) => r.project === decodeURIComponent(host[1]));
      if (method === "POST" && found) return new Response(JSON.stringify(found), { status: 202 });
      return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
    }
    const files = serviceAt(origin);
    const project = decodeURIComponent(match[1]);
    if (method === "POST") {
      const body = JSON.parse(String(init.body));
      if (olderService.has(origin) && (body["left-panel"].width ?? body["right-panel"].width ?? body["mid-panel"].split) !== undefined) {
        return new Response(JSON.stringify({ detail: "Extra inputs are not permitted" }), { status: 422 });
      }
      files.set(project, body);
      return new Response(null, { status: 204 });
    }
    if (holdReads?.(`${origin}/${project}`)) await new Promise<void>((resolve) => held.push(resolve));
    if (failReads) return new Response("{}", { status: 500 });
    const found = files.get(project);
    return found === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(found), { status: 200 });
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  holdReads = null;
  holdRequests = null;
  failReads = false;
  held.splice(0).forEach((r) => r());
  requests.length = 0;
  rows.clear();
});

let n = 0;
/** A fresh connection, so the store's per-connection memory of earlier tests doesn't count. */
function connect(feature: string = RELAY): { id: string; url: string } {
  n += 1;
  const id = `c${n}`;
  const url = `http://svc${n}.test`;
  const connection = { id, url, label: id, token: "t" } as Connection;
  useApp.setState((s) => ({
    connections: [...s.connections, connection],
    activeId: id,
    features: { ...s.features, [id]: feature as never },
    sessions: {},
    sessionsLoaded: false,
    plugins: [],
    pluginsLoaded: false,
  }));
  return { id, url };
}

const file = (path: string, sessionId = "dev-1"): TabContent => ({ kind: "file", file: { sessionId, source: "workdir", path } });
const shownFiles = () =>
  areasOf(layoutOf(useApp.getState())).flatMap(([, g]) => g.tabs.filter((t) => !t.fixed).map((t) => (t.content.kind === "file" ? t.content.file.path : t.content.kind)));
const until = async (check: () => boolean, ms = 2000) => {
  const end = Date.now() + ms;
  while (!check()) {
    if (Date.now() > end) throw new Error("timed out");
    await new Promise((r) => setTimeout(r, 5));
  }
};
const saved = (url: string, project: string) => serviceAt(new URL(url).origin).get(project) as Record<string, any> | undefined;

describe("project layouts", () => {
  it("keep each project's buffers to itself: A, then B, then A again", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("x.py"), "left");
    app().openTab(file("notes.md"), "right", "tab");
    app().focusArea(LAYOUT, "left");
    app().toggleRight();
    const before = layoutOf(app());

    await app().setProject(LAYOUT, "beta");
    expect(shownFiles()).toEqual([]);
    expect(panelsOf(app()).rightOpen).toBe(true);
    app().openTab(file("y.py"), "left");
    expect(shownFiles()).toEqual(["y.py"]);

    // Switching flushed alpha's edits to its file at once.
    expect(saved(url, "alpha")?.["mid-panel"].left.tabs[0].content.file.path).toBe("x.py");
    await app().setProject(LAYOUT, "alpha");
    expect(layoutOf(app())).toEqual(before);
    expect(shownFiles()).toEqual(["x.py", "notes.md"]);
    expect(panelsOf(app()).rightOpen).toBe(false);
    await until(() => saved(url, "beta") !== undefined);
    expect(saved(url, "beta")?.["mid-panel"].left.tabs.map((t: any) => t.content.file.path)).toEqual(["y.py"]);
  });

  it("read the file again on entry, so an edit by hand shows", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("x.py"), "left");
    await app().setProject(LAYOUT, "beta");
    const edited = structuredClone(saved(url, "alpha"))!;
    edited["mid-panel"].left.tabs[0].content.file.path = "by-hand.py";
    edited["left-panel"].open = false;
    serviceAt(new URL(url).origin).set("alpha", edited);
    await app().setProject(LAYOUT, "alpha");
    expect(shownFiles()).toEqual(["by-hand.py"]);
    expect(panelsOf(app()).leftOpen).toBe(false);
  });

  it("show the defaults for a missing or broken file, and don't write over a newer app's", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    serviceAt(new URL(url).origin).set("broken", { version: 1, "mid-panel": "nope", focused: 7 });
    await app().setProject(LAYOUT, "broken");
    expect(shownFiles()).toEqual([]);
    const newer = { version: 9, whatever: true };
    serviceAt(new URL(url).origin).set("future", newer);
    await app().setProject(LAYOUT, "future");
    app().openTab(file("x.py"), "left");
    expect(shownFiles()).toEqual(["x.py"]);
    await app().setProject(LAYOUT, "broken");
    await new Promise((r) => setTimeout(r, 450));
    expect(saved(url, "future")).toEqual(newer);
  });

  it("land a slow load on its own project, never on the one switched to meanwhile", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    serviceAt(new URL(url).origin).set("slow", {
      version: 1,
      "left-panel": { open: true },
      "mid-panel": { left: { open: true, tabs: [{ id: "s1", content: file("slow.py") }], active: "s1" }, right: { open: false, tabs: [] } },
      "right-panel": { open: true },
      focused: "left",
    });
    holdReads = (key) => key.endsWith("/slow");
    const slow = app().setProject(LAYOUT, "slow");
    await until(() => held.length === 1);
    holdReads = null;
    await app().setProject(LAYOUT, "fast");
    app().openTab(file("fast.py"), "left");
    held.splice(0).forEach((r) => r());
    await slow;
    expect(shownFiles()).toEqual(["fast.py"]);
    await app().setProject(LAYOUT, "slow");
    expect(shownFiles()).toEqual(["slow.py"]);
  });

  it("wait for the first load before taking an edit, so a project's file isn't replaced by its defaults", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    serviceAt(new URL(url).origin).set("alpha", {
      version: 1,
      "left-panel": { open: true },
      "mid-panel": { left: { open: true, tabs: [{ id: "k", content: file("kept.py") }], active: "k" }, right: { open: false, tabs: [] } },
      "right-panel": { open: true },
      focused: "left",
    });
    holdReads = () => true;
    const entering = app().setProject(LAYOUT, "alpha");
    await until(() => held.length === 1);
    app().openTab(file("new.py"), "left", "tab");
    expect(layoutOf(app()).left).toBeNull();
    holdReads = null;
    held.splice(0).forEach((r) => r());
    await entering;
    await until(() => shownFiles().length === 2);
    expect(shownFiles()).toEqual(["kept.py", "new.py"]);
  });

  it("keep an edit made while a re-entry's load is on its way, and save it over the file", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("a.py"), "left");
    await app().setProject(LAYOUT, "beta");
    holdReads = (key) => key.endsWith("/alpha");
    const entering = app().setProject(LAYOUT, "alpha");
    await until(() => held.length === 1);
    // What was shown before is shown at once, and may be changed before the file comes.
    expect(shownFiles()).toEqual(["a.py"]);
    serviceAt(new URL(url).origin).set("alpha", { ...saved(url, "alpha"), focused: "right" });
    app().openTab(file("b.py"), "left", "tab");
    holdReads = null;
    held.splice(0).forEach((r) => r());
    await entering;
    expect(shownFiles()).toEqual(["a.py", "b.py"]);
    await until(() => saved(url, "alpha")?.["mid-panel"].left.tabs.length === 2);
  });

  it("save to the service each edit was made on, after switching to another", async () => {
    const one = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("one.py"), "left");
    const two = connect(LAYOUT);
    await app().setProject(LAYOUT, "alpha");
    expect(shownFiles()).toEqual([]);
    await until(() => saved(one.url, "alpha") !== undefined);
    expect(saved(two.url, "alpha")).toBeUndefined();
    expect(requests.filter((r) => r.startsWith("PUT")).every((r) => r.includes(new URL(one.url).host))).toBe(true);
  });

  it("keep the right panel's session per project", async () => {
    connect(LAYOUT);
    const app = useApp.getState;
    useApp.setState({ sessions: { "s-a": { id: "s-a", project: "alpha" } as never, "s-b": { id: "s-b", project: "beta" } as never } });
    await app().setProject(LAYOUT, "alpha");
    app().select("s-a");
    await until(() => selectedId(app()) === "s-a");
    await app().setProject(LAYOUT, "beta");
    expect(selectedId(app())).toBeUndefined();
    app().select("s-b");
    await until(() => selectedId(app()) === "s-b");
    await app().setProject(LAYOUT, "alpha");
    expect(selectedId(app())).toBe("s-a");
  });

  it("open another project's session in that project, not the one shown", async () => {
    connect(LAYOUT);
    const app = useApp.getState;
    useApp.setState({ sessions: { "s-b": { id: "s-b", project: "beta" } as never } });
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("a.py"), "left");
    app().select("s-b");
    await until(() => app().scopes[app().activeId]?.[LAYOUT] === "beta" && areasOf(layoutOf(app())).length > 0);
    expect(layoutOf(app()).left!.tabs.map((t) => t.content.kind)).toEqual(["session"]);
    await app().setProject(LAYOUT, "alpha");
    expect(shownFiles()).toEqual(["a.py"]);
  });

  it("keep Dialogues' tabs per dialogue too", async () => {
    connect(DIALOGUES);
    const app = useApp.getState;
    const agent = (id: string): TabContent => ({ kind: "plugin", plugin: "dialogue", view: "agent", key: `${id}:a` });
    await app().setProject(DIALOGUES, "d-one");
    app().openTab(agent("d-one"), "left");
    app().openTab({ kind: "plugin", plugin: "dialogue", view: "file", key: "d-one:brief.md" }, "right", "tab");
    await app().setProject(DIALOGUES, "d-two");
    expect(areasOf(layoutOf(app()))).toEqual([]);
    await app().setProject(DIALOGUES, "d-one");
    expect(areasOf(layoutOf(app())).map(([area]) => area)).toEqual(["left", "right"]);
  });

  it("drop a restored session tab once the sessions show it has gone", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    serviceAt(new URL(url).origin).set("alpha", {
      version: 1,
      "left-panel": { open: true },
      "mid-panel": {
        left: { open: true, tabs: [{ id: "g", content: { kind: "session", sessionId: "gone" } }, { id: "l", content: { kind: "session", sessionId: "live" } }], active: "g" },
        right: { open: false, tabs: [] },
      },
      "right-panel": { open: true },
      focused: "left",
    });
    useApp.setState({ sessions: { live: { id: "live", project: "alpha" } as never }, sessionsLoaded: true });
    await app().setProject(LAYOUT, "alpha");
    expect(layoutOf(app()).left!.tabs.map((t) => t.id)).toEqual(["l"]);
    expect(layoutOf(app()).left!.active).toBe("l");
  });
});

describe("panel widths and the split", () => {
  it("are each project's own, saved in its file, and shown again on return", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().setPanelWidth("left", 340);
    app().setPanelWidth("right", 401.6);
    app().setSplit(LAYOUT, 0.3);
    expect(widthsOf(app())).toMatchObject({ leftWidth: 340, rightWidth: 402 });

    await app().setProject(LAYOUT, "beta");
    expect([widthsOf(app()).leftWidth, widthsOf(app()).rightWidth]).toEqual([undefined, undefined]);
    expect(splitOf(app(), LAYOUT)).toBeUndefined();
    app().setPanelWidth("left", 220);

    const alpha = saved(url, "alpha")!;
    expect(alpha["left-panel"]).toEqual({ open: true, width: 340 });
    expect(alpha["right-panel"]).toEqual({ open: true, width: 402 });
    expect(alpha["mid-panel"].split).toBe(0.3);
    await app().setProject(LAYOUT, "alpha");
    expect(widthsOf(app())).toMatchObject({ leftWidth: 340, rightWidth: 402 });
    expect(splitOf(app(), LAYOUT)).toBe(0.3);
    await until(() => saved(url, "beta") !== undefined);
    expect(saved(url, "beta")!["left-panel"]).toEqual({ open: true, width: 220 });
    // Sessions' own split and widths are untouched by the projects'.
    expect(splitOf(app(), "sessions")).toBeUndefined();
    expect(saved(url, "default")?.["left-panel"]?.width).toBeUndefined();
  });

  it("clamp a hand edit, ignore one that isn't a number, and write none until one is set", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    const files = serviceAt(new URL(url).origin);
    await app().setProject(LAYOUT, "plain");
    app().toggleLeft();
    await app().setProject(LAYOUT, "edited");
    expect(saved(url, "plain")!["left-panel"]).toEqual({ open: false });
    expect("split" in saved(url, "plain")!["mid-panel"]).toBe(false);

    const edited = structuredClone(saved(url, "plain"))!;
    edited["left-panel"] = { open: true, width: 5000 };
    edited["right-panel"] = { open: true, width: "wide" };
    edited["mid-panel"].split = 0.01;
    files.set("plain", edited);
    await app().setProject(LAYOUT, "plain");
    expect([widthsOf(app()).leftWidth, widthsOf(app()).rightWidth]).toEqual([800, undefined]);
    expect(splitOf(app(), LAYOUT)).toBe(0.1);
  });

  it("are left out of the file for a service older than them, rather than losing the save", async () => {
    const { url } = connect(LAYOUT);
    olderService.add(new URL(url).origin);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().openTab(file("x.py"), "left");
    app().setPanelWidth("left", 333);
    await app().setProject(LAYOUT, "beta");
    await until(() => saved(url, "alpha") !== undefined);
    expect(saved(url, "alpha")!["left-panel"]).toEqual({ open: true });
    expect(saved(url, "alpha")!["mid-panel"].left.tabs[0].content.file.path).toBe("x.py");
  });

  it("without a project are this browser's, and never reach a project's file or another connection", async () => {
    const { url } = connect(LAYOUT);
    const app = useApp.getState;
    await app().setProject(LAYOUT, "alpha");
    app().setPanelWidth("left", 300);
    await app().setProject(LAYOUT, null);
    expect(widthsOf(app()).leftWidth).not.toBe(300);
    app().setPanelWidth("left", 410);
    app().setSplit(LAYOUT, 0.7);
    expect(widthsOf(app()).leftWidth).toBe(410);
    expect(JSON.parse(localStorage.getItem("agentop.layout")!).leftWidth).toBe(410);
    expect(splitOf(app(), LAYOUT)).toBe(0.7);
    await until(() => saved(url, "alpha")?.["left-panel"].width === 300);

    const other = connect(LAYOUT);
    expect(splitOf(app(), LAYOUT)).toBeUndefined();
    await app().setProject(LAYOUT, "alpha");
    expect(widthsOf(app()).leftWidth).toBeUndefined();
    expect(saved(other.url, "alpha")).toBeUndefined();
  });
});

describe("Sessions, the default project", () => {
  it("moves this browser's old Sessions tabs into its first layout.json, and gives them to no other project", async () => {
    const { id, url } = connect("sessions");
    const app = useApp.getState;
    const old = { left: { tabs: [{ id: "o", content: file("old.py") }], active: "o" }, right: null, focused: "left" };
    useApp.setState((s) => ({ layouts: { ...s.layouts, ...parseLayouts({ [id]: { sessions: old, [LAYOUT]: old } }) } }));
    app().setFeature(LAYOUT);
    await app().setProject(LAYOUT, "alpha");
    expect(shownFiles()).toEqual([]);
    app().setFeature("sessions");
    await until(() => saved(url, "default") !== undefined);
    expect(saved(url, "default")?.["mid-panel"].left.tabs.map((t: any) => t.content.kind)).toEqual(["file"]);
    expect(shownFiles()).toEqual(["old.py"]);
    expect(app().layouts[id]?.sessions).toBeUndefined();
    expect(JSON.parse(localStorage.getItem("agentop.tabs") ?? "{}")[id]?.sessions).toBeUndefined();
  });

  it("keeps the old tabs, unsaved, when the service has no layout route", async () => {
    const { id } = connect("sessions");
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }));
    const old = { left: { tabs: [{ id: "o", content: file("old.py") }], active: "o" }, right: null, focused: "left" };
    useApp.setState((s) => ({ layouts: { ...s.layouts, ...parseLayouts({ [id]: { sessions: old } }) } }));
    useApp.getState().setFeature(LAYOUT);
    useApp.getState().setFeature("sessions");
    await until(() => !!useApp.getState().projectViews[id]?.default?.ready);
    expect(shownFiles()).toEqual(["old.py"]);
    expect(useApp.getState().layouts[id]?.sessions).toBeDefined();
  });
});

/** The kinds and plugin keys of a view's tabs, whatever is shown. */
const tabsIn = (connection: string, feature: string, project?: string) =>
  areasOf(layoutIn(useApp.getState(), { connection, feature: feature as never, project })).flatMap(([, g]) =>
    g.tabs.map((t) => (t.content.kind === "plugin" ? `${t.content.view}:${t.content.key}` : t.content.kind === "session" ? `session:${t.content.sessionId}` : t.content.kind)),
  );
const release = () => held.splice(0).forEach((r) => r());
/** The focused area's active tab of a Relay project, as `tabsIn` names it. */
const activeIn = (connection: string, project: string) => {
  const layout = layoutIn(useApp.getState(), { connection, feature: RELAY, project });
  const tab = layout[layout.focused]?.tabs.find((t) => t.id === layout[layout.focused]!.active);
  return tab?.content.kind === "plugin" ? `${tab.content.view}:${tab.content.key}` : tab?.content.kind;
};

describe("a plugin's action that waits lands only in the view it began in", () => {
  it("Dialogues: picking a dialogue, then going to Sessions before its file comes, puts no agent in Sessions", async () => {
    const { id } = connect(DIALOGUES);
    const app = useApp.getState;
    holdReads = (key) => key.endsWith("/d-slow");
    const selecting = selectDialogue("d-slow");
    await until(() => held.length === 1);
    app().setFeature("sessions");
    await until(() => !!app().projectViews[id]?.default?.ready);
    holdReads = null;
    release();
    await selecting;
    await until(() => tabsIn(id, DIALOGUES, "d-slow").length === 2);
    expect(tabsIn(id, "sessions", "default")).toEqual([]);
    expect(currentFeature(app())).toBe("sessions");
    expect(tabsIn(id, DIALOGUES, "d-slow")).toEqual(["agent:d-slow:a", "agent:d-slow:b"]);
  });

  it("Dialogues: picking another dialogue meanwhile keeps it shown, and the first one's agents stay its own", async () => {
    const { id } = connect(DIALOGUES);
    const app = useApp.getState;
    holdReads = (key) => key.endsWith("/d-slow");
    const selecting = selectDialogue("d-slow");
    await until(() => held.length === 1);
    holdReads = null;
    await selectDialogue("d-other");
    release();
    await selecting;
    await until(() => tabsIn(id, DIALOGUES, "d-slow").length === 2);
    expect(app().scopes[id]?.[DIALOGUES]).toBe("d-other");
    expect(tabsIn(id, DIALOGUES, "d-other")).toEqual(["agent:d-other:a", "agent:d-other:b"]);
    expect(shownFiles()).toEqual(["plugin", "plugin"]);
  });

  it("Dialogues: switching service meanwhile, to one with a dialogue of the same id, leaves that one alone", async () => {
    const one = connect(DIALOGUES);
    const app = useApp.getState;
    holdReads = (key) => key.endsWith("/d-same") && key.includes(new URL(one.url).host);
    const selecting = selectDialogue("d-same");
    await until(() => held.length === 1);
    holdReads = null;
    const two = connect(DIALOGUES);
    await app().setProject(DIALOGUES, "d-same");
    release();
    await selecting;
    await until(() => tabsIn(one.id, DIALOGUES, "d-same").length === 2);
    expect(tabsIn(two.id, DIALOGUES, "d-same")).toEqual([]);
    await until(() => saved(one.url, "d-same") !== undefined);
    await new Promise((r) => setTimeout(r, 450));
    expect(saved(two.url, "d-same")).toBeUndefined();
    expect(app().activeId).toBe(two.id);
  });

  it("Dialogues: a file asked for before going to Sessions opens in its dialogue, not in Sessions", async () => {
    const { id } = connect(DIALOGUES);
    const app = useApp.getState;
    holdReads = (key) => key.endsWith("/d-file");
    const opening = openFile("d-file", "deliverables/plan.md");
    await until(() => held.length === 1);
    app().setFeature("sessions");
    holdReads = null;
    release();
    await opening;
    await until(() => tabsIn(id, DIALOGUES, "d-file").length === 1);
    expect(tabsIn(id, DIALOGUES, "d-file")).toEqual(["file:d-file:deliverables/plan.md"]);
    expect(tabsIn(id, "sessions", "default")).toEqual([]);
    expect(currentFeature(app())).toBe("sessions");
  });

  it("Dialogues: Open the Host, answered after another dialogue is picked, opens it in its own dialogue", async () => {
    const { id, url } = connect(DIALOGUES);
    const app = useApp.getState;
    rows.set(new URL(url).origin, [{ id: "host-1", project: "d-mine", display_name: "Host", status: "running" }]);
    holdRequests = (r) => r.startsWith("POST") && r.endsWith("/host");
    // What the right panel's button does, with the owner it captures.
    await app().setProject(DIALOGUES, "d-mine");
    const asking = openHostFor("d-mine");
    await until(() => held.length === 1);
    await app().setProject(DIALOGUES, "d-other");
    release();
    await asking;
    await until(() => tabsIn(id, DIALOGUES, "d-mine").length === 1);
    expect(tabsIn(id, DIALOGUES, "d-mine")).toEqual(["session:host-1"]);
    expect(tabsIn(id, DIALOGUES, "d-other")).toEqual([]);
    expect(app().scopes[id]?.[DIALOGUES]).toBe("d-other");
  });

  it("Relay: the Paxton asked for after going to Sessions is made active in its project, never in Sessions", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await app().setProject(RELAY, "alpha");
    app().openTab(file("x.py"), "left");
    await app().setProject(RELAY, "beta");
    holdReads = (key) => key.endsWith("/alpha");
    const opening = openProject(id, "alpha", true);
    await until(() => held.length === 1);
    app().setFeature("sessions");
    await until(() => !!app().projectViews[id]?.default?.ready);
    holdReads = null;
    release();
    await opening;
    expect(tabsIn(id, RELAY, "alpha")).toEqual(["paxton:alpha", "file", "progress:alpha"]);
    expect(activeIn(id, "alpha")).toBe("paxton:alpha");
    expect(tabsIn(id, "sessions", "default")).toEqual([]);
    expect(currentFeature(app())).toBe("sessions");
  });

  it("Relay: picking another project meanwhile keeps it shown, and the first one's Paxton is active only there", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await app().setProject(RELAY, "alpha");
    app().openTab(file("x.py"), "left");
    await app().setProject(RELAY, "beta");
    app().openTab(file("y.py"), "left");
    holdReads = (key) => key.endsWith("/alpha");
    const opening = openProject(id, "alpha", true);
    await until(() => held.length === 1);
    holdReads = null;
    await app().setProject(RELAY, "beta");
    release();
    await opening;
    expect(activeIn(id, "alpha")).toBe("paxton:alpha");
    // The user's own pick wins: beta was entered last, and its tab stays active.
    await until(() => app().scopes[id]?.[RELAY] === "beta");
    expect(tabsIn(id, RELAY, "beta")).toEqual(["paxton:beta", "file", "progress:beta"]);
    expect(activeIn(id, "beta")).toBe("file");
  });

  it("Relay: switching service meanwhile leaves the other service's project of the same name alone", async () => {
    const one = connect(RELAY);
    const app = useApp.getState;
    holdReads = (key) => key.endsWith("/alpha") && key.includes(new URL(one.url).host);
    const opening = openProject(one.id, "alpha", true);
    await until(() => held.length === 1);
    holdReads = null;
    const two = connect(RELAY);
    await app().setProject(RELAY, "alpha");
    app().openTab(file("two.py"), "left");
    release();
    await opening;
    expect(activeIn(one.id, "alpha")).toBe("paxton:alpha");
    expect(activeIn(two.id, "alpha")).toBe("file");
    expect(app().activeId).toBe(two.id);
  });

  it("never opens another project's session in Sessions", () => {
    const { id } = connect("sessions");
    useApp.setState({ sessions: { "s-x": { id: "s-x", project: "alpha" } as never } });
    useApp.getState().select("s-x");
    useApp.getState().openTab({ kind: "session", sessionId: "s-x" }, "left", "tab");
    expect(tabsIn(id, "sessions", "default")).toEqual([]);
    expect(currentFeature(useApp.getState())).toBe("sessions");
  });
});

describe("Relay's permanent Paxton and Progress tabs", () => {
  const paxton = (id: string, status = "running", created_at = 1, project = "alpha") =>
    ({ id, project, display_name: "Paxton", managed: true, status, created_at, attachable: true }) as never;
  const owner = (connection: string, project = "alpha") => ({ connection, feature: RELAY, project });
  const posts = () => requests.filter((r) => r.startsWith("POST"));
  const fixedIn = (connection: string, project = "alpha") =>
    areasOf(layoutIn(useApp.getState(), owner(connection, project))).flatMap(([area, g]) =>
      g.tabs.filter((t) => t.fixed).map((t) => `${area} ${t.content.kind === "plugin" ? `${t.content.view}:${t.content.key}` : t.content.kind}`),
    );

  it("a new project has exactly one of each, in its own area, labelled for the project", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await openProject(id, "alpha");
    expect(fixedIn(id)).toEqual(["left paxton:alpha", "right progress:alpha"]);
    const layout = layoutOf(app());
    expect([layout.left?.hidden, layout.right?.hidden]).toEqual([undefined, undefined]);
    const views = UI_PLUGINS.relay.feature!.views;
    expect(views.paxton.tabLabel!("alpha")).toBe("Paxton: alpha");
    expect(views.progress.tabLabel!("alpha")).toBe("Progress: alpha");
    // Another project gets its own pair, and alpha's are not in it.
    await openProject(id, "beta");
    expect(fixedIn(id, "beta")).toEqual(["left paxton:beta", "right progress:beta"]);
    expect(posts()).toEqual([]);
  });

  it("a saved layout from before gains them, keeping its other tabs, sizes and panels, with no second Paxton", async () => {
    const { id, url } = connect(RELAY);
    const app = useApp.getState;
    const progress = { kind: "plugin", plugin: "relay", view: "progress", key: "alpha" };
    serviceAt(new URL(url).origin).set("alpha", {
      version: 1,
      "left-panel": { open: false, width: 320 },
      "mid-panel": {
        left: { open: true, tabs: [{ id: "x", content: file("x.py") }, { id: "c", content: { kind: "session", sessionId: "pax-1" } }, { id: "p", content: progress }], active: "c" },
        right: { open: false, tabs: [{ id: "n", content: file("notes.md") }], active: "n" },
        split: 0.3,
      },
      "right-panel": { open: true, width: 410 },
      focused: "left",
    });
    useApp.setState({ sessions: { "pax-1": paxton("pax-1") }, sessionsLoaded: true });
    await openProject(id, "alpha");
    const layout = layoutOf(app());
    expect(layout.left!.tabs.map((t) => (t.content.kind === "file" ? t.content.file.path : t.content.kind === "plugin" ? t.content.view : t.content.kind))).toEqual(["paxton", "x.py"]);
    expect(layout.right!.tabs.map((t) => (t.content.kind === "file" ? t.content.file.path : t.content.kind === "plugin" ? t.content.view : t.content.kind))).toEqual(["progress", "notes.md"]);
    // The Paxton's old session tab was the active one: its fixed tab is now.
    expect(activeIn(id, "alpha")).toBe("paxton:alpha");
    expect(selectedId(app())).toBe("pax-1");
    // Entering shows both areas; the side panels and sizes are as saved.
    expect(layout.right!.hidden).toBeUndefined();
    expect(panelsOf(app()).leftOpen).toBe(false);
    expect(widthsOf(app())).toMatchObject({ leftWidth: 320, rightWidth: 410 });
    expect(splitOf(app(), RELAY)).toBe(0.3);
    await until(() => saved(url, "alpha")?.["mid-panel"].right.tabs.length === 2);
    expect(saved(url, "alpha")!["mid-panel"].left.tabs.map((t: any) => t.content.kind)).toEqual(["plugin", "file"]);
    expect(posts().filter((r) => !r.includes("/layout"))).toEqual([]);
  });

  it("can't be closed, moved or replaced in any ordinary way, while the other tabs can", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await openProject(id, "alpha");
    app().openTab(file("a.py"), "left", "tab");
    const left = () => layoutOf(app()).left!;
    const right = () => layoutOf(app()).right!;
    const fixedLeft = left().tabs[0].id;
    const fixedRight = right().tabs[0].id;

    app().closeTab(RELAY, "left", fixedLeft);
    app().closeTab(RELAY, "right", fixedRight);
    app().moveTab(RELAY, "left", fixedLeft);
    app().moveTab(RELAY, "right", fixedRight);
    app().activateTab(RELAY, "left", fixedLeft);
    app().closeActiveTab();
    app().activateTab(RELAY, "right", fixedRight);
    app().closeActiveTab();
    // Another project's Progress, opened in place of the one there, takes a tab of its own.
    app().openTab({ kind: "plugin", plugin: "relay", view: "progress", key: "beta" }, "right", "replace");
    // A plugin closing every tab it has, or the Progress Viewer button, never takes them away nor adds a second.
    app().closeTabs(RELAY, (c) => c.kind === "plugin" && c.view !== "progress");
    app().openTab({ kind: "plugin", plugin: "relay", view: "progress", key: "alpha" }, "right", "tab");
    app().openTab({ kind: "plugin", plugin: "relay", view: "paxton", key: "alpha" }, "right", "tab");
    expect(fixedIn(id)).toEqual(["left paxton:alpha", "right progress:alpha"]);

    // The ordinary file tab moves and closes as before.
    const a = left().tabs.find((t) => t.content.kind === "file")!;
    app().moveTab(RELAY, "left", a.id);
    expect(right().tabs.some((t) => t.id === a.id)).toBe(true);
    app().closeTab(RELAY, "right", a.id);
    expect(shownFiles()).toEqual(["plugin"]);
  });

  it("stands for whichever Paxton the project has, and says so when it has none", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await openProject(id, "alpha", true);
    const fixed = layoutOf(app()).left!.tabs[0].content;
    expect(tabSession(app().sessions, fixed)).toBeUndefined();
    expect(selectedId(app())).toBeUndefined();

    useApp.setState({ sessions: { "pax-1": paxton("pax-1", "starting") }, sessionsLoaded: true });
    expect(selectedId(app())).toBe("pax-1");
    // Replaced: the new one is running, the old one has exited.
    useApp.setState({ sessions: { "pax-1": paxton("pax-1", "exited", 1), "pax-2": paxton("pax-2", "running", 2), other: paxton("other", "running", 3, "beta") } });
    expect(selectedId(app())).toBe("pax-2");
    // Opening it from the session list shows it in the Paxton tab, not in a second one.
    app().openTab(file("b.py"), "left", "tab");
    app().select("pax-2");
    expect(layoutOf(app()).left!.tabs.filter((t) => t.content.kind === "session")).toEqual([]);
    expect(activeIn(id, "alpha")).toBe("paxton:alpha");
    // A tab opened for a new Paxton before the sessions listed it folds into the fixed tab once they do.
    app().openTabIn(owner(id), { kind: "session", sessionId: "pax-3" }, "left", "tab");
    expect(layoutOf(app()).left!.tabs.some((t) => t.content.kind === "session")).toBe(true);
    useApp.setState((s) => ({ sessions: { ...s.sessions, "pax-3": paxton("pax-3", "running", 4) } }));
    app().tidyIn(owner(id));
    expect(layoutOf(app()).left!.tabs.some((t) => t.content.kind === "session")).toBe(false);
    expect(selectedId(app())).toBe("pax-3");
    // Gone altogether: the tab stays, standing for nothing.
    useApp.setState({ sessions: {} });
    app().tidyIn(owner(id));
    expect(fixedIn(id)).toEqual(["left paxton:alpha", "right progress:alpha"]);
    expect(selectedId(app())).toBeUndefined();
    expect(posts().filter((r) => !r.includes("/layout"))).toEqual([]);
  });

  it("leave the area toggles alone after entering, until the project is entered again", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await openProject(id, "alpha");
    app().toggleArea("right");
    expect(layoutOf(app()).right!.hidden).toBe(true);
    app().openTab(file("x.py"), "left", "tab");
    app().tidyIn(owner(id));
    useApp.setState({ sessions: { "pax-1": paxton("pax-1") }, sessionsLoaded: true });
    app().tidyIn(owner(id));
    expect(layoutOf(app()).right!.hidden).toBe(true);
    expect(fixedIn(id)).toEqual(["left paxton:alpha", "right progress:alpha"]);
    // The right area's own toggle opens it; the left one can then be shut.
    app().toggleArea("right");
    app().toggleArea("left");
    expect([layoutOf(app()).left!.hidden, layoutOf(app()).right!.hidden]).toEqual([true, undefined]);
    await openProject(id, "beta");
    await openProject(id, "alpha");
    expect([layoutOf(app()).left!.hidden, layoutOf(app()).right!.hidden]).toEqual([undefined, undefined]);
  });

  it("folds a session into the fixed tab of a hidden area without showing it; asking for the session does", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    useApp.setState({ sessionsLoaded: true });
    await openProject(id, "alpha");
    // Opened before the sessions list it as Paxton's.
    app().openTabIn(owner(id), { kind: "session", sessionId: "pax-1" }, "left", "tab");
    const left = () => layoutOf(app()).left!;
    const kinds = () => left().tabs.map((t) => t.content.kind);
    expect(kinds()).toEqual(["plugin", "session"]);
    // Both hidden, the left one last, so the session's tab stays the active one.
    app().toggleArea("right");
    app().toggleArea("left");
    useApp.setState({ sessions: { "pax-1": paxton("pax-1") } });
    app().tidyIn(owner(id));
    expect(kinds()).toEqual(["plugin"]);
    expect(left().active).toBe(left().tabs[0].id);
    expect([left().hidden, layoutOf(app()).right!.hidden]).toEqual([true, true]);
    // Opened from the session list.
    app().openTab({ kind: "session", sessionId: "pax-1" }, "left");
    expect([left().hidden, layoutOf(app()).right!.hidden]).toEqual([undefined, true]);
  });

  it("keeps the New project buffer usable with no project chosen, without fixed tabs", async () => {
    const { id } = connect(RELAY);
    const app = useApp.getState;
    await app().setProject(RELAY, null);
    app().openTab({ kind: "plugin", plugin: "relay", view: "new" }, "left");
    expect(tabsIn(id, RELAY)).toEqual(["new:undefined"]);
    app().closeTab(RELAY, "left", layoutOf(app()).left!.tabs[0].id);
    expect(tabsIn(id, RELAY)).toEqual([]);
  });
});

describe("going back to a project, its file still being read", () => {
  const paxton = { id: "pax-1", project: "alpha", display_name: "Paxton", managed: true, status: "running", created_at: 1, attachable: true } as never;
  const writes = (url: string, project = "alpha") => requests.filter((r) => r === `POST ${url}/api/v3/ui/layout/project/${project}`).length;
  const release = () => { holdReads = null; held.splice(0).forEach((r) => r()); };
  const settle = () => new Promise((r) => setTimeout(r, 450));
  const hidden = (id: string) => layoutIn(useApp.getState(), { connection: id, feature: RELAY, project: "alpha" }).right?.hidden;

  /** A Relay project seen once, then left with its right area shut on the service, and another project shown. */
  async function seen() {
    const { id, url } = connect(RELAY);
    const app = useApp.getState;
    useApp.setState({ sessions: { "pax-1": paxton }, sessionsLoaded: true });
    await app().setProject(RELAY, "alpha");
    app().openTab(file("x.py"), "left", "tab");
    app().toggleArea("right");
    await app().setProject(RELAY, "beta");
    await settle();
    requests.length = 0;
    useApp.setState({ selected: {} });
    holdReads = (key) => key.endsWith("/alpha");
    return { id, url, app };
  }
  const paths = () => shownFiles();
  const onService = (url: string, change: (file: any) => void) => {
    const next = structuredClone(saved(url, "alpha"))!;
    change(next);
    serviceAt(url).set("alpha", next);
  };

  it("shows it as entered at once, with nothing written, then as the file has it", async () => {
    const { id, url, app } = await seen();
    onService(url, (f) => { f["mid-panel"].left.tabs[1].content.file.path = "by-hand.py"; });
    const back = app().setProject(RELAY, "alpha");
    // Before any reply: the shut area is open again and the right panel has the focused tab's session.
    expect(paths()).toContain("x.py");
    expect(hidden(id)).toBeUndefined();
    expect(selectedId(app())).toBe("dev-1");
    await until(() => held.length === 1);
    await settle();
    expect(writes(url)).toBe(0);
    release();
    await back;
    expect(paths()).toEqual(["by-hand.py"]);
    expect(hidden(id)).toBeUndefined();
    await until(() => writes(url) === 1);
    expect(saved(url, "alpha")!["mid-panel"].right.open).toBe(true);
    expect(saved(url, "alpha")!["mid-panel"].left.tabs[1].content.file.path).toBe("by-hand.py");
  });

  it("keeps an edit made during the read over the file, and saves it", async () => {
    const { url, app } = await seen();
    onService(url, (f) => { f["mid-panel"].left.tabs[1].content.file.path = "by-hand.py"; });
    const back = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    app().openTab(file("mine.py"), "left", "tab");
    release();
    await back;
    expect(paths()).toEqual(["x.py", "mine.py"]);
    await until(() => saved(url, "alpha")!["mid-panel"].left.tabs.length === 3);
  });

  it("sends a save still waiting before the read", async () => {
    const { url, app } = await seen();
    holdReads = null;
    await app().setProject(RELAY, "alpha");
    requests.length = 0;
    app().openTab(file("late.py"), "left", "tab");
    // Still waiting its moment when the project is shown again.
    await app().setProject(RELAY, "alpha");
    expect(requests.filter((r) => r.endsWith("/alpha")).map((r) => r.split(" ")[0])).toEqual(["POST", "GET"]);
    expect(saved(url, "alpha")!["mid-panel"].left.tabs.map((t: any) => t.content.file?.path)).toContain("late.py");
  });

  it("never writes over a newer app's file, though the cached view was entered", async () => {
    const { url, app } = await seen();
    const newer = { version: 9 };
    serviceAt(url).set("alpha", newer);
    const back = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    release();
    await back;
    app().openTab(file("y.py"), "left", "tab");
    await settle();
    expect(writes(url)).toBe(0);
    expect(saved(url, "alpha")).toEqual(newer);
  });

  it("leaves the cached view usable, and writes nothing for entering it, when the read fails", async () => {
    const { id, url, app } = await seen();
    holdReads = null;
    failReads = true;
    await app().setProject(RELAY, "alpha");
    expect(paths()).toContain("x.py");
    expect(hidden(id)).toBeUndefined();
    await settle();
    expect(writes(url)).toBe(0);
    app().openTab(file("y.py"), "left", "tab");
    await until(() => writes(url) === 1);
  });

  it("A, B, A: the earlier entry's reply neither writes nor makes the later one drop a newer file", async () => {
    const { url, app } = await seen();
    const first = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    await app().setProject(RELAY, "beta");
    const again = app().setProject(RELAY, "alpha");
    // The first reply lands while the second read is out.
    held.splice(0).forEach((r) => r());
    await until(() => held.length === 1);
    expect(writes(url)).toBe(0);
    onService(url, (f) => { f["mid-panel"].left.tabs[1].content.file.path = "newer.py"; });
    release();
    await Promise.all([first, again]);
    expect(paths()).toEqual(["newer.py"]);
    await until(() => writes(url) === 1);
    expect(saved(url, "alpha")!["mid-panel"].left.tabs[1].content.file.path).toBe("newer.py");
  });

  it("A, B: a reply for the project left enters nothing and writes nothing", async () => {
    const { url, app } = await seen();
    const back = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    await app().setProject(RELAY, "beta");
    useApp.setState({ selected: {} });
    release();
    await back;
    await settle();
    expect(writes(url)).toBe(0);
    expect(useApp.getState().selected).toEqual({});
  });

  it("returning while the first read is still out: it is entered once, by the newest", async () => {
    const { id, url } = connect(RELAY);
    const app = useApp.getState;
    useApp.setState({ sessions: { "pax-1": paxton }, sessionsLoaded: true });
    serviceAt(url).set("alpha", { version: 1, "mid-panel": { left: { open: true, tabs: [{ id: "a", content: file("a.py") }] }, right: { open: false, tabs: [{ id: "b", content: file("b.py") }] } } });
    holdReads = (key) => key.endsWith("/alpha");
    const first = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    expect(app().projectViews[id].alpha.ready).toBe(false);
    await app().setProject(RELAY, "beta");
    const again = app().setProject(RELAY, "alpha");
    release();
    await Promise.all([first, again]);
    expect(hidden(id)).toBeUndefined();
    await until(() => saved(url, "alpha")!["mid-panel"].right.open === true);
  });

  it("with an edit waiting through that, it is still entered, and the edit saved", async () => {
    const { id, url } = connect(RELAY);
    const app = useApp.getState;
    serviceAt(url).set("alpha", { version: 1, "mid-panel": { left: { open: true, tabs: [{ id: "a", content: file("a.py") }] }, right: { open: false, tabs: [{ id: "b", content: file("b.py") }] } } });
    holdReads = (key) => key.endsWith("/alpha");
    const first = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    await app().setProject(RELAY, "beta");
    const again = app().setProject(RELAY, "alpha");
    app().openTab(file("mine.py"), "left", "tab");
    release();
    await Promise.all([first, again]);
    expect(hidden(id)).toBeUndefined();
    expect(shownFiles()).toContain("mine.py");
    await until(() => saved(url, "alpha")!["mid-panel"].left.tabs.some((t: any) => t.content.file?.path === "mine.py"));
    expect(saved(url, "alpha")!["mid-panel"].right.open).toBe(true);
  });

  it("a connection removed, or another chosen, meanwhile takes nothing from the reply", async () => {
    const { id, url, app } = await seen();
    const back = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    const other = connect(RELAY);
    useApp.setState({ selected: {} });
    release();
    await back;
    await settle();
    expect([writes(url), writes(other.url)]).toEqual([0, 0]);
    expect(app().projectViews[other.id]).toBeUndefined();
    expect(app().selected).toEqual({});

    useApp.setState({ activeId: id });
    holdReads = () => true;
    const gone = app().setProject(RELAY, "alpha");
    await until(() => held.length === 1);
    app().removeConnection(id);
    release();
    await gone;
    expect(app().projectViews[id]).toBeUndefined();
    expect(writes(url)).toBe(0);
  });
});
