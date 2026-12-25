import { UI_PLUGINS } from "../plugins/registry";
import { describe, expect, it } from "vitest";
import { useApp } from "../store";
import type { Layout } from "../tabs";
import { facts, plugin, relayView, service, session, sessionsView, snapshot, tab } from "./fixtures";
import { nothingKnown, type ServiceFacts } from "./look";
import { changesSince, plan, samePlan, toWorkspace } from "./plan";

const made = (known: Partial<ServiceFacts> = {}, saved = snapshot()) => plan(saved, { c1: facts(known) });
const verdict = (p: ReturnType<typeof plan>, name: string) => p.services[0].views.flatMap((v) => v.tabs).find((t) => t.name.startsWith(name))!;
const EMPTY: Layout = { left: null, right: null, focused: "left" };
const apply = (known: Partial<ServiceFacts> = {}, saved = snapshot(), current = EMPTY) =>
  toWorkspace(saved, made(known, saved), { ...useApp.getState(), activeId: "c1" }, { c1: facts(known) }, () => current);

describe("what a restore would do", () => {
  it("opens everything when nothing has changed", () => {
    expect(made().counts).toEqual({ opens: 7, past: 0, unsure: 0, out: 0 });
    expect(made().services[0].views[0].hidden).toEqual(["right"]);
  });

  it("opens an ended session as a past session, and leaves out one there is no record of", () => {
    const { "s-1": one } = facts().sessions;
    const ended = made({ sessions: { "s-1": one }, past: { "old-1": "old", "s-2": "two" } });
    expect(verdict(ended, "two")).toMatchObject({ verdict: "past", content: { kind: "past", historyId: "s-2" } });
    expect(verdict(made({ sessions: { "s-1": one } }), "two")).toMatchObject({ verdict: "out" });
    expect(verdict(made({ past: {} }), "old")).toMatchObject({ verdict: "out" });
  });

  it("says unknown, never gone, when the service couldn't be asked", () => {
    const { "s-1": one } = facts().sessions;
    const p = made({ sessions: { "s-1": one }, past: null, files: {} });
    for (const name of ["two", "old", "plan.md", "notes.md"]) {
      expect(verdict(p, name).verdict).toBe("unsure");
      expect(verdict(p, name).why).toMatch(/isn't known/);
    }
    const unasked = made({ projects: { alpha: "unknown" } }).services[0].views[1];
    expect(unasked.out).toMatch(/isn't known/);
    expect(unasked.out).not.toMatch(/deleted|gone|closed/);
  });

  it("takes nothing else of the same name or ID for what was saved", () => {
    expect(verdict(made({ sessions: { "s-1": session("s-1", 999), "s-2": session("s-2") } }), "one")).toMatchObject({ verdict: "out" });
    expect(made({ projects: { alpha: 51 } }).services[0].views[1].out).toBe("Another project is called alpha now.");
    expect(made({ projects: { alpha: "gone" } }).services[0].views[1].out).toMatch(/closed or deleted/);
    expect(verdict(made({ sessions: { ...facts().sessions, "old-1": session("old-1") } }), "old")).toMatchObject({ verdict: "out" });
  });

  it("leaves out what a plugin that is off, or a view or kind this app no longer has, would show", () => {
    const off = made({ plugins: [plugin("viewer", "disabled"), plugin("relay", "disabled")] });
    expect(off.services[0].views[1].out).toBe("The Relay plugin is off.");
    expect(verdict(off, "plan.md")).toMatchObject({ verdict: "out", why: "The File viewer plugin is off." });
    expect(made({ plugins: [plugin("viewer")] }).services[0].views[1].out).toBe("The service has no relay plugin now.");
    const old = snapshot({ services: [service("c1", { views: [sessionsView({ left: { open: true, active: "a", tabs: [
      tab("a", { kind: "unknown", was: "browser" }), tab("b", { kind: "plugin", plugin: "relay", view: "since-removed" }),
    ] } })] })] });
    expect(made({}, old).services[0].views[0].tabs.slice(0, 2).map((t) => t.verdict)).toEqual(["out", "out"]);
  });

  it("leaves a gone file out", () => {
    const known = facts();
    const p = made({ files: Object.fromEntries(Object.keys(known.files).map((key) => [key, "gone" as const])) });
    expect([verdict(p, "plan.md").verdict, verdict(p, "notes.md").verdict]).toEqual(["out", "out"]);
  });

  it("changes nothing on a service that is away, and still restores the other", () => {
    const two = snapshot({ active: "c2", services: [service("c1"), service("c2")] });
    const p = plan(two, { c1: facts(), c2: nothingKnown("can't be reached") });
    expect(p.services[1].out).toBe("can't be reached");
    expect([p.active, p.untouched, p.counts.opens]).toEqual([undefined, 7, 7]);
    // The same name twice is told apart by address.
    expect(p.services.map((s) => s.name)).toEqual(["box (c1.test)", "box (c2.test)"]);
    const change = toWorkspace(two, p, { ...useApp.getState(), activeId: "c1" }, { c1: facts(), c2: nothingKnown("x") }, () => EMPTY);
    expect(change.activeId).toBeUndefined();
    expect(change.views.every((v) => v.owner.connection === "c1")).toBe(true);
    expect(Object.keys(change.features)).toEqual(["c1"]);
  });

  it("tells a later look that found something else, in words", () => {
    const first = made();
    expect(samePlan(first, made())).toBe(true);
    const { "s-1": one } = facts().sessions;
    const later = made({ sessions: { "s-1": one }, past: { "old-1": "old", "s-2": "two" } });
    expect(samePlan(first, later)).toBe(false);
    expect(changesSince(first, later)).toEqual(["two: It has ended: opens as a past session, with Resume there for you."]);
    expect(changesSince(first, plan(snapshot(), { c1: nothingKnown("can't be reached") }))).toEqual(["box can't be reached"]);
  });
});

describe("the change a restore makes", () => {
  it("sets areas, order, hidden areas, sizes, focus, selection, project and feature", () => {
    const change = apply();
    const [sessions, relay] = change.views;
    expect(sessions.view.layout.left!.tabs.map((t) => t.content.kind)).toEqual(["session", "file", "past"]);
    expect(sessions.view.layout.left!.active).toBe(sessions.view.layout.left!.tabs[1].id);
    expect(sessions.view.layout.right!.hidden).toBe(true);
    expect(sessions.view).toMatchObject({ leftOpen: true, rightOpen: false, leftWidth: 300, split: 0.4 });
    expect(sessions.selected).toBe("s-1");
    expect(relay.owner.project).toBe("alpha");
    expect(change.scopes).toEqual({ c1: { "plugin:relay": "alpha" } });
    expect(change.features).toEqual({ c1: "sessions" });
  });

  it("keeps the ID of a tab open already, so its terminal stays", () => {
    const current: Layout = { left: { active: "mine", tabs: [{ id: "mine", content: { kind: "session", sessionId: "s-1" } }] }, right: null, focused: "left" };
    expect(apply({}, snapshot(), current).views[0].view.layout.left!.tabs[0].id).toBe("mine");
  });

  it("shows the neighbour of a shown tab left out, and selects no session that ended", () => {
    const known = facts();
    const change = apply({ files: Object.fromEntries(Object.keys(known.files).map((key) => [key, "gone" as const])), sessions: { "s-2": session("s-2") }, past: { "old-1": "old", "s-1": "one" } });
    const { left } = change.views[0].view.layout;
    expect(left!.tabs.map((t) => t.content)).toEqual([{ kind: "past", historyId: "s-1" }, { kind: "past", historyId: "old-1" }]);
    expect(left!.active).toBe(left!.tabs[1].id);
    expect(change.views[0].selected).toBeUndefined();
  });

  it("opens one tab where a session and its past session have become the same", () => {
    const view = sessionsView({ left: { open: true, active: "b", tabs: [tab("a", { kind: "session", sessionId: "s-2" }), tab("b", { kind: "past", historyId: "s-2" })] }, right: null });
    const change = apply({ sessions: {}, past: { "s-2": "two" } }, snapshot({ services: [service("c1", { views: [view] })] }));
    const { left } = change.views[0].view.layout;
    expect(left!.tabs).toHaveLength(1);
    expect(left!.active).toBe(left!.tabs[0].id);
  });

  it("doesn't change the project shown when its view is left out", () => {
    const saved = snapshot({ services: [service("c1", { feature: "plugin:relay", views: [sessionsView(), relayView()] })] });
    const change = apply({ projects: { alpha: "gone" } }, saved);
    expect([change.scopes, change.features]).toEqual([{}, {}]);
  });
});

it("every view of the app's own features can be kept in a layout", () => {
  const left = Object.entries(UI_PLUGINS).flatMap(([id, ui]) => Object.entries(ui.feature?.views ?? {}).filter(([, view]) => !view.saved).map(([view]) => `${id}/${view}`));
  expect(left).toEqual([]);
});
