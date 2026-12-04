import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { PluginContext } from "../types";
import type { projectState } from "./state";
import { ClosedProjects, type MigrationSelections } from "./ClosedProjects";

const app = vi.hoisted(() => ({ activeId: "one", closeTabsIn: vi.fn() }));
vi.mock("../../store", () => ({
  useApp: Object.assign((selector: (s: typeof app) => unknown) => selector(app), { getState: () => app }),
  isShown: (_app: unknown, owner: { connection: string }) => owner.connection === app.activeId,
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
let get: ReturnType<typeof vi.fn>;
let post: ReturnType<typeof vi.fn>;
let state: ReturnType<typeof projectState>;
const row = { name: "old", folder: "/projects/old", owner: "projects", created_at: 1 };
const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
function render(migration?: MigrationSelections) {
  act(() => root.render(createElement(ClosedProjects, { plugin: { client: { get, post } } as unknown as PluginContext, state, busy: false, migration })));
}
async function click(label: string) {
  await act(async () => {
    [...container.querySelectorAll("button")].find((b) => (b.getAttribute("aria-label") ?? b.textContent) === label)!.click();
  });
}

beforeEach(() => {
  app.activeId = "one";
  app.closeTabsIn.mockReset();
  get = vi.fn().mockResolvedValue([row]);
  post = vi.fn().mockResolvedValue({});
  state = { FEATURE: "plugin:projects", updateDraft: vi.fn(), listing: { load: vi.fn().mockResolvedValue([]) },
    isCreator: vi.fn(), openProject: vi.fn().mockResolvedValue(undefined) } as unknown as ReturnType<typeof projectState>;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); });

it("lists closed projects and reopens the selected one, refreshing and opening its Coordinator", async () => {
  render();
  await flush();
  expect(get).toHaveBeenCalledWith("/projects/closed");
  expect(container.textContent).toContain("old");
  await click("Reopen old");
  expect(post).toHaveBeenCalledWith("/projects/old/reopen");
  expect(state.listing.load).toHaveBeenCalled();
  expect(state.openProject).toHaveBeenCalledWith("one", "old", true);
});

it("keeps the list available and exposes a failed reopen", async () => {
  post.mockRejectedValue(new Error("Tool missing"));
  render();
  await flush();
  await click("Reopen old");
  expect(state.updateDraft).toHaveBeenLastCalledWith("one", { busy: false, reopening: "", error: "Tool missing" });
  expect(state.openProject).not.toHaveBeenCalled();
  expect(container.textContent).toContain("old");
});

it("does not open a project on another service when a reopen finishes late", async () => {
  let finish: () => void = () => undefined;
  post.mockReturnValue(new Promise<void>((resolve) => { finish = resolve; }));
  render();
  await flush();
  await click("Reopen old");
  app.activeId = "two";
  await act(async () => finish());
  expect(state.openProject).not.toHaveBeenCalled();
  expect(app.closeTabsIn).toHaveBeenCalledWith({ connection: "one", feature: "plugin:projects" }, state.isCreator);
});

it("shows an empty list and lets a failed listing be retried", async () => {
  get.mockRejectedValueOnce(new Error("Offline")).mockResolvedValue([]);
  render();
  await flush();
  expect(container.textContent).toContain("Offline");
  await click("Retry");
  await flush();
  expect(container.textContent).toContain("No closed projects.");
});


it("converts legacy Projects in Relay using the selected tools and opens the converted project", async () => {
  state = { ...state, FEATURE: "plugin:project-relay" };
  const selections = { paxton: { tool: "codex", model: "chosen-model" }, fox: { tool: "claude", model: null } };
  render(selections);
  await flush();
  expect(container.textContent).toContain("Legacy Projects");
  await click("Convert and reopen old");
  expect(post).toHaveBeenCalledWith("/projects/old/migrate", selections);
  expect(state.openProject).toHaveBeenCalledWith("one", "old", true);
  expect(app.closeTabsIn).toHaveBeenCalledWith({ connection: "one", feature: "plugin:project-relay" }, state.isCreator);
});

it("requires valid tool selections for migration while ordinary Relay reopening remains available", async () => {
  state = { ...state, FEATURE: "plugin:project-relay" };
  get.mockResolvedValue([row, { ...row, name: "relay-old", owner: "project-relay" }]);
  render();
  await flush();
  expect(container.querySelector<HTMLButtonElement>('button[aria-label="Convert and reopen old"]')!.disabled).toBe(true);
  expect(container.querySelector<HTMLButtonElement>('button[aria-label="Reopen relay-old"]')!.disabled).toBe(false);
  await click("Reopen relay-old");
  expect(post).toHaveBeenCalledWith("/projects/relay-old/reopen");
});
