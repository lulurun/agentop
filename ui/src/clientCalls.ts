import type { ServiceClient, PluginInfo } from "./api/client";
import type { AgentopClient, SessionRef } from "./sdk";
import { clientInstance, handleClientCalls, retainTerminals, reconcileTerminals } from "./terminal/transport";

export interface CallContext { readonly source: SessionRef; readonly client: ServiceClient; readonly signal: AbortSignal; }
type Operation = (args: unknown[], context: CallContext) => unknown | Promise<unknown>;
export interface ClientModuleContext {
  readonly hostId: string;
  readonly sdk: AgentopClient;
  register(method: `plugin.${string}`, operation: Operation): () => void;
  assertSource(context: CallContext, destination: SessionRef): () => void;
}
interface ClientModule { activate(context: ClientModuleContext): (() => void) | void; }
interface ModuleInstance { state: "loading" | "ready" | "failed"; client: ServiceClient; controller: AbortController; operations: Map<string, Operation>; dispose?: () => void; }
const modules = import.meta.glob<ClientModule>("./plugins/*/client.ts");

export class ClientRuntime {
  readonly exports: Record<string, (...args: unknown[]) => Promise<unknown>>;
  private instances = new Map<string, Map<string, ModuleInstance>>();
  private seen = new Map<string, Promise<unknown>>();
  constructor(private sdk: AgentopClient, private currentSource: () => { source: SessionRef; client: ServiceClient },
    private assertSource: (context: CallContext, destination: SessionRef) => () => void, exports: Record<string, (...args: unknown[]) => Promise<unknown>> = {}, private factories: Record<string, () => Promise<ClientModule>> = modules) {
    this.exports = exports;
    handleClientCalls((client, session, frame, reply) => {
      const host = [...this.instances].find(([, instances]) => [...instances.values()].some((instance) => instance.client === client))?.[0];
      const hostId = host ?? this.hosts.get(client);
      if (!hostId || frame.instance !== clientInstance || frame.source !== session || typeof frame.id !== "string"
        || !/^\d{13}-[A-Za-z0-9_-]{22}$/.test(frame.id) || typeof frame.method !== "string" || !Array.isArray(frame.arguments)
        || JSON.stringify(frame).length > 512 * 1024) { reply({ status: "failed", reason: "invalid_client_call" }); return; }
      const issuedAt = Number(frame.id.split("-")[0]);
      if (Math.abs(Date.now() - issuedAt) > 60_000) { reply({ status: "failed", reason: "expired_client_call" }); return; }
      for (const id of this.seen.keys()) if (Date.now() - Number(id.split("-")[0]) > 180_000) this.seen.delete(id);
      const previous = this.seen.get(frame.id);
      if (previous) { void previous.then(reply); return; }
      if (this.seen.size >= 4096) { reply({ status: "failed", reason: "client_call_capacity" }); return; }
      const request = this.invoke(hostId, frame.method, frame.arguments, { hostId, sessionId: session }, client, AbortSignal.timeout(Math.max(0, issuedAt + 45_000 - Date.now())))
        .then((value) => ({ status: "ok", value }), (error: unknown) => ({ status: (error as { outcome?: string })?.outcome === "unknown" ? "unknown" : "failed",
          reason: error instanceof Error ? error.message : "client_call_failed" }));
      this.seen.set(frame.id, request);
      void request.then(reply);
    });
  }
  private hosts = new Map<ServiceClient, string>();

  sync(hostId: string, client: ServiceClient, plugins: readonly PluginInfo[], connected: boolean) {
    for (const [previous, id] of this.hosts) {
      if (id === hostId && (previous !== client || !connected)) { this.hosts.delete(previous); retainTerminals(previous, false); }
    }
    if (connected) this.hosts.set(client, hostId);
    let instances = this.instances.get(hostId);
    if (!instances) this.instances.set(hostId, instances = new Map());
    const enabled = new Set(connected ? plugins.filter((plugin) => plugin.state === "enabled").map((plugin) => plugin.id) : []);
    for (const [id, instance] of instances) {
      if (!enabled.has(id) || instance.client !== client) {
        instance.controller.abort(); instance.operations.clear(); instance.dispose?.(); instances.delete(id);
      }
    }
    for (const id of enabled) {
      const factory = this.factories[`./plugins/${id}/client.ts`];
      if (!factory || instances.has(id)) continue;
      const instance: ModuleInstance = { state: "loading", client, controller: new AbortController(), operations: new Map() };
      instances.set(id, instance);
      void factory().then((module) => {
        if (instance.controller.signal.aborted) return;
        const dispose = module.activate({ hostId, sdk: this.sdk, assertSource: this.assertSource,
          register: (method, operation) => {
            if (instance.controller.signal.aborted || !/^plugin\.[a-z][a-z0-9_]*$/.test(method) || [...instances.values()].some((entry) => entry.operations.has(method))) throw new Error("Invalid client operation registration");
            instance.operations.set(method, operation);
            const name = method.slice("plugin.".length);
            if (!Object.hasOwn(this.exports, name)) Object.defineProperty(this.exports, name, { enumerable: true, value: (...args: unknown[]) => {
              const source = this.currentSource();
              return this.invoke(source.source.hostId, method, args, source.source, source.client);
            } });
            return () => { instance.operations.delete(method); };
          },
        });
        instance.state = "ready";
        if (typeof dispose === "function") {
          if (instance.controller.signal.aborted) dispose();
          else instance.dispose = dispose;
        }
      }).catch(() => { instance.state = "failed"; instance.operations.clear(); if (!instance.controller.signal.aborted) retainTerminals(client, [...instances.values()].some((entry) => entry.state !== "failed")); });
    }
    retainTerminals(client, instances.size > 0);
  }

  forget(hostId: string) {
    const instances = this.instances.get(hostId);
    for (const instance of instances?.values() ?? []) { instance.controller.abort(); instance.dispose?.(); retainTerminals(instance.client, false); }
    instances?.clear();
    this.instances.delete(hostId);
    for (const [client, id] of this.hosts) if (id === hostId) { this.hosts.delete(client); retainTerminals(client, false); reconcileTerminals(client, new Set()); }
  }

  async invoke(hostId: string, method: string, args: unknown[], source: SessionRef, client: ServiceClient, signal: AbortSignal = new AbortController().signal): Promise<unknown> {
    const context = { source, client, signal };
    this.assertSource(context, source)();
    if (method === "getHosts" && args.length === 0) return this.sdk.getHosts();
    if (method === "getSessions" && args.length === 1 && typeof args[0] === "string") return this.sdk.getSessions(args[0]);
    if (method === "getSession" && args.length >= 2 && args.length <= 3 && typeof args[0] === "string" && typeof args[1] === "string") {
      const scope = args[2];
      if (scope !== undefined && (!scope || typeof scope !== "object" || Array.isArray(scope)
        || Object.entries(scope).some(([key, value]) => !["where", "project"].includes(key) || typeof value !== "string"))) throw new Error("Invalid session scope");
      return this.sdk.getSession(args[0], args[1], scope ?? {}) ?? null;
    }
    for (const instance of this.instances.get(hostId)?.values() ?? []) {
      const operation = instance.operations.get(method);
      if (!operation || instance.client !== client || instance.controller.signal.aborted) continue;
      return operation(args, { source, client, signal: AbortSignal.any([signal, instance.controller.signal]) });
    }
    const instances = [...this.instances.get(hostId)?.values() ?? []];
    if (instances.some((instance) => instance.state === "loading")) throw new Error("Client plugin is still loading");
    if (instances.some((instance) => instance.state === "failed")) throw new Error("Client plugin failed to initialize");
    throw new Error("Client operation is disabled or unavailable");
  }
}
