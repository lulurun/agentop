import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PluginInfo, Session } from "./api/client";
import { InputLock } from "./components/InputLock";
import type { Connection } from "./connections";
import { inputLocked, useInputLock } from "./inputLock";
import { runLayoutKey } from "./layoutActions";
import { collect, watchEntries } from "./palette/entries";
import { UI_PLUGINS } from "./plugins/registry";
import type { TerminalInputSwitch } from "./plugins/types";
import { useApp, type AppState } from "./store";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const original = useApp.getState();
const real = UI_PLUGINS.input.terminalInputSwitch!;
const HIDE = "Hide the input bar, to type in the terminal";
const SHOW = "Show the input bar";

const barSelected = () => real.action().stamp === "true";
const info = (state = "enabled", ui = ["terminal-input"]) => ({ id: "input", name: "Input bar", state, ui }) as unknown as PluginInfo;
const session = (fields: Partial<Session> = {}) =>
  ({ id: "one", display_name: "one", project: "default", managed: true, readonly: false, status: "running", created_at: 1, cwd: "/w", tool: "claude", description: "", human_input: "normal", ...fields }) as Session;
const connection = { id: "a", label: "a", url: "http://a.test", token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: Date.now(), ttl: 1e6 } as Connection;

/** One connected service showing the session (or none). */
function serve(shown: Session | null = session(), plugins: PluginInfo[] = [info()]) {
  const link = { state: "connected", service: { version: "1" } };
  const sessions = shown ? { [shown.id]: shown } : {};
  const view = { link, sessions, sessionState: "ready", plugins, pluginsLoaded: true, history: { projects: {}, lookups: {} } };
  act(() => useApp.setState({
    connections: [connection], activeId: "a", connectionViews: new Map([["a", view]]), features: {}, scopes: {},
    selected: shown ? { a: shown.id } : {}, link, sessions, sessionsLoaded: true, plugins, pluginsLoaded: true, history: view.history,
  } as unknown as Partial<AppState>));
}

const entry = () => collect().entries.map((e) => e.entry).find((e) => e.name === HIDE || e.name === SHOW);
const names = () => collect().entries.map((e) => e.entry.name);
const press = () => runLayoutKey(new KeyboardEvent("keydown", { code: "KeyM", key: "M", ctrlKey: true, shiftKey: true }));
const replace = (part: Partial<TerminalInputSwitch>) => {
  UI_PLUGINS.input.terminalInputSwitch = { ...real, ...part };
};
const broken = () => {
  throw new Error("broken");
};

beforeEach(() => {
  real.select();
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  UI_PLUGINS.input.terminalInputSwitch = real;
  real.select();
  act(() => useApp.setState(original, true));
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("the palette's input action", () => {
  it("is a core entry by the same ID, in words for either state, after Stop", () => {
    serve();
    expect(entry()).toMatchObject({ id: JSON.stringify(["a", "", "input-bar"]), kind: "Action", name: HIDE, state: "Ctrl+Shift+M", stamp: "true", words: "Action · Ctrl+Shift+M" });
    expect(names().indexOf(HIDE)).toBe(names().indexOf("Stop one") + 1);
    act(() => void entry()!.act!());
    expect(entry()).toMatchObject({ name: SHOW, stamp: "false" });
  });

  it.each([
    ["the plugin disabled", session(), [info("disabled")]],
    ["the plugin failed", session(), [info("failed")]],
    ["the plugin without the slot", session(), [info("enabled", [])]],
    ["no plugin", session(), []],
    ["a read-only session", session({ readonly: true }), [info()]],
    ["an unmanaged session", session({ managed: false }), [info()]],
    ["a session that ended", session({ status: "exited" }), [info()]],
    ["a locked session", session({ human_input: "locked" }), [info()]],
    ["a guarded session not unlocked", session({ human_input: "guarded" }), [info()]],
    ["no session", null, [info()]],
  ])("is absent with %s", (_, shown, plugins) => {
    serve(shown, plugins);
    expect(entry()).toBeUndefined();
  });

  it("is left out when the plugin's action throws, and the rest stays", () => {
    replace({ action: broken });
    serve();
    expect(entry()).toBeUndefined();
    expect(names()).toContain("Stop one");
  });
});

describe("the keyboard toggle", () => {
  it("switches there and back", () => {
    serve();
    press();
    expect(barSelected()).toBe(false);
    press();
    expect(barSelected()).toBe(true);
  });

  it.each([
    ["the plugin disabled", session(), [info("disabled")]],
    ["the plugin failed", session(), [info("failed")]],
    ["a read-only session", session({ readonly: true }), [info()]],
    ["no session", null, [info()]],
  ])("still switches the device's mode with %s, as before", (_, shown, plugins) => {
    serve(shown, plugins);
    press();
    expect(barSelected()).toBe(false);
  });

  it("is ignored while the session is locked", () => {
    serve(session({ human_input: "locked" }));
    press();
    expect(barSelected()).toBe(true);
  });

  it("does not throw when the plugin's toggle does", () => {
    replace({ toggle: broken });
    serve();
    expect(press).not.toThrow();
    expect(barSelected()).toBe(true);
  });
});

describe("the input lock", () => {
  function Guard({ shown }: { shown: Session }) {
    return createElement(InputLock, { session: shown, guard: useInputLock(shown) });
  }
  function lock(id: string) {
    const host = document.createElement("div");
    const root = createRoot(host);
    const shown = session({ id, human_input: "guarded" });
    serve(shown);
    act(() => root.render(createElement(Guard, { shown })));
    return {
      click: () => act(() => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click()),
      locked: () => inputLocked("a", shown),
      done: () => act(() => root.unmount()),
    };
  }

  it("selects the piece on unlocking, and leaves the choice alone on locking", () => {
    real.toggle();
    const guard = lock("select");
    guard.click();
    expect(guard.locked()).toBe(false);
    expect(barSelected()).toBe(true);
    real.toggle();
    guard.click();
    expect(guard.locked()).toBe(true);
    expect(barSelected()).toBe(false);
    guard.done();
  });

  it("unlocks even when the plugin throws", () => {
    replace({ select: broken });
    const guard = lock("broken");
    guard.click();
    expect(guard.locked()).toBe(false);
    guard.done();
  });
});

describe("the palette's subscriptions", () => {
  it("follow a change of mode until released", () => {
    const changed = vi.fn();
    const stop = watchEntries(changed);
    real.toggle();
    expect(changed).toHaveBeenCalledOnce();
    stop();
    real.toggle();
    expect(changed).toHaveBeenCalledOnce();
  });

  it("release each one taken", () => {
    const released = vi.fn();
    replace({ subscribe: () => released });
    watchEntries(() => {})();
    expect(released).toHaveBeenCalledOnce();
  });

  it.each(["input switch", "palette"])("keep the others when the %s's subscribe throws", (which) => {
    const released = vi.fn();
    const palette = UI_PLUGINS.input.palette;
    UI_PLUGINS.input.palette = { items: () => [], subscribe: which === "palette" ? broken : () => released };
    replace({ subscribe: which === "palette" ? () => released : broken });
    try {
      const changed = vi.fn();
      const stop = watchEntries(changed);
      act(() => useApp.setState({ sessionsLoaded: !useApp.getState().sessionsLoaded }));
      expect(changed).toHaveBeenCalled();
      stop();
      expect(released).toHaveBeenCalledOnce();
    } finally {
      UI_PLUGINS.input.palette = palette;
    }
  });
});
