import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { ServiceClient, Session, StartDecision, StartSettings, StartSettingsPatch, StartTool } from "../api/client";
import { useStart } from "../start";
import { useStartSettingsStore } from "../startSettings";
import { useActiveClient, useApp } from "../store";
import { StartView, defaultModel } from "./StartView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const model = (id: string, label: string, tier: string) => ({ id, label, tier, aliases: [], description: "" });

const catalogue: StartTool[] = [
  {
    name: "claude", installed: true, can_probe: true, ask_model: "cat-light", quota: null,
    models: [model("cat-light", "Cat Light", "light"), model("cat-big", "Cat Big", "complex")],
  },
  {
    name: "codex", installed: true, can_probe: true, ask_model: null, quota: [{ name: "5h", used_percent: 12 } as never],
    models: [model("dog-small", "Dog Small", "light"), model("dog-mid", "Dog Mid", "standard")],
  },
  { name: "antigravity", installed: false, can_probe: true, ask_model: null, quota: null, models: [model("bird", "Bird", "light")] },
  { name: "other", installed: true, can_probe: false, ask_model: null, quota: null, models: [] },
];

let container: HTMLDivElement;
let root: Root;
let settings: StartSettings;
let saved: StartSettingsPatch[];
let calls: string[];

const fake = { client: null as unknown as ServiceClient };

/** The buffer's own cached client, with its start calls answered here. */
function client(extra: Record<string, unknown> = {}) {
  Object.assign(fake.client, {
    startModels: async () => { calls.push("models"); return catalogue; },
    startSettings: async () => { calls.push("settings"); return settings; },
    recentStarts: async () => { calls.push("recent"); return []; },
    saveStartSettings: async (patch: StartSettingsPatch) => {
      saved.push(patch);
      settings = { ...settings, ...patch, default_models: { ...settings.default_models, ...patch.default_models } } as StartSettings;
      return settings;
    },
    ...extra,
  });
}

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const q = <T extends HTMLElement = HTMLElement>(selector: string) => container.querySelector<T>(selector);
const button = (text: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === text);
const field = (label: string) =>
  [...container.querySelectorAll("label")].find((l) => l.firstChild?.textContent?.trim() === label)?.querySelector("select, input") as HTMLSelectElement;
const options = (select: HTMLSelectElement | null) => [...(select?.options ?? [])].map((o) => `${o.value}=${o.textContent}`);
async function choose(select: HTMLSelectElement, value: string) {
  await act(async () => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function render() {
  await act(async () => root.render(createElement(StartView)));
  await flush();
}

/** The cached client the app hands out for connection `id`. */
function clientOf(id: string): ServiceClient {
  const before = useApp.getState().activeId;
  let found = null as unknown as ServiceClient;
  function Grab() {
    found = useActiveClient();
    return null;
  }
  useApp.setState({ activeId: id });
  const grab = createRoot(document.createElement("div"));
  act(() => grab.render(createElement(Grab)));
  act(() => grab.unmount());
  useApp.setState({ activeId: before });
  return found;
}

beforeEach(() => {
  useApp.setState({
    connections: [{ id: "start-test", url: "http://start.test", token: "" }, { id: "other-test", url: "http://other.test", token: "" }] as never,
    activeId: "start-test",
  });
  fake.client = clientOf("start-test");
  settings = { probe_tool: "claude", probe_model: null, default_models: { claude: null, codex: "dog-mid" }, idle_hours: 24 };
  saved = [];
  calls = [];
  client();
  useStart.setState({ draft: "", pending: [] });
  useStartSettingsStore.setState({ entries: new Map() });
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("Start a session settings", () => {
  it("offers installed probing CLIs, only their light models, and no order controls", async () => {
    await render();
    await act(async () => q("button.start-gear")!.click());
    expect(options(field("Probe CLI"))).toEqual(["claude=claude", "codex=codex"]);
    expect(options(field("Probe model"))).toEqual(["=CLI default (Cat Light)", "cat-light=Cat Light"]);
    expect(container.textContent).not.toContain("Order");
    expect(container.querySelector("[aria-label^='Move']")).toBeNull();

    await choose(field("Probe CLI"), "codex");
    expect(saved).toEqual([{ probe_tool: "codex", probe_model: null }]);
    expect(options(field("Probe model"))).toEqual(["=CLI default", "dog-small=Dog Small"]);
    await choose(field("Probe model"), "dog-small");
    expect(saved[1]).toEqual({ probe_model: "dog-small" });
  });

  it("chooses each installed CLI's default session model from the catalogue", async () => {
    settings.default_models.antigravity = "retired-model";
    await render();
    await act(async () => q("button.start-gear")!.click());
    const select = (tool: string) => q<HTMLSelectElement>(`select[aria-label="${tool} default model"]`);
    expect(select("antigravity")).toBeNull();
    expect(select("claude")!.value).toBe("");
    expect(options(select("claude"))).toEqual(["=CLI default", "cat-light=Cat Light", "cat-big=Cat Big"]);
    expect(select("codex")!.value).toBe("dog-mid");
    expect(container.textContent).toContain("5h 12%");

    await choose(select("claude")!, "cat-big");
    expect(saved).toEqual([{ default_models: { claude: "cat-big" } }]);
    expect(select("codex")!.value).toBe("dog-mid");
    expect(settings.default_models.antigravity).toBe("retired-model");
    await choose(select("codex")!, "");
    expect(saved[1]).toEqual({ default_models: { codex: null } });
  });

  it("keeps a saved model the catalogue no longer has visible as unavailable", async () => {
    settings.default_models = { claude: "gone" };
    await render();
    await act(async () => q("button.start-gear")!.click());
    expect(options(q<HTMLSelectElement>('select[aria-label="claude default model"]'))[1]).toBe("gone=gone (unavailable)");
  });

  it("drops a save answered after switching connection, success or failure", async () => {
    const replies: { resolve: (s: StartSettings) => void; reject: (e: Error) => void }[] = [];
    client({ saveStartSettings: () => new Promise<StartSettings>((resolve, reject) => replies.push({ resolve, reject })) });
    const other = clientOf("other-test");
    Object.assign(other, {
      startModels: async () => catalogue,
      startSettings: async () => ({ probe_tool: "codex", probe_model: "dog-small", default_models: { claude: "cat-light" }, idle_hours: 5 }),
    });
    await render();
    await act(async () => q("button.start-gear")!.click());
    await choose(q<HTMLSelectElement>('select[aria-label="claude default model"]')!, "cat-big");
    await choose(field("Probe CLI"), "codex");
    // The second waits for the first's answer.
    expect(replies).toHaveLength(1);

    await act(async () => useApp.setState({ activeId: "other-test" }));
    await flush();
    const shown = () => [field("Probe CLI").value, field("Probe model").value, q<HTMLSelectElement>('select[aria-label="claude default model"]')!.value];
    expect(shown()).toEqual(["codex", "dog-small", "cat-light"]);

    await act(async () => replies[0].resolve({ ...settings, probe_tool: "claude", default_models: { claude: "cat-big" } }));
    await act(async () => replies[1].reject(new Error("old service said no")));
    await flush();
    expect(shown()).toEqual(["codex", "dog-small", "cat-light"]);
    expect(container.querySelector("[role=alert]")).toBeNull();
  });

  it("gives a tool's default model only while the catalogue offers it", () => {
    expect(defaultModel(catalogue, "codex", { codex: "dog-mid" })).toBe("dog-mid");
    expect(defaultModel(catalogue, "codex", { codex: "gone" })).toBeNull();
    expect(defaultModel(catalogue, "claude", { claude: null })).toBeNull();
    expect(defaultModel(catalogue, "missing", {})).toBeNull();
  });
});

describe("Start a session rows", () => {
  const decision = { id: "d1", title: "Fix it", name: "fix-it", task: "fix it", tool: "claude", model: "cat-light", cwd: "/work", candidates: [] } as unknown as StartDecision;

  it("lists no past sessions, and a launched session leaves the buffer", async () => {
    let launched: (s: Session) => void = () => undefined;
    client({
      probeStart: async () => decision,
      launchStart: () => new Promise<Session>((resolve) => { launched = resolve; }),
    });
    const original = useApp.getState();
    act(() => useApp.setState({ rememberSession: () => false }));
    try {
      await render();
      expect(calls).not.toContain("recent");
      expect(q(".start-rows")).toBeNull();

      act(() => useStart.getState().send(fake.client, "please fix it"));
      expect(q(".start-row")?.dataset.phase).toBe("probing");
      await flush();
      expect(q(".start-row")?.dataset.phase).toBe("counting");
      await act(async () => button("Launch now")!.click());
      expect(q(".start-row")?.dataset.phase).toBe("launching");
      await act(async () => launched({ id: "s9" } as Session));
      await flush();
      expect(q(".start-rows")).toBeNull();
      expect(container.textContent).not.toContain("Launched");
    } finally {
      act(() => useApp.setState({ rememberSession: original.rememberSession }));
    }
  });

  it("swaps the model list with the agent and takes that agent's default model", async () => {
    client({ probeStart: async () => decision });
    await render();
    act(() => useStart.getState().send(fake.client, "please fix it"));
    await flush();
    await act(async () => button("Change")!.click());
    expect(field("Model").value).toBe("cat-light");
    expect(options(field("Model"))).toEqual(["=CLI default", "cat-light=Cat Light (light)", "cat-big=Cat Big (complex)"]);

    await choose(field("Agent"), "codex");
    expect(field("Model").value).toBe("dog-mid");
    expect(options(field("Model"))).toEqual(["=CLI default", "dog-small=Dog Small (light)", "dog-mid=Dog Mid (standard)"]);
    expect(useStart.getState().pending[0].choice).toMatchObject({ tool: "codex", model: "dog-mid" });
    expect(useStart.getState().pending[0].changed).toEqual(["tool"]);

    await choose(field("Agent"), "claude");
    expect(field("Model").value).toBe("");
    act(() => useStart.getState().dismiss(useStart.getState().pending[0].key));
  });
});
