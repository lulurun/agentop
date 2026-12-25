import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MAX_CHARS, MAX_SNAPSHOTS, MAX_TABS } from "./format";
import { service, sessionsView, snapshot, tab } from "./fixtures";
import { overwrite, refreshSaved, remove, rename, saveNew, useSaved } from "./storage";

const PREFIX = "agentop.snapshot.";
const { id: _id, rev: _rev, ...fresh } = snapshot();
const named = (name: string) => ({ ...fresh, name });
const list = () => useSaved.getState().list;
const only = () => { const [item] = list(); if (!("snapshot" in item)) throw new Error("refused"); return item.snapshot; };
const names = () => list().map((item) => ("snapshot" in item ? item.snapshot.name : item.refused)).sort();

beforeEach(() => { localStorage.clear(); refreshSaved(); });
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe("saved layouts in the browser", () => {
  it("saves, renames, overwrites and deletes", async () => {
    expect(await saveNew(named("a"))).toEqual({ ok: true });
    expect(await rename(only(), "b")).toEqual({ ok: true });
    expect(names()).toEqual(["b"]);
    expect(await overwrite(only(), { ...named("ignored"), savedAt: 2000 })).toEqual({ ok: true });
    expect([only().name, only().savedAt]).toEqual(["b", 2000]);
    expect(await remove(only().id, only().rev)).toEqual({ ok: true });
    expect(localStorage).toHaveLength(0);
  });

  it("keeps both of two windows' saves at once, and refuses a name taken", async () => {
    expect(await Promise.all([saveNew(named("a")), saveNew(named("b"))])).toEqual([{ ok: true }, { ok: true }]);
    expect(names()).toEqual(["a", "b"]);
    expect(await saveNew(named("A"))).toEqual({ ok: false, reason: "name-taken" });
  });

  it("writes over nothing that another window changed or deleted since it was looked at", async () => {
    await saveNew(named("a"));
    const seen = only();
    await overwrite(seen, { ...named("a"), savedAt: 5 });
    for (const attempt of [() => overwrite(seen, { ...named("a"), savedAt: 6 }), () => rename(seen, "c"), () => remove(seen.id, seen.rev)]) {
      expect(await attempt()).toEqual({ ok: false, reason: "changed" });
    }
    expect(only().savedAt).toBe(5);
    await remove(only().id, only().rev);
    expect(await overwrite(seen, named("a"))).toEqual({ ok: false, reason: "changed" });
    expect(list()).toEqual([]);
  });

  it("does every read and write under one lock, where the browser has them", async () => {
    const request = vi.fn(async (_name: string, run: () => unknown) => run());
    vi.stubGlobal("navigator", { locks: { request } });
    await saveNew(named("a"));
    await rename(only(), "b");
    await remove(only().id, only().rev);
    expect(request.mock.calls.map(([name]) => name)).toEqual(Array(3).fill("agentop.snapshots"));
  });

  it("shows what another window saved", () => {
    localStorage.setItem(`${PREFIX}id1`, JSON.stringify(snapshot()));
    window.dispatchEvent(new StorageEvent("storage", { key: `${PREFIX}id1` }));
    expect(names()).toEqual(["Morning"]);
  });

  it("is bounded in number and size", async () => {
    for (let i = 0; i < MAX_SNAPSHOTS; i++) expect((await saveNew(named(`n${i}`))).ok).toBe(true);
    expect(await saveNew(named("more"))).toEqual({ ok: false, reason: "too-many" });
    await remove(only().id, only().rev);
    const tabs = Array.from({ length: MAX_TABS }, (_, i) => tab(`t${i}`, { kind: "file", file: { sessionId: "s", source: "workdir", path: `${i}${"x".repeat(MAX_CHARS / MAX_TABS)}` } }));
    const big = service("c1", { views: [sessionsView({ left: { open: true, active: "t0", tabs }, right: null })] });
    expect(await saveNew({ ...named("big"), services: [big] })).toEqual({ ok: false, reason: "too-large" });
    expect(list()).toHaveLength(MAX_SNAPSHOTS - 1);
  });

  it("lists one it can't read with the reason, and can delete it", async () => {
    localStorage.setItem(`${PREFIX}bad`, "{");
    localStorage.setItem(`${PREFIX}new`, JSON.stringify({ ...snapshot(), id: "new", version: 9 }));
    // A copy under another key would be two of one.
    localStorage.setItem(`${PREFIX}copy`, JSON.stringify(snapshot()));
    refreshSaved();
    expect(names()).toEqual(["damaged", "damaged", "newer"]);
    for (const { id } of list()) expect(await remove(id, null)).toEqual({ ok: true });
    expect(localStorage).toHaveLength(0);
  });

  it("says that storage is full, and keeps the old one", async () => {
    await saveNew(named("a"));
    const before = localStorage.getItem(PREFIX + only().id);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("full", "QuotaExceededError"); });
    expect(await saveNew(named("b"))).toEqual({ ok: false, reason: "blocked" });
    expect(await overwrite(only(), { ...named("a"), savedAt: 9 })).toEqual({ ok: false, reason: "blocked" });
    expect(localStorage.getItem(PREFIX + only().id)).toBe(before);
  });

  it("stores no field but its own, whatever it is given", async () => {
    await saveNew({ ...named("a"), token: "SECRET", services: [{ ...service(), token: "SECRET" }] } as never);
    expect(JSON.stringify({ ...localStorage })).not.toContain("SECRET");
  });
});
