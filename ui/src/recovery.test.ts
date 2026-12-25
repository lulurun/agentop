import { act, createElement, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PluginInfo, Session } from "./api/client";
import { AppBoundary, AppFailure } from "./components/AppRecovery";
import { RegionBoundary } from "./components/ErrorBoundary";
import { pluginTabLabel } from "./components/Workbench";
import { featuresFor } from "./features";
import { PluginPanel, PluginSlot, PluginTab, TerminalInputs } from "./plugins/Slot";
import { UI_PLUGINS } from "./plugins/registry";
import type { UiPlugin } from "./plugins/types";
import { describeError, layoutCleared, redact, resetSavedLayout } from "./recovery";
import { fromFile } from "./layoutfile";
import { LAYOUT_BACKUP_KEY, LAYOUT_KEYS } from "./storageKeys";
import { loadScopes, parseLayouts, tabSession, useApp } from "./store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const info = (id: string, ui: string[]): PluginInfo => ({ id, name: `Fake ${id}`, version: "1", description: "", state: "enabled", error: null, ui } as PluginInfo);

/** Set by a test: while true, the fake plugin's pieces throw. */
const broken = { on: false, renders: 0 };
function Maybe({ text }: { text: string }) {
  broken.renders++;
  if (broken.on) throw new Error("injected failure");
  return createElement("p", { "data-ok": text }, text);
}

let host: HTMLDivElement;
let root: Root;
const show = (node: ReactNode) => act(() => root.render(node));
const button = (name: string) => [...host.querySelectorAll("button")].find((b) => b.textContent === name) as HTMLButtonElement | undefined;
const press = (name: string) => act(() => button(name)!.click());

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  broken.on = false;
  broken.renders = 0;
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  delete UI_PLUGINS.fake;
  useApp.setState({ plugins: [] });
  vi.restoreAllMocks();
});

function install(plugin: UiPlugin, ui: string[]) {
  UI_PLUGINS.fake = plugin;
  useApp.setState({ plugins: [info("fake", ui)] });
}

describe("plugin labels", () => {
  const throwing = () => {
    throw new Error("label failed");
  };

  it("falls back to plain names when a label, tab label or feature label throws", () => {
    install(
      {
        feature: {
          get label(): string {
            return throwing();
          },
          views: { main: { get label(): string { return throwing(); }, tabLabel: throwing, Component: Maybe as never, session: throwing } },
        },
      },
      ["feature"],
    );
    expect(pluginTabLabel("fake", "main", "k1")).toEqual({ label: "main: k1", title: "main" });
    expect(pluginTabLabel("fake", "main")).toEqual({ label: "main", title: "main" });
    expect(featuresFor(useApp.getState().plugins).map((f) => f.label)).toEqual(["Sessions", "Fake fake"]);
    expect(tabSession({}, { kind: "plugin", plugin: "fake", view: "main", key: "k1" })).toBeUndefined();
  });
});

describe("plugin pieces", () => {
  const view = { label: "Main", Component: Maybe as never };

  it("shows a notice naming the plugin for a failed view, and Retry draws it again when the cause is gone", async () => {
    install({ feature: { label: "Fake", views: { main: { ...view, Component: () => createElement(Maybe, { text: "view body" }) } } } }, ["feature"]);
    broken.on = true;
    await show(createElement("div", null, createElement("button", { id: "healthy" }, "healthy"), createElement(PluginTab, { pluginId: "fake", view: "main" })));
    const notice = host.querySelector('[role="alert"]')!;
    expect(notice.textContent).toContain("Fake fake failed");
    expect(host.querySelector("#healthy")).not.toBeNull();
    await press("Retry");
    expect(host.querySelector('[role="alert"]')).not.toBeNull(); // cause still there: contained, no loop
    const after = broken.renders;
    await press("Retry");
    expect(broken.renders - after).toBeLessThan(5);
    broken.on = false;
    await press("Retry");
    expect(host.querySelector('[data-ok="view body"]')).not.toBeNull();
    expect(host.querySelector('[role="alert"]')).toBeNull();
  });

  it("shows a notice for a failed left panel and keeps the page around it", async () => {
    install({ feature: { label: "Fake", views: {}, left: () => createElement(Maybe, { text: "panel" }) } }, ["feature"]);
    broken.on = true;
    await show(createElement("div", null, createElement("span", { id: "beside" }, "beside"), createElement(PluginPanel, { pluginId: "fake", side: "left" })));
    expect(host.querySelector("#beside")).not.toBeNull();
    expect(host.querySelector('[role="alert"]')!.textContent).toContain("Fake fake failed");
    broken.on = false;
    await press("Retry");
    expect(host.querySelector('[data-ok="panel"]')).not.toBeNull();
  });

  it("keeps a right-panel section's title and reload button when its body fails", async () => {
    install({ rightPanel: () => createElement(Maybe, { text: "body" }) }, ["right-panel"]);
    broken.on = true;
    await show(createElement(PluginSlot, { slot: "right-panel", sessionId: "s1" }));
    expect(host.querySelector(".section-title")!.textContent).toContain("Fake fake");
    expect(host.querySelector('[aria-label="Reload fake fake"]')).not.toBeNull();
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
  });

  it("hides a failed badge without a notice, and keeps its neighbours", async () => {
    install({ sessionBadge: () => createElement(Maybe, { text: "badge" }) }, ["session-badge"]);
    broken.on = true;
    await show(createElement("div", null, createElement(PluginSlot, { slot: "session-badge", session: { id: "s" } as Session }), createElement("b", { id: "neighbour" })));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector("#neighbour")).not.toBeNull();
  });

  it("gives terminal input back when a terminal-input piece fails, and takes it again after Retry", async () => {
    const takes: [string, boolean][] = [];
    const onTakeInput = (id: string, on: boolean) => void takes.push([id, on]);
    install(
      {
        terminalInput: ({ terminal }) => {
          terminal.takeInput(true);
          return createElement(Maybe, { text: "input bar" });
        },
      },
      ["terminal-input"],
    );
    const keyboard = { current: null };
    const mount = () => createElement(TerminalInputs, { session: { id: "s" } as Session, onTakeInput, keyboard });
    await show(mount());
    expect(takes.at(-1)).toEqual(["fake", true]);
    broken.on = true;
    await show(createElement("div", { key: "x" }, mount()));
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
    expect(takes.at(-1)).toEqual(["fake", false]);
    broken.on = false;
    await press("Retry");
    expect(host.querySelector('[data-ok="input bar"]')).not.toBeNull();
    expect(takes.at(-1)).toEqual(["fake", true]);
  });
});

describe("core regions", () => {
  function Boom(): never {
    throw new Error("pane failed");
  }

  it("contains a failing pane to itself, leaves its neighbour's focus alone, and recovers on Retry", async () => {
    function Pane() {
      if (broken.on) return createElement(Boom);
      return createElement("p", { "data-ok": "pane" }, "pane");
    }
    await show(
      createElement(
        "div",
        null,
        createElement(RegionBoundary, { name: "Pane A" }, createElement("textarea", { id: "terminal-a" })),
        createElement(RegionBoundary, { name: "Pane B" }, createElement(Pane)),
      ),
    );
    const terminal = host.querySelector<HTMLTextAreaElement>("#terminal-a")!;
    terminal.focus();
    broken.on = true;
    await show(
      createElement(
        "div",
        null,
        createElement(RegionBoundary, { name: "Pane A" }, createElement("textarea", { id: "terminal-a" })),
        createElement(RegionBoundary, { name: "Pane B" }, createElement(Pane)),
      ),
    );
    expect(host.querySelector('[role="alert"]')!.textContent).toContain("Pane B failed to load");
    expect(host.querySelector("#terminal-a")).toBe(terminal);
    expect(document.activeElement).toBe(terminal);
    broken.on = false;
    await press("Retry");
    expect(host.querySelector('[data-ok="pane"]')).not.toBeNull();
    expect(document.activeElement).toBe(terminal);
  });

  it("clears a failure when its reset key changes", async () => {
    const draw = (key: string, fail: boolean) =>
      createElement(RegionBoundary, { name: "Tab", resetKeys: [key] }, fail ? createElement(Boom) : createElement("i", { id: "fine" }));
    await show(draw("a", true));
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
    await show(draw("b", false));
    expect(host.querySelector("#fine")).not.toBeNull();
  });
});

describe("app recovery", () => {
  function Root({ children }: { children?: ReactNode }) {
    if (broken.on) throw new Error("store failed with Bearer secret-value-0123456789");
    return createElement("main", { id: "app" }, children);
  }
  const storage = () => {
    const data = new Map<string, string>([
      ["agentop.tabs", '{"c":{"sessions":{"left":{}}}}'],
      ["agentop.selected", "{}"],
      ["agentop.connections", '[{"token":"secret-value-0123456789abcdef0123456789"}]'],
    ]);
    return { data, getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => void data.set(k, v), removeItem: (k: string) => void data.delete(k) };
  };

  it("replaces the page with a screen offering Retry and Reload, never reloading by itself, and Retry brings the app back", async () => {
    const reloads = vi.spyOn(Storage.prototype, "setItem");
    broken.on = true;
    await show(createElement(AppBoundary, null, createElement(Root)));
    const screen = host.querySelector("[data-app-failure]")!;
    expect(screen.querySelector('[role="alert"]')).not.toBeNull();
    expect(button("Retry")).toBeDefined();
    expect(button("Reload")).toBeDefined();
    expect(host.textContent).toContain("store failed");
    expect(host.textContent).not.toContain("secret-value");
    expect(document.activeElement).toBe(host.querySelector("h1"));
    // A recurring error stays on the screen, and nothing is written to storage on its own.
    await press("Retry");
    await press("Retry");
    expect(host.querySelector("[data-app-failure]")).not.toBeNull();
    expect(reloads).not.toHaveBeenCalled();
    broken.on = false;
    await press("Retry");
    expect(host.querySelector("#app")).not.toBeNull();
  });

  it("does not change the saved layout by itself, and clears it only after an explicit choice that says what is lost", async () => {
    const store = storage();
    const before = JSON.stringify([...store.data]);
    await show(createElement(AppFailure, { failure: { error: new Error("layout crash"), stack: null }, retry: () => {}, storage: store }));
    expect(JSON.stringify([...store.data])).toBe(before);
    await press("If it keeps failing: reset saved tabs…");
    expect(host.textContent).toContain("sign-ins are not touched");
    expect(JSON.stringify([...store.data])).toBe(before);
    await press("Clear saved tabs");
    expect(store.data.has("agentop.tabs")).toBe(false);
    expect(store.data.has("agentop.connections")).toBe(true);
    expect(JSON.parse(store.data.get(LAYOUT_BACKUP_KEY)!).copies[0].keys["agentop.tabs"]).toContain("sessions");
    expect(button("Clear saved tabs")).toBeUndefined();
    expect(button("Retry")).toBeUndefined();
    expect(host.textContent).toContain("were cleared");
    expect(host.textContent).not.toContain("untouched");
  });

  it("explains when storage is unavailable instead of failing again", async () => {
    const broke = { getItem: () => { throw new Error("denied"); }, setItem: () => { throw new Error("denied"); }, removeItem: () => { throw new Error("denied"); } };
    expect(resetSavedLayout(broke)).toEqual({ ok: false, backedUp: false });
    await show(createElement(AppFailure, { failure: { error: new Error("x"), stack: null }, retry: () => {}, storage: broke }));
    await press("If it keeps failing: reset saved tabs…");
    await press("Clear saved tabs");
    expect(host.textContent).toContain("storage is not available");
  });

  it("reset still clears when no copy fits", () => {
    const data = new Map([["agentop.tabs", "x"]]);
    const full = { getItem: (k: string) => data.get(k) ?? null, setItem: () => { throw new Error("quota"); }, removeItem: (k: string) => void data.delete(k) };
    expect(resetSavedLayout(full)).toEqual({ ok: true, backedUp: false });
    expect(data.size).toBe(0);
  });

  it("knows which keys hold the layout", () => {
    expect(LAYOUT_KEYS).toContain("agentop.tabs");
    expect(LAYOUT_KEYS).not.toContain("agentop.connections");
  });
});

describe("error text", () => {
  it("removes tokens and credentials", () => {
    const error = new Error("GET /api?token=abcdef1234567890 failed with Authorization: Bearer abc.def-123 and {\"token\":\"hush\"} key AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA");
    const text = describeError(error, "\n at X");
    for (const secret of ["abcdef1234567890", "abc.def-123", "hush", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"]) expect(text).not.toContain(secret);
    expect(redact("plain words stay")).toBe("plain words stay");
  });

  it("leaves a notice's copied text free of tokens too", async () => {
    install({ feature: { label: "Fake", views: { main: { label: "Main", Component: () => { throw new Error("bad Bearer topsecretvalue"); } } } } }, ["feature"]);
    await show(createElement(PluginTab, { pluginId: "fake", view: "main" }));
    expect(host.textContent).toContain("failed");
    expect(host.textContent).not.toContain("topsecretvalue");
    expect(describeError(new Error("bad Bearer topsecretvalue"))).not.toContain("topsecretvalue");
  });
});

describe("reset and load-time recovery", () => {
  const memory = (initial: Record<string, string>) => {
    const data = new Map(Object.entries(initial));
    return { data, getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => void data.set(k, v), removeItem: (k: string) => void data.delete(k) };
  };

  it("an empty reset never replaces an earlier copy, and a later reset keeps it beside the new one", () => {
    const store = memory({ "agentop.tabs": "{}" });
    expect(resetSavedLayout(store)).toEqual({ ok: true, backedUp: true });
    const first = store.data.get(LAYOUT_BACKUP_KEY);
    expect(resetSavedLayout(store)).toEqual({ ok: true, backedUp: false, empty: true });
    expect(store.data.get(LAYOUT_BACKUP_KEY)).toBe(first);
    store.data.set("agentop.splits", "{}");
    resetSavedLayout(store);
    const { copies } = JSON.parse(store.data.get(LAYOUT_BACKUP_KEY)!);
    expect(copies).toHaveLength(2);
    expect(JSON.stringify(copies[1])).toBe(JSON.stringify(JSON.parse(first!).copies[0]));
  });

  it("reads a copy kept by the earlier single-copy format", () => {
    const store = memory({ "agentop.tabs": "{}", [LAYOUT_BACKUP_KEY]: JSON.stringify({ at: "then", keys: { "agentop.tabs": "old" } }) });
    resetSavedLayout(store);
    expect(JSON.parse(store.data.get(LAYOUT_BACKUP_KEY)!).copies.map((c: { at: string }) => c.at)).toContain("then");
  });

  it("stops the store writing the old layout back once reset", () => {
    resetSavedLayout(memory({ "agentop.tabs": "{}" }));
    expect(layoutCleared()).toBe(true);
    localStorage.removeItem("agentop.tabs");
    // saveKey is what store.ts writes layout keys with
    return import("./recovery").then(({ saveKey }) => {
      saveKey("agentop.tabs", "x");
      expect(localStorage.getItem("agentop.tabs")).toBeNull();
    });
  });

  it("offers no Retry for a failure that has no way to retry", async () => {
    await show(createElement(AppFailure, { failure: { error: new Error("import failed"), stack: null } }));
    expect(button("Retry")).toBeUndefined();
    expect(button("Reload")).toBeDefined();
  });

  it("ignores only the bad part of malformed saved values", () => {
    for (const bad of [null, [null], { x: null }, "text", 5, []]) {
      expect(() => parseLayouts(bad as never)).not.toThrow();
    }
    expect(loadScopes({ getItem: () => JSON.stringify({ c: { "plugin:relay": "p", "plugin:x": null }, d: null, e: 5 }) })).toEqual({ c: { "plugin:relay": "p" } });
    expect(loadScopes({ getItem: () => "null" })).toEqual({});
    expect(fromFile({ version: 1, "mid-panel": { left: { tabs: [null, 5, { id: null, content: null }, { id: "a", content: { kind: "status" } }], active: "zz" }, right: { tabs: "x" } }, "left-panel": 5, "right-panel": [] })).not.toBeNull();
    for (const bad of [null, [], "x", 5, { version: 1, "mid-panel": null, "left-panel": null, focused: null }]) expect(() => fromFile(bad)).not.toThrow();
  });
});

describe("failure notices over the page", () => {
  it("a dialog failure is an overlay that Escape dismisses and Retry can clear", async () => {
    let dismissed = 0;
    function Dialog() {
      if (broken.on) throw new Error("showModal failed");
      return createElement("dialog", { id: "ok" });
    }
    broken.on = true;
    await show(createElement(RegionBoundary, { name: "Settings", overlay: true, onDismiss: () => dismissed++ }, createElement(Dialog)));
    const notice = host.querySelector<HTMLElement>("[data-failure]")!;
    expect(notice.className).toContain("failure-overlay");
    expect(document.activeElement).toBe(notice);
    await act(async () => notice.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(dismissed).toBe(1);
    broken.on = false;
    await press("Retry");
    expect(host.querySelector("#ok")).not.toBeNull();
  });
});
