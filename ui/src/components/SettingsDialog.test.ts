import { act, createElement, Fragment } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { ServiceClient, StartSettings, StartSettingsPatch, StartTool } from "../api/client";
import { loadStartSettings, useStartSettingsStore } from "../startSettings";
import { useActiveClient, useApp } from "../store";
import { SettingsDialog } from "./SettingsDialog";
import { StartView } from "./StartView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as { __UI_VERSION__?: string }).__UI_VERSION__ ??= "test";
HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.open = true; };

const model = (id: string, label: string) => ({ id, label, tier: "standard", aliases: [], description: "" });
const tool = (name: string, models: ReturnType<typeof model>[], extra: Partial<StartTool> = {}): StartTool => ({
  name, installed: true, can_probe: false, ask_model: null, quota: null, models, ...extra,
});
const hostA = [tool("claude", [model("cat-1", "Cat One"), model("cat-2", "Cat Two")]), tool("codex", [model("dog-1", "Dog One")]), tool("antigravity", [model("bird", "Bird")], { installed: false })];
const hostB = [tool("claude", [model("fish", "Fish")])];

/** A service's settings, merged per tool as the real one does. */
interface Host {
  tools: StartTool[];
  settings: StartSettings;
  patches: StartSettingsPatch[];
  commit(patch: StartSettingsPatch): StartSettings;
  calls: Record<string, (...args: never[]) => Promise<unknown>>;
}

function fakeHost(tools: StartTool[], defaults: Record<string, string | null> = {}): Host {
  const host: Host = {
    tools,
    settings: { probe_tool: "claude", probe_model: null, default_models: { ...defaults }, idle_hours: 7 } as StartSettings,
    patches: [] as StartSettingsPatch[],
    commit(patch: StartSettingsPatch) {
      host.settings = { ...host.settings, ...patch, default_models: { ...host.settings.default_models, ...patch.default_models } } as StartSettings;
      return structuredClone(host.settings);
    },
    calls: {
      service: async () => ({ name: "box", version: "1" }),
      startModels: async () => host.tools,
      startSettings: async () => structuredClone(host.settings),
      saveStartSettings: async (patch: StartSettingsPatch) => { host.patches.push(patch); return host.commit(patch); },
    },
  };
  return host;
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: Error) => void;
  const promise = new Promise<T>((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
}

let container: HTMLDivElement;
let root: Root;

function clientOf(id: string): ServiceClient {
  let found = null as unknown as ServiceClient;
  function Grab() { found = useActiveClient(); return null; }
  useApp.setState({ activeId: id });
  const grab = createRoot(document.createElement("div"));
  act(() => grab.render(createElement(Grab)));
  act(() => grab.unmount());
  return found;
}
const connect = (id: string, host: Host) => Object.assign(clientOf(id), host.calls);

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const select = (name: string, scope = ".dialog") => container.querySelector<HTMLSelectElement>(`${scope} select[aria-label="${name} default model"]`);
const options = (s: HTMLSelectElement | null) => [...(s?.options ?? [])].map((o) => `${o.value}=${o.textContent}`);
const alert = () => container.querySelector(".settings-models [role=alert]")?.textContent;
const text = () => container.querySelector(".settings-models")!.textContent;
async function choose(s: HTMLSelectElement, value: string) {
  await act(async () => { s.value = value; s.dispatchEvent(new Event("change", { bubbles: true })); });
  await flush();
}
async function open(withStart = false) {
  await act(async () => root.render(createElement(Fragment, null, withStart ? createElement(StartView) : null, createElement(SettingsDialog))));
  await flush();
}
async function close() {
  await act(async () => root.render(createElement(Fragment)));
}

beforeEach(() => {
  useApp.setState({ connections: [{ id: "sd-a", url: "http://a.test", token: "" }, { id: "sd-b", url: "http://b.test", token: "" }] as never, activeId: "sd-a" });
  useStartSettingsStore.setState({ entries: new Map() });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("Settings default models", () => {
  it("lists installed CLIs with their own models, saves and resets one, and keeps it over a reopen", async () => {
    const host = fakeHost(hostA, { codex: "dog-1" });
    connect("sd-a", host);
    await open();
    expect(select("antigravity")).toBeNull();
    expect(options(select("claude"))).toEqual(["=CLI default", "cat-1=Cat One (cat-1)", "cat-2=Cat Two (cat-2)"]);
    expect(options(select("codex"))).toEqual(["=CLI default", "dog-1=Dog One (dog-1)"]);
    expect(select("codex")!.value).toBe("dog-1");

    await choose(select("claude")!, "cat-2");
    await close();
    useStartSettingsStore.setState({ entries: new Map() });
    await open();
    expect(select("claude")!.value).toBe("cat-2");
    expect(select("codex")!.value).toBe("dog-1");

    await choose(select("claude")!, "");
    expect(host.patches).toEqual([{ default_models: { claude: "cat-2" } }, { default_models: { claude: null } }]);
    expect(host.settings).toMatchObject({ default_models: { claude: null, codex: "dog-1" }, idle_hours: 7, probe_tool: "claude" });
  });

  it("shares each change with the Start view, both ways", async () => {
    connect("sd-a", fakeHost(hostA));
    await open(true);
    await act(async () => container.querySelector<HTMLButtonElement>("button.start-gear")!.click());
    await choose(select("claude")!, "cat-2");
    expect(select("claude", ".start-view")!.value).toBe("cat-2");
    await choose(select("codex", ".start-view")!, "dog-1");
    expect(select("codex")!.value).toBe("dog-1");
  });

  it("sends rapid changes one at a time, showing every choice and ignoring a read made meanwhile", async () => {
    const host = fakeHost(hostA);
    const sent: { patch: StartSettingsPatch; reply: ReturnType<typeof deferred<StartSettings>> }[] = [];
    host.calls.saveStartSettings = (patch: StartSettingsPatch) => {
      const reply = deferred<StartSettings>();
      sent.push({ patch, reply });
      return reply.promise;
    };
    connect("sd-a", host);
    await open();
    await choose(select("claude")!, "cat-1");
    await choose(select("codex")!, "dog-1");
    await choose(select("claude")!, "cat-2");
    expect(sent).toHaveLength(1);

    // Reopened before any answer: the service still has the old values.
    await close();
    await open();
    expect([select("claude")!.value, select("codex")!.value]).toEqual(["cat-2", "dog-1"]);
    for (let i = 0; i < 3; i++) {
      await act(async () => sent[i].reply.resolve(host.commit(sent[i].patch)));
      await flush();
      expect([select("claude")!.value, select("codex")!.value]).toEqual(["cat-2", "dog-1"]);
    }
    expect(host.settings.default_models).toEqual({ claude: "cat-2", codex: "dog-1" });
    expect(text()).not.toContain("Saving");
  });

  it("drops a read that a later save has overtaken", async () => {
    const host = fakeHost(hostA);
    const client = connect("sd-a", host);
    await open(true);
    await act(async () => container.querySelector<HTMLButtonElement>("button.start-gear")!.click());
    const old = structuredClone(host.settings);
    const slow = deferred<StartSettings>();
    Object.assign(client, { startSettings: () => slow.promise });
    act(() => loadStartSettings(client));
    await choose(select("claude", ".start-view")!, "cat-2");
    await act(async () => slow.resolve(old));
    await flush();
    expect(select("claude")!.value).toBe("cat-2");
  });

  it("shows a failed save, puts back the saved value, and still sends the next", async () => {
    const host = fakeHost(hostA, { claude: "cat-1" });
    const save = host.calls.saveStartSettings;
    host.calls.saveStartSettings = async () => { throw new Error("disk full"); };
    const client = connect("sd-a", host);
    await open();
    await choose(select("claude")!, "cat-2");
    expect(select("claude")!.value).toBe("cat-1");
    expect(alert()).toBe("Couldn't save: disk full");
    Object.assign(client, { saveStartSettings: save });
    await choose(select("claude")!, "cat-2");
    expect(select("claude")!.value).toBe("cat-2");
    expect(alert()).toBeUndefined();
  });

  it("shows loading, then a catalogue or settings failure with a retry and no selectors", async () => {
    for (const call of ["startModels", "startSettings"]) {
      useStartSettingsStore.setState({ entries: new Map() });
      const host = fakeHost(hostA);
      const first = deferred<never>();
      const good = host.calls[call];
      host.calls[call] = () => first.promise;
      const client = connect("sd-a", host);
      await open();
      expect(text()).toContain("Loading models");
      await act(async () => first.reject(new Error("no answer")));
      await flush();
      expect(alert()).toContain("no answer");
      expect(select("claude")).toBeNull();
      Object.assign(client, { [call]: good });
      await act(async () => [...container.querySelectorAll("button")].find((b) => b.textContent === "Retry")!.click());
      await flush();
      expect(select("claude")).not.toBeNull();
      await close();
    }
  });

  it("explains unavailable saved models, failed discovery and no installed CLI", async () => {
    const stale = tool("claude", [model("cat-1", "Cat One")], { discovery: { status: "error", error: "timed out" } as never });
    connect("sd-a", fakeHost([stale, tool("codex", [])], { claude: "gone" }));
    await open();
    expect(select("claude")!.value).toBe("gone");
    expect(options(select("claude"))[1]).toBe("gone=gone (unavailable)");
    expect(text()).toContain("gone is no longer offered");
    expect(text()).toContain("Couldn't list claude's models: timed out. Showing the last list.");
    expect(text()).toContain("codex lists no models.");
    await close();

    connect("sd-a", fakeHost([tool("claude", [], { installed: false })]));
    await open();
    expect(text()).toContain("No agent CLI is installed");
    expect(container.querySelector(".settings-models select")).toBeNull();
    expect(container.textContent).toContain("Terminal font size");
  });

  it("never shows or changes another host's models after a switch, however late the answers", async () => {
    const a = fakeHost(hostA);
    const lateModels = deferred<StartTool[]>();
    a.calls.startModels = () => lateModels.promise;
    const b = fakeHost(hostB);
    connect("sd-b", b);
    connect("sd-a", a);
    await open();
    await act(async () => useApp.setState({ activeId: "sd-b" }));
    await flush();
    await act(async () => lateModels.resolve(hostA));
    await flush();
    expect(select("codex")).toBeNull();
    expect(options(select("claude"))).toEqual(["=CLI default", "fish=Fish (fish)"]);
    await choose(select("claude")!, "fish");
    expect(a.patches).toEqual([]);
    expect(b.patches).toEqual([{ default_models: { claude: "fish" } }]);
  });
});
