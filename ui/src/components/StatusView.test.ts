import { act, createElement, Fragment } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServiceClient, ServiceInfo, StartLaunch, StartSettings, StartSettingsPatch, StartTool } from "../api/client";
import { useStart } from "../start";
import { loadStartSettings, useStartSettingsStore } from "../startSettings";
import { connectionClient, useApp } from "../store";
import { SettingsDialog } from "./SettingsDialog";
import { StartView } from "./StartView";
import { StatusView } from "./StatusView";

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
  calls: {
    service(): Promise<Partial<ServiceInfo>>;
    updateInfo(): Promise<null>;
    startModels(): Promise<StartTool[]>;
    startSettings(): Promise<StartSettings>;
    saveStartSettings(patch: StartSettingsPatch): Promise<StartSettings>;
  };
}

function fakeHost(tools: StartTool[], defaults: Record<string, string | null> = {}, name = "box"): Host {
  const host: Host = {
    tools,
    settings: { probe_tool: "claude", probe_model: null, default_models: { ...defaults }, idle_hours: 7 } as StartSettings,
    patches: [] as StartSettingsPatch[],
    commit(patch: StartSettingsPatch) {
      host.settings = { ...host.settings, ...patch, default_models: { ...host.settings.default_models, ...patch.default_models } } as StartSettings;
      return structuredClone(host.settings);
    },
    calls: {
      service: async () => ({ name, version: "1", ref: "v1", commit: "running", checkout_commit: "checkout" }),
      updateInfo: async () => null,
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

function connect(id: string, host: Host): ServiceClient {
  const connection = useApp.getState().connections.find((c) => c.id === id)!;
  return Object.assign(connectionClient(connection), host.calls);
}

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const select = (name: string, scope = ".status-view") => container.querySelector<HTMLSelectElement>(`${scope} select[aria-label="${name} default model"]`);
const options = (s: HTMLSelectElement | null) => [...(s?.options ?? [])].map((o) => `${o.value}=${o.textContent}`);
const alert = () => container.querySelector(".model-defaults [role=alert]")?.textContent;
const text = () => container.querySelector(".model-defaults")!.textContent;
async function choose(s: HTMLSelectElement, value: string) {
  await act(async () => { s.value = value; s.dispatchEvent(new Event("change", { bubbles: true })); });
  await flush();
}
async function open(withStart = false) {
  await act(async () => root.render(createElement(Fragment, null, withStart ? createElement(StartView) : null, createElement(StatusView, { onClose: () => undefined }))));
  await flush();
}
async function close() {
  await act(async () => root.render(createElement(Fragment)));
}

beforeEach(() => {
  useApp.setState({ connections: [{ id: "sd-a", label: "A", url: "http://a.test", token: "" }, { id: "sd-b", label: "B", url: "http://b.test", token: "" }], activeId: "sd-a" });
  useStartSettingsStore.setState({ entries: new Map() });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.restoreAllMocks();
});

it("opens client Settings with version information and makes no model setup requests", async () => {
  const client = connect("sd-a", fakeHost(hostA));
  const models = vi.spyOn(client, "startModels");
  const refresh = vi.spyOn(client, "refreshCatalogueOnce");
  const read = vi.spyOn(client, "startSettings");
  const save = vi.spyOn(client, "saveStartSettings");
  await act(async () => root.render(createElement(SettingsDialog)));
  const dialog = container.querySelector("dialog")!;
  for (const label of ["Theme", "Terminal font size", "Terminal drawing", "This app", "box", "v1 (running), checkout after a restart"]) {
    expect(dialog.textContent).toContain(label);
  }
  expect(dialog.querySelectorAll("select")).toHaveLength(2);
  expect(dialog.textContent).not.toContain("Default models");
  for (const call of [models, refresh, read, save]) expect(call).not.toHaveBeenCalled();
});

describe("Status default models", () => {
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

  it("shares defaults with Start and launches with the explicit session choice", async () => {
    const client = connect("sd-a", fakeHost(hostA));
    const launchStart = vi.fn(async (_body: StartLaunch) => ({ id: "test-session" }));
    Object.assign(client, {
      probeStart: async () => ({ id: "probe", title: "Test", name: "test", task: "test", tool: "claude", model: "cat-2", cwd: "/work", candidates: [] }),
      launchStart,
    });
    await open(true);
    await act(async () => container.querySelector<HTMLButtonElement>("button.start-gear")!.click());
    await choose(select("claude")!, "cat-2");
    expect(select("claude", ".start-view")!.value).toBe("cat-2");
    await choose(select("codex", ".start-view")!, "dog-1");
    expect(select("codex")!.value).toBe("dog-1");

    await act(async () => useStart.getState().send(client, "test"));
    const button = (label: string) => [...container.querySelectorAll<HTMLButtonElement>(".start-actions button")].find((b) => b.textContent === label)!;
    await act(async () => button("Change").click());
    await choose(container.querySelector('.start-editor option[value="cat-1"]')!.closest("select")!, "cat-1");
    await act(async () => button("Launch").click());
    expect(launchStart).toHaveBeenCalledWith(expect.objectContaining({ tool: "claude", model: "cat-1", changed: ["model"] }));
    expect(select("claude")!.value).toBe("cat-2");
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
    for (const call of ["startModels", "startSettings"] as const) {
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
    expect(container.querySelector(".model-defaults select")).toBeNull();
  });

  it("keeps late catalogue, settings and service metadata on their original connection", async () => {
    const a = fakeHost(hostA, { claude: "cat-1" }, "host A");
    const b = fakeHost(hostB, { claude: "fish" }, "host B");
    const lateModels = deferred<StartTool[]>();
    const lateSettings = deferred<StartSettings>();
    const lateService = deferred<Partial<ServiceInfo>>();
    const nextModels = deferred<StartTool[]>();
    const service = a.calls.service;
    a.calls.startModels = () => lateModels.promise;
    a.calls.startSettings = () => lateSettings.promise;
    a.calls.service = () => lateService.promise;
    b.calls.startModels = () => nextModels.promise;
    connect("sd-b", b);
    connect("sd-a", a);
    await open();
    expect(text()).toContain("Loading models");
    await act(async () => useApp.setState({ activeId: "sd-b" }));
    expect(select("claude")).toBeNull();
    await act(async () => nextModels.resolve(b.tools));
    const info = await service();
    await act(async () => {
      lateModels.resolve(a.tools);
      lateSettings.resolve(a.settings);
      lateService.resolve(info);
    });
    expect(text()).toContain("Default models on host B");
    expect(select("codex")).toBeNull();
    expect(options(select("claude"))).toEqual(["=CLI default", "fish=Fish (fish)"]);
    expect(select("claude")!.value).toBe("fish");
    await choose(select("claude")!, "");
    expect(a.patches).toEqual([]);
    expect(b.patches).toEqual([{ default_models: { claude: null } }]);
  });

  it.each(["success", "failure"])("keeps queued writes on the original connection after a late save %s", async (result) => {
    const a = fakeHost(hostA, { claude: "cat-1" }, "host A");
    const b = fakeHost(hostB, { claude: "fish" }, "host B");
    const late = deferred<StartSettings>();
    const nextSettings = deferred<StartSettings>();
    b.calls.startSettings = () => nextSettings.promise;
    const save = a.calls.saveStartSettings;
    a.calls.saveStartSettings = (patch: StartSettingsPatch) => {
      if (a.patches.length) return save(patch);
      a.patches.push(patch);
      return late.promise;
    };
    connect("sd-b", b);
    connect("sd-a", a);
    await open();
    await choose(select("claude")!, "cat-2");
    await choose(select("codex")!, "dog-1");
    expect(a.patches).toEqual([{ default_models: { claude: "cat-2" } }]);

    await act(async () => useApp.setState({ activeId: "sd-b" }));
    expect(text()).toContain("Loading models");
    expect(select("claude")).toBeNull();
    expect(select("codex")).toBeNull();
    await act(async () => nextSettings.resolve(b.settings));
    expect(select("claude")!.value).toBe("fish");
    await choose(select("claude")!, "");
    await act(async () => {
      if (result === "success") late.resolve(a.commit(a.patches[0]));
      else late.reject(new Error("host A disk full"));
    });
    await flush();

    expect(a.patches).toEqual([{ default_models: { claude: "cat-2" } }, { default_models: { codex: "dog-1" } }]);
    expect(a.settings.default_models).toEqual({ claude: result === "success" ? "cat-2" : "cat-1", codex: "dog-1" });
    expect(b.patches).toEqual([{ default_models: { claude: null } }]);
    expect(select("claude")!.value).toBe("");
    expect(select("codex")).toBeNull();
    expect(alert()).toBeUndefined();
    expect(text()).not.toContain("Saving");
  });
});
