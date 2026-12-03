import { expect, it, vi } from "vitest";
import { ServiceClient, type PluginInfo } from "./api/client";
import { ClientRuntime, type ClientModuleContext } from "./clientCalls";
import { createAgentop } from "./sdk";

const source = { hostId: "a", sessionId: "source" };
const client = new ServiceClient("https://a", "token");
const sdk = createAgentop(() => [{ id: "a", name: "A", connected: true }], () => ({ state: "ready", items: [], updatedAt: 1 }));
const info = (enabled: boolean) => [{ id: "test", state: enabled ? "enabled" : "disabled" }] as PluginInfo[];

it("loads a module only when enabled, ignores a late disabled load and scopes stale exports to the current source", async () => {
  let resolve!: (module: { activate(context: ClientModuleContext): () => void }) => void;
  const factory = vi.fn(() => new Promise<{ activate(context: ClientModuleContext): () => void }>((done) => { resolve = done; }));
  const dispose = vi.fn();
  const operation = vi.fn(() => "done");
  const activate = vi.fn((context: ClientModuleContext) => { context.register("plugin.test", operation); return dispose; });
  const runtime = new ClientRuntime(sdk, () => ({ source, client }), () => () => {}, {}, { "./plugins/test/client.ts": factory });
  runtime.sync("a", client, info(false), true);
  expect(factory).not.toHaveBeenCalled();
  runtime.sync("a", client, info(true), true);
  await expect(runtime.invoke("a", "plugin.test", [], source, client)).rejects.toThrow("loading");
  runtime.sync("a", client, info(false), true);
  resolve({ activate });
  await Promise.resolve();
  expect(activate).not.toHaveBeenCalled();
  runtime.sync("a", client, info(true), true);
  resolve({ activate });
  await Promise.resolve();
  expect(await runtime.invoke("a", "plugin.test", [], source, client)).toBe("done");
  const saved = runtime.exports.test;
  runtime.sync("b", client, info(false), true);
  await expect(runtime.invoke("b", "plugin.test", [], { hostId: "b", sessionId: "source" }, client)).rejects.toThrow("disabled");
  runtime.sync("a", client, info(false), true);
  await expect(saved()).rejects.toThrow("disabled");
  expect(dispose).toHaveBeenCalledOnce();
  expect(operation).toHaveBeenCalledOnce();
  runtime.forget("a"); runtime.forget("b");
});

it("isolates initialization failure and cancels in-flight plugin work on disable", async () => {
  let signal: AbortSignal | undefined;
  const runtime = new ClientRuntime(sdk, () => ({ source, client }), () => () => {}, {}, {
    "./plugins/test/client.ts": async () => ({ activate(context) {
      return context.register("plugin.test", async (_, call) => {
        signal = call.signal;
        return new Promise((_, reject) => call.signal.addEventListener("abort", () => reject(new Error("cancelled")), { once: true }));
      });
    } }),
    "./plugins/broken/client.ts": async () => { throw new Error("module failed"); },
  });
  runtime.sync("a", client, info(true), true);
  await Promise.resolve();
  const pending = runtime.invoke("a", "plugin.test", [], source, client);
  const cancelled = expect(pending).rejects.toThrow("cancelled");
  runtime.sync("a", client, info(false), true);
  expect(signal?.aborted).toBe(true);
  await cancelled;
  runtime.sync("a", client, [{ id: "broken", state: "enabled" }] as PluginInfo[], true);
  await Promise.resolve(); await Promise.resolve();
  await expect(runtime.invoke("a", "plugin.broken", [], source, client)).rejects.toThrow("failed to initialize");
  expect(await runtime.invoke("a", "getHosts", [], source, client)).toEqual(sdk.getHosts());
  runtime.forget("a");
});
