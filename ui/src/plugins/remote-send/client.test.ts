import { expect, it, vi } from "vitest";
import { ServiceClient } from "../../api/client";
import type { ClientModuleContext } from "../../clientCalls";
import { createAgentop, type SessionView } from "../../sdk";
import { activate } from "./client";

it("composes scoped lookup and normal terminal input, with no default fallback or read-only bypass", async () => {
  const rows: SessionView[] = [
    { hostId: "dest", sessionId: "worker", name: "Worker", tool: "claude", running: true, writable: true, project: "xyz" },
    { hostId: "dest", sessionId: "watched", name: "Alice", tool: "codex", running: true, writable: false, project: "dialogue" },
  ];
  const sendText = vi.fn(async () => ({ status: "accepted" as const, target: rows[0] }));
  const sdk = createAgentop(() => [{ id: "dest", name: "Desk", connected: true }], () => ({ state: "ready", items: rows, updatedAt: 1 }), undefined,
    { sendText, paste: vi.fn(), pressKey: vi.fn() });
  sdk.register({ hostId: "dest", sessionId: "worker", name: "Worker", where: "Projects", project: "xyz" });
  sdk.register({ hostId: "dest", sessionId: "watched", name: "Alice", where: "Dialogue", project: "dialogue" });
  let operation!: Parameters<ClientModuleContext["register"]>[1];
  const assertCurrent = vi.fn();
  const unregister = vi.fn();
  const context: ClientModuleContext = { hostId: "source", sdk, assertSource: () => assertCurrent,
    register: (_, callback) => { operation = callback; return unregister; } };
  const dispose = activate(context);
  const controller = new AbortController();
  const call = { source: { hostId: "source", sessionId: "origin" }, client: new ServiceClient("https://source", "token"), signal: controller.signal };
  await expect(operation(["hello", "Worker", "Desk"], call)).rejects.toThrow("not registered");
  await expect(operation(["hello", "Alice", "Desk", { where: "Dialogue", project: "dialogue" }], call)).rejects.toThrow("not writable");
  expect(sendText).not.toHaveBeenCalled();
  await operation(["日本語\n$literal", "Worker", "Desk", { where: "Projects", project: "xyz" }], call);
  expect(sendText).toHaveBeenCalledWith(expect.objectContaining({ hostId: "dest", sessionId: "worker" }), "日本語\n$literal",
    { submit: true, signal: call.signal, assertCurrent });
  controller.abort();
  await expect(operation(["blocked", "Worker", "Desk", { where: "Projects", project: "xyz" }], call)).rejects.toThrow("disabled");
  expect(sendText).toHaveBeenCalledOnce();
  dispose();
  expect(unregister).toHaveBeenCalledOnce();
});
