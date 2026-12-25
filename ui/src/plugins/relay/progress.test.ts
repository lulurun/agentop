import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, ServiceClient, type PluginInfo, type Session } from "../../api/client";
import type { PluginContext } from "../types";
import { DetailsPanel } from "../../components/DetailsPanel";
import { choose, combo, optionsOf } from "../../components/selectTest";
import { Workbench } from "../../components/Workbench";
import { useApp, layoutOf } from "../../store";
import { plugin as relayPlugin } from "./index";
import { ProgressViewer } from "./ProgressViewer";
import { actionCompletion, when, byAction, byLatestClosure, canOpen, chosenAfter, consideredText, latestOnly, pick, progressPath, resultMeta, type Progress, type ResultFile, type TaskRow } from "./progress";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function task(id: string, fields: Partial<TaskRow> = {}): TaskRow {
  return {
    id, generation: 2, action: "M1A1", unlinked: false, session: "dev", tool: "claude", model: null, status: "accepted",
    state: "accepted", blocked: false, opened_at: 1_700_000_000, opened_approx: false, closed_at: 1_700_000_100,
    closed_approx: false, input: { goal: `${id} goal`, accept: ["tests pass"], artifact: "results/dev.md", brief: null },
    rounds: [{ round: 1, summary: `${id} summary`, feedback: null }], checked: "ran it", note: null, sources: ["markdown"],
    raw: null, ...fields,
  };
}

function progress(fields: Partial<Progress> = {}): Progress {
  return {
    project: "alpha", generations: [2, 1], current: 2, generation: 2, fallback: false,
    direction: "# Direction 2\n\nShip the viewer.", direction_placeholder: false, plan: "# Plan 2\n\n## M1 Build  [in progress]",
    active: [task("P2_M1A1-3", { status: "open", state: "awaiting review", blocked: true, closed_at: null })],
    completed: [task("P2_M1A1-2"), task("P2_M1A1-1", { status: "failed", state: "failed", note: "never started" })],
    notes: [{ id: "P2_M1A1 note 1", action: "M1A1", by: "owner", recorded: "2026-11-25 10:00", recorded_at: 1_700_000_000, body: "Answered" }],
    issues: [], missing: { track: false, direction: false, plan: false, executions: false }, legacy: false, ...fields,
  };
}

const session = (fields: Partial<Session> = {}) =>
  ({ id: "s1", managed: true, display_name: "Paxton", project: "alpha", ...fields }) as Session;

describe("helpers", () => {
  it("encodes the project and asks for a direction only when one is picked", () => {
    expect(progressPath("a b/c", null)).toBe("/projects/a%20b%2Fc/progress");
    expect(progressPath("alpha", 10)).toBe("/projects/alpha/progress?generation=10");
  });

  it("follows a new current direction, keeps a picked one, and follows again when it is gone", () => {
    expect(chosenAfter({ follow: true, generation: 2 }, progress({ current: 3, generation: 3 }))).toEqual({ follow: true, generation: 3 });
    expect(chosenAfter(pick(1, 2), progress({ current: 3, generation: 1 }))).toEqual({ follow: false, generation: 1 });
    expect(chosenAfter(pick(1, 2), progress({ current: 3, generation: 3, fallback: true }))).toEqual({ follow: true, generation: 3 });
    expect(pick(2, 2).follow).toBe(true);
  });

  it("uses only the newest request's answer", () => {
    const requests = latestOnly();
    const first = requests.begin();
    const second = requests.begin();
    expect([first(), second()]).toEqual([false, true]);
    requests.cancel();
    expect(second()).toBe(false);
  });
});

interface Pending {
  path: string;
  resolve(value: unknown): void;
  reject(error: unknown): void;
}

let container: HTMLDivElement;
let root: Root;
let calls: Pending[];
const plugin = {
  id: "relay",
  client: { get: (path: string) => new Promise((resolve, reject) => calls.push({ path, resolve, reject })) },
} as unknown as PluginContext;

function render(project = "alpha") {
  act(() => root.render(createElement(ProgressViewer, { key: project, plugin, project })));
}

async function settle() {
  await act(async () => {
    for (let i = 0; i < 5; i++) await Promise.resolve();
  });
}

const q = <T extends Element = HTMLElement>(selector: string) => container.querySelector<T & HTMLElement>(selector);
const byText = (selector: string, text: string) =>
  [...container.querySelectorAll<HTMLElement>(selector)].find((el) => el.textContent?.trim() === text);
const click = (el: HTMLElement | undefined | null) => act(() => el!.click());

beforeEach(() => {
  calls = [];
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("Relay workbench", () => {
  it("shows the project's permanent Paxton and Progress tabs, and keeps the side panel available", async () => {
    const original = useApp.getState();
    const feature = "plugin:relay";
    const info = { id: "relay", state: "enabled", ui: ["feature"] } as PluginInfo;
    const paxton = session({ status: "running" });
    const worker = session({ id: "s2", display_name: "worker", status: "running" });
    const status = { run_state: "idle", decisions: [], roles: { paxton: { tool: "codex", effective_model: "default" } } };
    const summary = { run_state: "idle", open_questions: 0, roles: status.roles };
    const projectClient = { ...plugin, client: { ...plugin.client,
      get: async (path: string) => path.endsWith("/status/summary") ? summary : path.endsWith("/status") ? status : [{ name: "alpha", folder: "/alpha" }] } } as PluginContext;
    const client = vi.spyOn(ServiceClient.prototype, "plugin").mockReturnValue(plugin.client);
    const Right = relayPlugin.feature!.right!;
    const Left = relayPlugin.feature!.left!;
    const pane = (side: string) => container.querySelector<HTMLElement>(`[data-test-panel="${side}"]`)!;
    // Picking a project reads its layout.json first; this one has none.
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    vi.stubGlobal("fetch", async (url: string) => new Response(null, { status: String(url).endsWith("/projects/alpha/layout") ? 204 : 404 }));
    try {
      act(() => useApp.setState({
        connections: [{ id: original.activeId, label: "Local", url: "http://localhost", token: "" }],
        features: { [original.activeId]: feature },
        layouts: {}, selected: {}, folded: [], plugins: [info], pluginsLoaded: true,
        sessions: { s1: paxton, s2: worker },
        act: (async () => [paxton, worker]) as typeof original.act,
      }));
      act(() => root.render(createElement("div", null,
        createElement("aside", { "data-test-panel": "left" }, createElement(Left, { plugin: projectClient })),
        createElement(Workbench, { feature, background: null, renderSession: () => "Terminal" }),
        createElement("aside", { "data-test-panel": "right" }, createElement(Right, { plugin: projectClient })),
      )));
      await settle();
      click(pane("left").querySelector<HTMLButtonElement>(".project-pick"));
      await settle();
      const leftArea = q('[data-area="left"]')!;
      const rightArea = q('[data-area="right"]')!;
      expect([...leftArea.querySelectorAll('[role="tab"]')].map((t) => t.textContent)).toEqual(["Paxton: alpha"]);
      expect([...rightArea.querySelectorAll('[role="tab"]')].map((t) => t.textContent)).toEqual(["Progress: alpha"]);
      // The Paxton tab shows its session's terminal, and selects it for Details.
      expect(leftArea.textContent).toContain("Terminal");
      expect(byText("button", "Progress Viewer")).toBeUndefined();
      expect(layoutOf(useApp.getState()).right?.tabs).toHaveLength(1);
      expect(container.querySelectorAll(".tab-close")).toHaveLength(0);
      expect(pane("right").textContent).toContain("Paxton");
      expect(pane("right").querySelector(".panel-section[aria-label=\"Actions\"]")).not.toBeNull();
      for (const side of ["left", "right"]) expect(pane(side).querySelector('[role="tablist"]')).toBeNull();
      expect(calls.map((c) => c.path)).toEqual(["/projects/alpha/progress"]);
      calls[0].resolve(progress());
      await settle();
      expect(rightArea.textContent).toContain("Ship the viewer.");
      // Neither closes with the middle button, nor has a menu to close or move it with.
      const fixedTab = rightArea.querySelector<HTMLElement>('[role="tab"]')!;
      act(() => { fixedTab.dispatchEvent(new MouseEvent("auxclick", { bubbles: true, button: 1 })); });
      act(() => { fixedTab.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true })); });
      expect(q('[role="menu"]')).toBeNull();
      expect(q('[data-area="right"] [role="tab"]')?.textContent).toBe("Progress: alpha");
      act(() => useApp.getState().select(worker.id));
      expect([...q('[data-area="left"]')!.querySelectorAll('[role="tab"]')].map((t) => t.textContent)).toEqual(["Paxton: alpha", "worker"]);
      expect(byText("button", "Progress Viewer")).toBeUndefined();
      expect(pane("right").querySelector(".panel-section[aria-label=\"Actions\"]")).not.toBeNull();
    } finally {
      act(() => root.render(null));
      act(() => useApp.setState(original));
      client.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("ends shared session Details with Actions and retains Stop confirmation", () => {
    const original = useApp.getState();
    const running = session({ project: "default", display_name: "worker", status: "running" });
    try {
      act(() => useApp.setState({ features: {}, layouts: {}, folded: [], sessions: { s1: running }, selected: { [original.activeId]: "s1" } }));
      act(() => root.render(createElement(DetailsPanel)));
      const actions = q('section:last-child[aria-label="Actions"]')!;
      click(byText("button", "Stop session"));
      expect(actions.textContent).toContain("Stop worker?");
      click(byText("button", "Cancel"));
      expect(actions.textContent).toContain("Stop session");
      act(() => useApp.setState({ sessions: { s1: { ...running, managed: false } } }));
      expect(byText("button", "Stop session")).toBeUndefined();
    } finally {
      act(() => root.render(null));
      act(() => useApp.setState(original));
    }
  });
});

describe("Progress Viewer", () => {
  it("renders only the Direction, Plan and Executions sections, with each action's records beneath it", async () => {
    render();
    expect(container.textContent).toContain("Loading the track");
    calls[0].resolve(progress());
    await settle();
    expect([...container.querySelectorAll(".panel-section")].map((el) => el.getAttribute("aria-label"))).toEqual(["Direction 2", "Plan", "Executions"]);
    expect(container.textContent).toContain("Ship the viewer.");
    expect(container.textContent).toContain("M1 Build");
    expect([...container.querySelectorAll(".progress-id")].map((el) => el.textContent)).toEqual([
      "M1A1", "P2_M1A1-3", "P2_M1A1-2", "P2_M1A1-1", "M1A1 note",
    ]);
    expect(container.textContent).toContain("Awaiting review (blocked)");
    expect(container.textContent).toContain("by owner");
  });

  it("expands a task's input, output and evaluation and keeps it open across refresh", async () => {
    render();
    calls[0].resolve(progress());
    await settle();
    const row = () => [...container.querySelectorAll<HTMLElement>(".progress-row")].find((b) => b.textContent?.includes("P2_M1A1-1"))!;
    click(row());
    expect(row().getAttribute("aria-expanded")).toBe("true");
    for (const part of ["P2_M1A1-1 goal", "tests pass", "results/dev.md", "P2_M1A1-1 summary", "Round 1 failed", "never started"]) {
      expect(container.textContent).toContain(part);
    }
    click(byText("button", "Refresh"));
    expect(byText("button", "Refreshing…")).toBeDefined();
    calls[1].resolve(progress());
    await settle();
    expect(row().getAttribute("aria-expanded")).toBe("true");
  });

  it("shows why a Worker's tool and model were chosen, and an older Worker's one line", async () => {
    render();
    const considered = [{ provider: "claude", model: "opus", outcome: "chosen", detail: "at 12%",
      quota: { used_percent: 12, age_seconds: 4 }, outcomes: { counted: 9, needed: 8, first_round: 8 } },
    { provider: "codex", model: null, outcome: "ruled-out", detail: "not installed" }];
    calls[0].resolve(progress({ active: [], notes: [], completed: [
      task("W2", { selection: "the long line", selection_basis: { choice: { sentence: "claude (opus): its turn", considered } } }),
      task("W1", { selection: "an older line", selection_basis: {} }), task("W0")] }));
    await settle();
    for (const row of container.querySelectorAll(".progress-row")) click(row as HTMLElement);
    const fields = [...container.querySelectorAll(".progress-field")].filter((f) => f.querySelector("h5")?.textContent === "Model choice");
    expect(fields.map((f) => f.querySelector("p")?.textContent).sort()).toEqual(["an older line", "claude (opus): its turn"]);
    expect(container.textContent).toContain("claude (opus): chosen · at 12% · quota read 4 s before · 8 of 9 past Workers signed off first time");
    expect(container.textContent).toContain("codex: ruled out · not installed");
    expect(container.textContent).not.toContain("the long line");
  });

  it("keeps no past Workers apart from too few and from bad ones", () => {
    const base = { provider: "codex", model: null, outcome: "not-needed" };
    expect(consideredText({ ...base, outcomes: null })).toBe("not needed · no comparable past Workers");
    expect(consideredText({ ...base, outcomes: { counted: 3, needed: 8, first_round: 0 } }))
      .toBe("not needed · 0 of 3 past Workers signed off first time (too few to count: 8 needed)");
    expect(consideredText({ ...base, quota: { used_percent: null, age_seconds: null } })).toBe("not needed");
  });

  it("keeps a picked direction on refresh and ignores an older request's late answer", async () => {
    render();
    calls[0].resolve(progress());
    await settle();
    const select = combo(container, "Direction");
    expect(await optionsOf(select)).toEqual(["2=2 (current)", "1=1"]);
    await choose(select, "1");
    expect(calls[1].path).toBe("/projects/alpha/progress?generation=1");
    await choose(select, "2");
    calls[2].resolve(progress());
    await settle();
    calls[1].resolve(progress({ generation: 1, direction: "OLD DIRECTION", active: [], completed: [], notes: [] }));
    await settle();
    expect(container.textContent).not.toContain("OLD DIRECTION");

    await choose(select, "1");
    calls[3].resolve(progress({ generation: 1, direction: "Direction one", active: [], completed: [], notes: [] }));
    await settle();
    click(byText("button", "Refresh"));
    expect(calls[4].path).toBe("/projects/alpha/progress?generation=1");
  });

  it("shows the direction picker when there is more than one direction", async () => {
    render();
    calls[0].resolve(progress());
    await settle();
    expect(q('[role="combobox"]')).not.toBeNull();
    expect(q("select")).toBeNull();
  });

  it("opens a fresh view per project and drops a pending answer from the previous one", async () => {
    render();
    render("beta");
    expect(calls.map((c) => c.path)).toEqual(["/projects/alpha/progress", "/projects/beta/progress"]);
    calls[0].resolve(progress({ direction: "STALE" }));
    await settle();
    expect(container.textContent).not.toContain("STALE");
    expect(container.textContent).toContain("Loading the track");
    calls[1].resolve(progress({ project: "alpha", direction: "WRONG PROJECT" }));
    await settle();
    expect(container.textContent).not.toContain("WRONG PROJECT");
  });

  it("retries after an error, keeps a stale snapshot on a failed refresh, and clears a missing project", async () => {
    render();
    calls[0].reject(new Error("network down"));
    await settle();
    expect(container.textContent).toContain("network down");
    click(byText("button", "Retry"));
    calls[1].resolve(progress());
    await settle();
    click(byText("button", "Refresh"));
    calls[2].reject(new Error("timeout"));
    await settle();
    expect(container.textContent).toContain("Couldn't refresh, so this may be out of date: timeout");
    expect(container.textContent).toContain("Ship the viewer.");
    click(byText("button", "Refresh"));
    calls[3].reject(new ApiError(404, "No such project"));
    await settle();
    expect(container.textContent).toContain("This project is no longer there.");
    expect(container.textContent).not.toContain("Ship the viewer.");
  });

  it("shows empty and missing states", async () => {
    render();
    calls[0].resolve(progress({
      generations: [1], current: 1, generation: 1, direction_placeholder: true, plan: null, active: [], completed: [], notes: [],
      issues: ["track/tasks.jsonl has 1 unreadable line; skipped"], missing: { track: false, direction: false, plan: true, executions: true },
    }));
    await settle();
    expect(q('[role="combobox"]')).toBeNull();
    for (const part of ["The direction isn't written yet.", "PLAN.md is missing from track/1.", "No execution recorded", "1 unreadable line"]) {
      expect(container.textContent).toContain(part);
    }
    click(byText("button", "Refresh"));
    calls[1].resolve(progress({ generations: [], current: 0, generation: 0, missing: { track: true, direction: true, plan: true, executions: true }, legacy: true }));
    await settle();
    expect(container.textContent).toContain("No track yet: this project keeps its state outside track/.");
  });

  it("opens Relay results in the Relay owner even after a service switch", async () => {
    const original = useApp.getState();
    const openTabIn = vi.fn();
    act(() => useApp.setState({ activeId: "relay-service", openTabIn }));
    try {
      act(() => root.render(createElement(ProgressViewer, { plugin: { ...plugin, id: "relay" }, project: "pilot" })));
      calls[0].resolve(progress({ project: "pilot", actions: [{ ref: "M1A1", title: "Proof", status: "done", results: [
        { name: "proof.md", path: "results/proof.md", task: null, kind: "supporting", size: 10, problem: null },
      ] }] }));
      await settle();
      act(() => useApp.setState({ activeId: "other-service" }));
      click(byText("button", "proof.md"));
      expect(openTabIn).toHaveBeenCalledWith(
        { connection: "relay-service", feature: "plugin:relay", project: "pilot" },
        { kind: "file", file: { sessionId: "pilot", source: "project", path: "results/proof.md" } },
        expect.any(String), "replace",
      );
    } finally {
      act(() => useApp.setState(original));
    }
  });

  it("lists each action's results beneath it and opens a text result in this project's view", async () => {
    const original = useApp.getState();
    const openTabIn = vi.fn();
    act(() => useApp.setState({ openTabIn }));
    try {
      render();
      const file = (fields: Partial<ResultFile>): ResultFile =>
        ({ name: "x", path: "results/x", task: null, kind: "supporting", size: 10, problem: null, ...fields });
      calls[0].resolve(progress({
        actions: [
          { ref: "M1A1", title: "Build it", status: "done", results: [
            file({ name: "P2_M1A1_dev.md", path: "results/P2_M1A1_dev.md", task: "P2_M1A1-1", kind: "artifact", size: 2048 }),
            file({ name: "P2_M1A1_tests.txt", path: "results/P2_M1A1_tests.txt" }),
            file({ name: "P2_M1A1_link.txt", path: "results/P2_M1A1_link.txt", problem: "outside", size: null }),
          ] },
          { ref: "M1A10", title: null, status: null, results: [file({ name: "P2_M1A10_a.md", path: "results/P2_M1A10_a.md", task: "P2_M1A10-1", kind: "artifact", problem: "missing", size: null })] },
          { ref: "M1A2", title: "Later", status: "planned", results: [], more: 0 },
        ],
        active: [],
        completed: [task("P2_M1A10-1", { action: "M1A10", closed_at: 1_800_000_000 }), task("P2_M1A1-2"), task("P2_M1A1-1")],
      }));
      await settle();
      const first = q('[aria-label="Results of M1A1"]')!;
      expect([...first.querySelectorAll("li")].map((li) => li.textContent)).toEqual([
        "P2_M1A1_dev.mdartifact of P2_M1A1-1 · 2 KB",
        "P2_M1A1_tests.txtsupporting · 10 B",
        "P2_M1A1_link.txtsupporting · leads outside the project, not shown",
      ]);
      expect(first.querySelectorAll("button")).toHaveLength(2);
      expect(q('[aria-label="Results of M1A10"]')!.textContent).toContain("not written");
      expect(q('[aria-label="Results of M1A10"] button')).toBeNull();
      expect(q('[aria-label="Action M1A2"]')!.textContent).toContain("Nothing yet.");
      expect(q('[aria-label="Action M1A1"]')!.textContent).toContain("P2_M1A1-1");
      // Nothing is open, so M1A10's newer closure puts it before M1A1; M1A2 has none and comes last.
      expect([...container.querySelectorAll(".progress-action")].map((el) => el.getAttribute("aria-label"))).toEqual([
        "Action M1A10", "Action M1A1", "Action M1A2",
      ]);

      click(byText("button", "P2_M1A1_tests.txt"));
      expect(openTabIn).toHaveBeenCalledWith(
        { connection: original.activeId, feature: "plugin:relay", project: "alpha" },
        { kind: "file", file: { sessionId: "alpha", source: "project", path: "results/P2_M1A1_tests.txt" } },
        "right",
        "replace",
      );
    } finally {
      act(() => useApp.setState({ openTabIn: original.openTabIn }));
    }
  });

  it("groups every task, result and note by action, keeping unlinked and legacy records", () => {
    const file: ResultFile = { name: "r", path: "results/P2_M1A2_r.md", task: null, kind: "supporting", size: 1, problem: null };
    const data = progress({
      actions: [
        { ref: "M1A2", title: "Second", status: "planned", results: [file], more: 3 },
        { ref: "M1A1", title: "First", status: "done", results: [] },
      ],
      active: [task("P2_M1A1-3", { status: "open", state: "awaiting report" }), task("t7", { action: null, unlinked: true, status: "open" })],
      completed: [task("P2_M2A1-1", { action: "M2A1" }), task("P2_M1A10-1", { action: "M1A10" }), task("P2_M1A1-2"), task("t6", { action: null, unlinked: true })],
      notes: [
        { id: "P2_M1A2 note 1", action: "M1A2", by: "owner", recorded: "", recorded_at: null, body: "a" },
        { id: "P2_M3A1 note 1", action: "M3A1", by: "owner", recorded: "", recorded_at: null, body: "b" },
      ],
    });
    const groups = byAction(data);
    expect(groups.map((g) => g.ref)).toEqual(["M1A2", "M1A1", "M1A10", "M2A1", "M3A1", null]);
    const [m1a2, m1a1, m1a10, , m3a1, unlinked] = groups;
    expect([m1a2.title, m1a2.results, m1a2.more, m1a2.notes.map((n) => n.id)]).toEqual(["Second", [file], 3, ["P2_M1A2 note 1"]]);
    expect([m1a1.active.map((t) => t.id), m1a1.completed.map((t) => t.id)]).toEqual([["P2_M1A1-3"], ["P2_M1A1-2"]]);
    expect([m1a10.title, m1a10.completed.map((t) => t.id)]).toEqual([null, ["P2_M1A10-1"]]);
    expect(m3a1.notes).toHaveLength(1);
    expect([unlinked.active.map((t) => t.id), unlinked.completed.map((t) => t.id)]).toEqual([["t7"], ["t6"]]);
    const count = (key: "active" | "completed" | "notes") => groups.reduce((n, g) => n + g[key].length, 0);
    expect([count("active"), count("completed"), count("notes")]).toEqual([2, 4, 2]);
    // An older service sends no actions: groups come from the records alone, and nothing unlinked means no Unlinked group.
    expect(byAction(progress()).map((g) => g.ref)).toEqual(["M1A1"]);
    expect(byAction(progress({ active: [], completed: [], notes: [] }))).toEqual([]);
  });

  it("orders Executions: open work first, then by latest closure newest first, then actions with no closure time", () => {
    const at = (closed_at: number | null) => ({ closed_at });
    const data = progress({
      actions: ["M1A1", "M1A2", "M1A3", "M1A4", "M1A5", "M1A6"].map((ref) => ({ ref, title: null, status: null, results: [] })),
      active: [task("P2_M1A5-2", { action: "M1A5", status: "open", closed_at: null }), task("P2_M1A2-9", { action: "M1A2", status: "open", closed_at: null })],
      completed: [
        task("P2_M1A1-1", { action: "M1A1", ...at(100) }),
        task("P2_M1A3-1", { action: "M1A3", ...at(300) }), task("P2_M1A3-2", { action: "M1A3", ...at(null) }), task("P2_M1A3-3", { action: "M1A3", ...at(500) }),
        task("P2_M1A4-1", { action: "M1A4", ...at(500) }),
        task("P2_M1A6-1", { action: "M1A6", ...at(null) }),
        task("P2_M1A5-1", { action: "M1A5", ...at(900) }),
        task("t1", { action: null, unlinked: true, ...at(200) }),
        task("P2_M2A1-2", { action: "M2A1", ...at(400) }), task("P2_M2A1-1", { action: "M2A1", ...at(400) }),
      ],
      notes: [{ id: "P2_M9A9 note 1", action: "M9A9", by: "owner", recorded: "", recorded_at: 1, body: "x" }],
    });
    const groups = byLatestClosure(byAction(data));
    // M1A3 and M1A4 tie at 500 and keep the plan's order; M1A6's only task has no closure time.
    expect(groups.map((g) => g.ref)).toEqual(["M1A2", "M1A5", "M1A3", "M1A4", "M2A1", null, "M1A1", "M1A6", "M9A9"]);
    const m1a3 = groups.find((g) => g.ref === "M1A3")!;
    expect(m1a3.completed.map((t) => t.id)).toEqual(["P2_M1A3-3", "P2_M1A3-1", "P2_M1A3-2"]);
    // Equal times keep the order the service sent.
    expect(groups.find((g) => g.ref === "M2A1")!.completed.map((t) => t.id)).toEqual(["P2_M2A1-2", "P2_M2A1-1"]);
    const count = (key: "active" | "completed" | "notes") => groups.reduce((n, g) => n + g[key].length, 0);
    expect([groups.length, count("active"), count("completed"), count("notes")]).toEqual([9, 2, 10, 1]);
    expect(byLatestClosure(byAction(data)).map((g) => g.ref)).toEqual(groups.map((g) => g.ref));
  });

  it("sorts note-only done actions with delegated work and displays completion datetimes", async () => {
    const closed = new Date("2026-11-29T19:24:30+09:00").getTime() / 1000;
    const changed = new Date("2026-11-29T20:48:00+09:00").getTime() / 1000;
    const data = progress({
      active: [],
      actions: ["M1A1", "M1A2", "M2A1", "M3A1", "M3A2"].map((ref) => ({
        ref, title: null, status: ref === "M3A2" ? "planned" : "done", results: [],
      })),
      completed: [task("P13_M1A1-1", { closed_at: closed })],
      notes: [
        { id: "P13_M2A1 note 1", action: "M2A1", by: "fox", recorded: "2026-11-29 20:48", recorded_at: changed, body: "Direction changed to 14." },
        { id: "P13_M1A2 note 1", action: "M1A2", by: "fox", recorded: "2026-11-29 19:24", recorded_at: closed - 30, body: "Verified." },
        { id: "P13_M1A1 note 1", action: "M1A1", by: "fox", recorded: "2026-11-29 18:59", recorded_at: closed - 1500, body: "Started." },
        { id: "P13_M3A2 note 1", action: "M3A2", by: "owner", recorded: "", recorded_at: changed + 100, body: "Plan only." },
      ],
    });
    const groups = byLatestClosure(byAction(data));
    expect(groups.map((g) => g.ref)).toEqual(["M2A1", "M1A1", "M1A2", "M3A1", "M3A2"]);
    expect(actionCompletion(groups[0])).toEqual({ at: changed, approximate: true });
    expect(actionCompletion(groups[1])).toEqual({ at: closed, approximate: false });
    expect(actionCompletion(groups[4]).at).toBeNull();
    render();
    calls[0].resolve(data);
    await settle();
    expect([...container.querySelectorAll(".progress-action")].map((el) => el.getAttribute("aria-label")))
      .toEqual(groups.map((g) => `Action ${g.ref}`));
    for (const group of groups.slice(0, 3)) {
      const completion = actionCompletion(group);
      expect(q(`[aria-label="Action ${group.ref}"]`)!.textContent).toContain(`Completed ${when(completion.at, completion.approximate)}`);
    }
    expect(q('[aria-label="Action M3A1"]')!.textContent).toContain("Completed Unknown time");
    expect(q('[aria-label="Action M3A2"]')!.textContent).not.toContain("Completed");
  });

  it("says why a result can't be opened", () => {
    const base: ResultFile = { name: "a", path: "results/a", task: null, kind: "supporting", size: 0, problem: "empty" };
    expect([canOpen(base), resultMeta(base)]).toEqual([true, "supporting · empty"]);
    for (const problem of ["missing", "outside", "folder", "unsupported"] as const) expect(canOpen({ ...base, problem })).toBe(false);
    expect(resultMeta({ ...base, problem: null, size: 3 * 1024 * 1024 })).toBe("supporting · 3.0 MB");
  });
});
