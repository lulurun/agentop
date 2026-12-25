import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import { choose, combo, valueOf } from "../../components/selectTest";
import type { PluginContext } from "../types";
import { listsOf, moveUp, ProviderPolicy, type PolicyReport, type ProviderRow } from "./ProviderPolicy";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const row = (tool: string, role: ProviderRow["role"], more: Partial<ProviderRow> = {}): ProviderRow =>
  ({ tool, role, available: role !== "excluded", detail: null, used_by: [], ...more });
const report = (more: Partial<PolicyReport> = {}): PolicyReport => ({ configured: true, problem: null, token: "t1", warnings: [],
  providers: [row("claude", "preferred", { used_by: ["Fox"] }), row("codex", "fallback", { available: false, detail: "not installed" }),
    row("antigravity", "excluded")], ...more });
const none = report({ configured: false, token: "none", providers: ["codex", "claude", "antigravity"].map((t) => row(t, "unlisted")) });

let container: HTMLDivElement;
let root: Root;
const client = { get: vi.fn(), post: vi.fn(), delete: vi.fn() };
const plugin = { client } as unknown as PluginContext;
const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
const render = async (token?: string) => {
  act(() => root.render(createElement(ProviderPolicy, { plugin, project: "pilot", token })));
  await flush();
};
const button = (name: string) => [...container.querySelectorAll("button")].find((b) => (b.getAttribute("aria-label") ?? b.textContent) === name)!;
const click = async (name: string) => { await act(async () => button(name).click()); await flush(); };

beforeEach(() => {
  Object.values(client).forEach((call) => call.mockReset());
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});
afterEach(() => { act(() => root.unmount()); container.remove(); });

it("keeps the order shown within each list", () => {
  const rows = [row("codex", "preferred"), row("claude", "preferred"), row("antigravity", "excluded")];
  expect(listsOf(rows)).toEqual({ prefer: ["codex", "claude"], fallback: [], exclude: ["antigravity"] });
  expect(listsOf(moveUp(rows, 1)).prefer).toEqual(["claude", "codex"]);
  expect(rows[0].tool).toBe("codex");
});

it("asks for nothing without a policy until it is edited, then saves the whole policy", async () => {
  await render();
  expect(client.get).not.toHaveBeenCalled();
  expect(container.textContent).toContain("Relay chooses among every installed tool");
  client.get.mockResolvedValue(none);
  await click("Edit provider preferences");
  await choose(combo(container, "claude"), "preferred");
  await choose(combo(container, "codex"), "fallback");
  await choose(combo(container, "antigravity"), "excluded");
  client.post.mockResolvedValue(report());
  await click("Save");
  expect(client.post).toHaveBeenCalledWith("/projects/pilot/providers", { prefer: ["claude"], fallback: ["codex"], exclude: ["antigravity"], token: "none" });
  expect(container.textContent).toContain("claude: Preferred");
  expect(container.textContent).toContain("antigravity: Excluded");
});

it("shows why a choice is unavailable, in the list and while editing", async () => {
  client.get.mockResolvedValue(report({ excluded_open: ["W3"] }));
  await render("t1");
  expect(container.textContent).toContain("codex: Fallback (can't be used now: not installed)");
  expect(container.textContent).toContain("Still open on an excluded tool: W3");
  await click("Edit provider preferences");
  expect(container.textContent).toContain("Can't be used now: not installed.");
  expect(container.textContent).toContain("Fox runs on it, so it can't be excluded.");
  await click("Remove preferences");
  expect(client.delete).toHaveBeenCalledWith("/projects/pilot/providers?token=t1");
});

it("keeps the edit and says why when a save is refused", async () => {
  client.get.mockResolvedValue(report());
  await render("t1");
  await click("Edit provider preferences");
  await choose(combo(container, "claude"), "excluded");
  client.post.mockRejectedValue(new ApiError(409, "Fox is set to claude"));
  await click("Save");
  expect(container.querySelector('[role="alert"]')?.textContent).toBe("Fox is set to claude");
  expect(valueOf(combo(container, "claude"))).toBe("excluded");
  await click("Cancel");
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(container.textContent).toContain("claude: Preferred");
});

it("reads the policy again when another client changes or removes it", async () => {
  client.get.mockResolvedValue(report());
  await render("t1");
  client.get.mockResolvedValue(report({ token: "t2", providers: [row("codex", "preferred")] }));
  await render("t2");
  expect(container.textContent).toContain("codex: Preferred");
  await render();
  expect(container.textContent).toContain("No preferences");
});

it("says that nothing starts when the policy cannot be read", async () => {
  client.get.mockResolvedValue(report({ configured: false, problem: "settings.providers is missing", token: "none" }));
  await render("lost");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("No agent starts in this project");
  expect(container.textContent).toContain("settings.providers is missing");
  expect(container.textContent).not.toContain("chooses among every");
});

it("tells an older service apart from other failures", async () => {
  await render();
  client.get.mockRejectedValue(new ApiError(404, "Not Found"));
  await click("Edit provider preferences");
  expect(container.querySelector('[role="alert"]')?.textContent).toContain("too old for provider preferences");
  client.get.mockRejectedValue(new ApiError(404, "No such project"));
  await click("Edit provider preferences");
  expect(container.querySelector('[role="alert"]')?.textContent).toBe("No such project");
});
