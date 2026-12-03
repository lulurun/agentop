import { expect, it } from "vitest";
import { createAgentop, type SessionView, type Snapshot } from "./sdk";
import { TmuxSessionRegistry } from "./sessionRegistry";

it("keeps host, prefix, project and exact name independent, preserves readonly and reports ambiguity", () => {
  const row = (hostId: string, sessionId: string, writable = true): SessionView => ({
    hostId, sessionId, name: "Worker", tool: "codex", running: true, writable, project: null,
  });
  const snapshots: Record<string, Snapshot<SessionView>> = {
    a: { state: "ready", items: [row("a", "one"), row("a", "two"), row("a", "dialogue", false)], updatedAt: 1 },
    b: { state: "ready", items: [row("b", "one")], updatedAt: 1 },
  };
  const registry = new TmuxSessionRegistry();
  const sdk = createAgentop(() => [
    { id: "a", name: "A", connected: true }, { id: "b", name: "B", connected: true },
  ], (id) => snapshots[id], registry);
  const register = (hostId: string, sessionId: string, where: string, project?: string) =>
    sdk.register({ hostId, sessionId, name: "Worker", where, project });
  register("a", "one", "Sessions");
  register("b", "one", "Sessions");
  register("a", "two", "Projects", "xyz");
  register("a", "one", "Project Relay", "xyz");
  register("a", "dialogue", "Dialogue", "conversation");
  expect(sdk.getSession("A", "Worker")?.sessionId).toBe("one");
  expect(sdk.getSession("B", "Worker")?.hostId).toBe("b");
  expect(sdk.getSession("a", "Worker", { where: "Projects", project: "xyz" })?.sessionId).toBe("two");
  expect(sdk.getSession("a", "Worker", { where: "Project Relay", project: "xyz" })?.sessionId).toBe("one");
  expect(sdk.getSession("a", "Worker", { where: "Projects", project: "other" })).toBeUndefined();
  expect(sdk.getSession("a", "worker")).toBeUndefined();
  expect(sdk.getSession("a", "Worker", { where: "Dialogue", project: "conversation" })?.writable).toBe(false);
  const duplicate = register("a", "two", "Sessions");
  expect(() => sdk.getSession("a", "Worker")).toThrow("Ambiguous session");
  duplicate();
  expect(sdk.getSession("a", "Worker")?.sessionId).toBe("one");
  const sameTarget = register("a", "one", "Sessions");
  expect(sdk.getSession("a", "Worker")?.sessionId).toBe("one");
  sameTarget();
  expect(Object.isFrozen(sdk.getSession("a", "Worker"))).toBe(true);
});
