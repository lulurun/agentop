import { describe, expect, it } from "vitest";
import { addressOf, cleanName, MAX_CHARS, MAX_NAME, MAX_SERVICES, MAX_TABS, MAX_VIEWS, readSnapshot, tabCount, type Snapshot } from "./format";
import { service, sessionsView, snapshot, tab } from "./fixtures";

const read = (value: unknown) => readSnapshot(JSON.stringify(value));
const reason = (value: unknown) => { const r = read(value); return r.ok ? "ok" : r.reason; };

/** The same value with another secret under every object, at every depth. */
function poisoned(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(poisoned);
  if (!value || typeof value !== "object") return value;
  return {
    ...Object.fromEntries(Object.entries(value).map(([k, v]) => [k, poisoned(v)])),
    token: "SECRET-token", password: "SECRET-password", prompt: "SECRET-prompt", draft: "SECRET-draft", transcript: ["SECRET-text"], url: "http://u:SECRET@h/?k=SECRET#token=SECRET",
  };
}

describe("a saved layout's format", () => {
  it("reads back what was written", () => {
    expect(read(snapshot())).toEqual({ ok: true, snapshot: snapshot() });
    expect(tabCount(snapshot())).toBe(7);
  });

  it("keeps only the fields it names, whatever else is in one", () => {
    const dirty = poisoned(snapshot()) as Snapshot;
    // These two hold names as keys, so a field added there is a name, and has to have a name's shape.
    dirty.services[0].projects = snapshot().services[0].projects;
    dirty.services[0].sessions = Object.fromEntries(Object.entries(snapshot().services[0].sessions).map(([id, s]) => [id, poisoned(s) as typeof s]));
    expect(JSON.stringify(dirty)).toContain("SECRET");
    const result = read(dirty);
    expect(result).toEqual({ ok: true, snapshot: snapshot() });
    expect(JSON.stringify(result)).not.toContain("SECRET");
  });

  it("keeps of an unknown kind of tab only its kind", () => {
    const view = sessionsView({ left: { open: true, active: "x", tabs: [tab("x", { kind: "browser", url: "https://SECRET" } as never)] }, right: null });
    const result = read(snapshot({ services: [service("c1", { views: [view] })] }));
    expect(result.ok && result.snapshot.services[0].views[0].left!.tabs[0].content).toEqual({ kind: "unknown", was: "browser" });
    // Read again, as an overwrite or a rename does, it is still the same.
    expect(result.ok && read(result.snapshot)).toEqual(result);
  });

  it("keeps an address without its user, query and fragment, and its path only as a mark", () => {
    const at = addressOf("https://user:SECRET@host.test:8443/SECRET-path/?key=SECRET#token=SECRET");
    expect(at.origin).toBe("https://host.test:8443");
    expect(JSON.stringify(at)).not.toContain("SECRET");
    expect(at.path).not.toBe(addressOf("https://host.test:8443/other").path);
    expect(addressOf("https://host.test:8443/SECRET-path")).toEqual(at);
    expect(addressOf("https://host.test/").path).toBe("");
  });

  it("refuses with a reason: damaged, too large, older and newer", () => {
    expect(readSnapshot("{not json")).toEqual({ ok: false, reason: "damaged" });
    expect(reason(null)).toBe("damaged");
    expect(reason([])).toBe("damaged");
    expect(reason({ ...snapshot(), version: "1" })).toBe("damaged");
    expect(read({ ...snapshot(), version: 2, services: "of another form" })).toEqual({ ok: false, reason: "newer", name: "Morning" });
    expect(read({ ...snapshot(), version: 0 })).toEqual({ ok: false, reason: "older", name: "Morning" });
    expect(readSnapshot(JSON.stringify(snapshot()) + " ".repeat(MAX_CHARS))).toEqual({ ok: false, reason: "too-large" });
  });

  it.each<[string, (s: any) => void]>([
    ["no service", (s) => { s.services = []; }],
    ["a service twice", (s) => { s.services.push(s.services[0]); }],
    ["a feature twice", (s) => { s.services[0].views.push(s.services[0].views[0]); }],
    ["a tab ID twice", (s) => { s.services[0].views[0].right.tabs[0].id = "t1"; }],
    ["an active tab that isn't there", (s) => { s.services[0].views[0].left.active = "none"; }],
    ["an address with a path", (s) => { s.services[0].origin = "http://c1.test/secret"; }],
    ["an address that is no web address", (s) => { s.services[0].origin = "javascript:alert(1)"; }],
    ["a project name that leaves its folder", (s) => { s.services[0].views[1].project = "../x"; }],
    ["a creation time that is no number", (s) => { s.services[0].sessions["s-1"].at = "100"; }],
    ["a panel neither open nor closed", (s) => { s.panels.leftOpen = 1; }],
    ["no name", (s) => { s.name = " \u200b "; }],
    ["too many tabs", (s) => { s.services[0].views[0].left.tabs = Array.from({ length: MAX_TABS + 1 }, (_, i) => tab(`t${i}`, { kind: "status" })); }],
    ["too many views", (s) => { s.services[0].views = Array.from({ length: MAX_VIEWS + 1 }, (_, i) => ({ ...sessionsView(), feature: `plugin:p${i}` })); }],
    ["too many services", (s) => { s.services = Array.from({ length: MAX_SERVICES + 1 }, (_, i) => service(`c${i}`, { views: [] })); }],
  ])("refuses one with %s", (_what, spoil) => {
    const copy = structuredClone(snapshot());
    spoil(copy);
    expect(reason(copy)).toBe("damaged");
  });

  it("makes a name one line of bounded length", () => {
    expect(cleanName("  a\n\tb\u202ec\u0000 ")).toBe("a b c");
    expect([...cleanName("🙂".repeat(100))]).toHaveLength(MAX_NAME);
    expect(cleanName("\u200b")).toBe("");
  });
});
