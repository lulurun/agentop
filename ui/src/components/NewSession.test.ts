import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, type StartTool } from "../api/client";
import { activeClient, useApp } from "../store";
import { NewSession } from "./NewSession";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const model = (id: string) => ({ id, label: id, tier: "standard", aliases: [], description: "" });
const tool = (name: string, models: string[], installed = true): StartTool => ({ name, installed, quota: null, models: models.map(model) });
const original = useApp.getState();
const client = () => activeClient(useApp.getState());
let host: HTMLDivElement;
let root: Root;

const field = <T extends HTMLElement>(label: string) =>
  [...host.querySelectorAll("label")].find((l) => l.textContent!.trim().startsWith(label))!.querySelector<T>("input, select")!;
const button = (text: string) => [...host.querySelectorAll("button")].find((b) => b.textContent === text)!;
const type = (el: HTMLInputElement | HTMLSelectElement, value: string) =>
  act(async () => {
    const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
const name = () => field<HTMLInputElement>("Name");
const folder = () => field<HTMLInputElement>("Working directory");
const harness = () => field<HTMLSelectElement>("Harness");
const models = () => field<HTMLSelectElement>("Model");

beforeEach(async () => {
  useApp.setState({ connections: [{ id: "ns", label: "A", url: "http://a.test", token: "t" }], activeId: "ns" });
  const c = client();
  vi.spyOn(c, "startModels").mockResolvedValue([tool("absent", ["x"], false), tool("claude", ["cat-1", "cat-2"]), tool("codex", ["dog-1"])]);
  vi.spyOn(c, "startSettings").mockResolvedValue({ default_models: { claude: "cat-2", codex: "gone" } });
  vi.spyOn(c, "dirs").mockImplementation(async (path) => {
    if (path === "/nope") throw new ApiError(404, "No such directory: /nope");
    return path === "~" ? { path: "/home/me", parent: "/home", dirs: ["code"] } : { path, parent: "/home/me", dirs: [] };
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(createElement(NewSession, { onClose: () => {} })));
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  useApp.setState(original);
});

it("starts in the service user's home, on the first installed harness and its default model", async () => {
  expect(folder().value).toBe("/home/me");
  expect(harness().value).toBe("claude");
  expect(models().value).toBe("cat-2");
  // A default its harness no longer lists isn't offered.
  await type(harness(), "codex");
  expect(models().value).toBe("");
  expect([...models().options].map((o) => o.value)).toEqual(["", "dog-1"]);
});

it("starts the session as filled in, and opens it in place of the page", async () => {
  const start = vi.spyOn(client(), "start").mockResolvedValue({ id: "dev-1" } as never);
  const openTabIn = vi.fn();
  const closeTabsIn = vi.fn();
  useApp.setState({ openTabIn, closeTabsIn });
  expect(button("Start session").disabled).toBe(true);
  await type(name(), "dev");
  await act(async () => button("code").click());
  await act(async () => button("Start session").click());
  expect(start).toHaveBeenCalledWith("default", { tool: "claude", name: "dev", work_dir: "/home/me/code", model: "cat-2" });
  expect(openTabIn.mock.calls[0][1]).toEqual({ kind: "session", sessionId: "dev-1" });
  expect(closeTabsIn).toHaveBeenCalledOnce();
});

it("refuses a bad name or folder, and shows why a start failed", async () => {
  await type(name(), "-bad");
  expect(button("Start session").disabled).toBe(true);
  await type(name(), "dev");
  await type(folder(), "/nope");
  expect(host.textContent).toContain("No such directory: /nope");
  expect(button("Start session").disabled).toBe(true);
  await act(async () => button("Home").click());
  vi.spyOn(client(), "start").mockRejectedValue(new ApiError(400, "A session called dev is already in default"));
  await act(async () => button("Start session").click());
  expect(host.textContent).toContain("A session called dev is already in default");
  expect(name().value).toBe("dev");
});
