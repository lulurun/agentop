import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { activeClient, useApp } from "../../store";
import type { PluginContext } from "../types";
import { choose as chooseIn, combo, optionsOf } from "../../components/selectTest";
import { NewProject, resolveSelection, type Agent } from "./NewProject";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const agents: Agent[] = [
  { tool: "claude", installed: true, models: [{ id: null, label: "Configured default" }, { id: "cat-big", label: "Cat Big" }, { id: "cat-small", label: "Cat Small" }] },
  { tool: "codex", installed: true, models: [{ id: "dog-mid", label: "Dog Mid" }] },
  { tool: "antigravity", installed: false, models: [{ id: "bird", label: "Bird" }] },
];

let container: HTMLDivElement;
let root: Root;
let answer: (rows: Agent[]) => void;
let asked: number;
let plugin: PluginContext;

const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const select = (label: string) => combo(container, label);
// A disabled picker can't open; its one visible row is the evidence.
const options = async (label: string) => (select(label).disabled ? [`${select(label).dataset.value}=${select(label).textContent}`] : optionsOf(select(label)));
const choose = (label: string, value: string) => chooseIn(select(label), value);

beforeEach(() => {
  useApp.setState({ activeId: `relay-test-${Math.random()}` });
  asked = 0;
  plugin = {
    client: {
      get: (path: string) => {
        if (path === "/projects/closed") return Promise.resolve([]);
        expect(path).toBe("/agents");
        asked += 1;
        return new Promise<Agent[]>((resolve) => { answer = resolve; });
      },
    },
  } as unknown as PluginContext;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  act(() => root.render(createElement(NewProject, { plugin })));
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

it("fills the role pickers from the discovered catalogue once it arrives, and swaps models with the tool", async () => {
  expect(await options("Paxton tool")).toEqual(["=Loading…"]);
  expect(select("Paxton model").disabled).toBe(true);
  await act(async () => answer(agents));
  await flush();

  expect(await options("Paxton tool")).toEqual(["claude=claude", "codex=codex"]);
  expect(select("Paxton tool").dataset.value).toBe("codex");
  expect(await options("Paxton model")).toEqual(["=Configured default", "dog-mid=Dog Mid"]);

  await choose("Paxton tool", "claude");
  expect(select("Paxton model").dataset.value).toBe("");
  expect(await options("Paxton model")).toEqual(["=Configured default", "cat-big=Cat Big", "cat-small=Cat Small"]);
  await choose("Paxton model", "cat-small");
  expect(select("Paxton model").dataset.value).toBe("cat-small");

  await choose("Paxton tool", "codex");
  expect(select("Paxton model").dataset.value).toBe("");
  expect(await options("Paxton model")).toEqual(["=Configured default", "dog-mid=Dog Mid"]);
  expect(select("Fox tool").dataset.value).toBe("codex");
});

it("says so when no CLI is installed and cannot create", async () => {
  await act(async () => answer([{ ...agents[2] }]));
  await flush();
  expect(await options("Fox tool")).toEqual(["=No agent tool installed"]);
  expect(container.textContent).toContain("No agent tool is installed on this service.");
  expect(container.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled).toBe(true);
});

it("drops a stored tool or model the latest catalogue no longer offers", () => {
  const installed = agents.filter((a) => a.installed);
  expect(resolveSelection({ tool: "claude", model: "cat-big" }, installed)).toEqual({ tool: "claude", model: "cat-big" });
  expect(resolveSelection({ tool: "claude", model: "gone" }, installed)).toEqual({ tool: "claude", model: "" });
  expect(resolveSelection({ tool: "antigravity", model: "bird" }, installed)).toEqual({ tool: "codex", model: "" });
  expect(resolveSelection({ tool: "", model: "" }, [installed[0]])).toEqual({ tool: "claude", model: "" });
  expect(resolveSelection({ tool: "claude", model: "x" }, undefined)).toEqual({ tool: "claude", model: "x" });
});

it("asks for the agents only once the connection's first model refresh has settled", async () => {
  act(() => root.unmount());
  const original = useApp.getState();
  const id = `relay-wait-${Math.random()}`;
  useApp.setState({ connections: [...original.connections, { id, label: id, url: `http://${id}`, token: "t" }] as never, activeId: id });
  let refreshed: () => void = () => undefined;
  const ready = vi.spyOn(activeClient(useApp.getState()), "catalogueReady").mockReturnValue(new Promise<void>((resolve) => { refreshed = resolve; }));
  try {
    asked = 0;
    root = createRoot(container);
    act(() => root.render(createElement(NewProject, { plugin })));
    await flush();
    expect(ready).toHaveBeenCalled();
    expect(asked).toBe(0);
    expect(await options("Paxton tool")).toEqual(["=Loading…"]);

    await act(async () => refreshed());
    await flush();
    expect(asked).toBe(1);
    await act(async () => answer(agents));
    await flush();
    expect(await options("Paxton tool")).toEqual(["claude=claude", "codex=codex"]);
  } finally {
    act(() => useApp.setState({ connections: original.connections }));
  }
});
