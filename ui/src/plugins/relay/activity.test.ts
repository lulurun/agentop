import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import { useApp } from "../../store";
import type { PluginContext } from "../types";
import { ActivityList } from "./Activity";
import { aboutQuery, activityPath, withNewest, withOlder, type ActivityPage, type Step } from "./activity";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const step = (n: number, fields: Partial<Step> = {}): Step => ({
  id: `${n}-aaaaaaaaaaaa`, at: 1_700_000_000 + n, clock_back: false, text: `Step ${n}`, by: "Fox", decision: false, trouble: false,
  about: null, why: null, why_missing: null, result: null, story: null, links: [], ...fields,
});
const page = (ns: (number | Step)[], fields: Partial<ActivityPage> = {}): ActivityPage => ({
  about: [], items: ns.map((n) => (typeof n === "number" ? step(n) : n)), older: null, looked_back_to: null, records: {}, ...fields,
});
const numbers = (p: ActivityPage) => p.items.map((i) => parseInt(i.id));

describe("pages", () => {
  it("reads an ID as typed", () => {
    expect(aboutQuery(" p1/m1a2 ")).toEqual({ action: "P1/M1A2" });
    expect([aboutQuery("w3"), aboutQuery("Q4"), aboutQuery("")]).toEqual([{ worker: "W3" }, { question: "Q4" }, {}]);
    expect([aboutQuery("W0"), aboutQuery("M1"), aboutQuery("x")]).toEqual([null, null, null]);
    expect(activityPath("a b", { show: "all", about: "W3" }, "7-x")).toBe("/projects/a%20b/activity?show=all&worker=W3&before=7-x");
  });

  it("puts the newest page on what is shown, without a gap or a repeat", () => {
    const shown = page([5, 4, 3, 2, 1], { older: null });
    expect(numbers(withNewest(shown, page([7, 6, 5], { older: "5-aaaaaaaaaaaa" })))).toEqual([7, 6, 5, 4, 3, 2, 1]);
    expect(withNewest(shown, page([7, 6, 5], { older: "x" })).older).toBeNull();
    const apart = withNewest(shown, page([20, 19, 18], { older: "18-aaaaaaaaaaaa" }));
    expect([numbers(apart), apart.older]).toEqual([[20, 19, 18], "18-aaaaaaaaaaaa"]);
    expect(numbers(withOlder(page([5, 4]), page([4, 3])))).toEqual([5, 4, 3]);
  });

  it("takes what a record is now from the newest answer", () => {
    const shown = page([1], { records: { "worker/W1": { label: "W1", state: "working" } } });
    expect(withNewest(shown, page([2, 1], { records: { "worker/W1": { label: "W1", state: "accepted" } } })).records["worker/W1"].state).toBe("accepted");
  });
});

describe("the list", () => {
  let container: HTMLElement;
  let root: Root;
  const get = vi.fn();
  let count = 0;
  const settle = () => act(async () => { await new Promise((done) => setTimeout(done, 0)); });
  const button = (name: string) => [...container.querySelectorAll("button")].find((b) => b.textContent === name || b.getAttribute("aria-label") === name)!;
  const click = async (name: string) => { act(() => button(name).click()); await settle(); };
  const show = async () => {
    // Its own project each time: the last list is kept for its tab.
    act(() => root.render(createElement(ActivityList, { plugin: { id: "relay", client: { get } } as unknown as PluginContext, project: `p${++count}` })));
    await settle();
  };

  beforeEach(() => {
    get.mockReset();
    vi.stubGlobal("IntersectionObserver", class {
      constructor(private seen: (e: { isIntersecting: boolean }[]) => void) {}
      observe() { this.seen([{ isIntersecting: true }]); }
      disconnect() {}
    });
    container = document.body.appendChild(document.createElement("div"));
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("groups one matter's steps, shows each, and says what is missing", async () => {
    const story = "action/P1/M1A1";
    get.mockResolvedValueOnce(page([
      step(4, { story, why: "All good", text: "M1A1 was signed off", decision: true, links: ["worker/W1"] }),
      step(3, { story, why: "All good", text: "W1 was accepted" }),
      step(2, { story, why_missing: "No reason is recorded", at: null, clock_back: true, text: "<b>W1</b> failed", trouble: true }),
      step(1),
    ], { records: { [story]: { label: "M1A1", title: "Paint", state: "done" }, "worker/W1": { label: "W1", state: "its record is gone", gone: true } } }));
    await show();
    expect([...container.querySelectorAll("h3")].map((h) => h.textContent)).toEqual(["M1A1: Paint done", "The project"]);
    expect(container.querySelectorAll(".activity-step")).toHaveLength(4);
    for (const text of ["the same reason as in the step below", "Why: All good", "No reason is recorded", "Time not recorded", "The clock was set back", "its record is gone", "<b>W1</b> failed", "back to the first one recorded"]) {
      expect(container.textContent).toContain(text);
    }
    expect(button("Open the session of W1")).toBeUndefined();
  });

  it("adds older steps, filters by a record, and starts again when its place is gone", async () => {
    get.mockResolvedValueOnce(page([step(4, { links: ["question/Q1"] })], { older: "4-aaaaaaaaaaaa", records: { "question/Q1": { label: "Q1", state: "answered by the owner" } } }));
    await show();
    get.mockRejectedValueOnce(new ApiError(409, "Start again from the newest"));
    await click("Older steps");
    expect(container.querySelectorAll(".activity-step")).toHaveLength(1);
    get.mockResolvedValueOnce(page([9]));
    await click("Start again from the newest");
    expect(container.textContent).toContain("Step 9");
    expect(container.textContent).not.toContain("Step 4");
    get.mockResolvedValueOnce(page([step(10, { links: ["question/Q1"] }), 9], { records: { "question/Q1": { label: "Q1", state: "answered by the owner" } } }));
    await click("Refresh");
    get.mockResolvedValueOnce(page([10]));
    await click("Q1");
    expect(get.mock.calls.at(-1)![0]).toContain("question=Q1");
  });

  it("says that an older service cannot give the list", async () => {
    get.mockRejectedValueOnce(new ApiError(404, "Not Found"));
    await show();
    expect(container.querySelector('[role="alert"]')!.textContent).toContain("This service is older than the activity list");
  });

  it("opens a report, and a Worker's past session, in the project's own tabs", async () => {
    const original = useApp.getState().openTabIn;
    const openTabIn = vi.fn();
    act(() => useApp.setState({ openTabIn }));
    try {
      get.mockResolvedValueOnce(page([step(1, { links: ["worker/W1", "report/results/a.md"] })], { records: {
        "worker/W1": { label: "W1", state: "accepted" }, "report/results/a.md": { label: "a.md", state: "can be opened", path: "results/a.md" } } }));
      await show();
      await click("a.md");
      expect(openTabIn.mock.calls[0][1]).toEqual({ kind: "file", file: { sessionId: `p${count}`, source: "project", path: "results/a.md" } });
      get.mockResolvedValueOnce({ project: `p${count}`, worker: "W1", state: "past", session: "s1", report: null });
      await click("Open the session of W1");
      expect(openTabIn.mock.calls[1][1]).toEqual({ kind: "past", historyId: "s1" });
      get.mockResolvedValueOnce({ project: `p${count}`, worker: "W1", state: "missing", session: "s1", report: null });
      await click("Open the session of W1");
      expect(container.querySelector('[role="alert"]')!.textContent).toContain("W1 left nothing to open");
    } finally {
      act(() => useApp.setState({ openTabIn: original }));
    }
  });
});
