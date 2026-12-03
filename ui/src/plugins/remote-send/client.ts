import type { ClientModuleContext } from "../../clientCalls";
import type { InputReceipt } from "../../terminal/input";
import type { SessionScope } from "../../sessionRegistry";

declare module "../../sdk" {
  interface PluginExports {
    remote_send?: (text: string, session: string, host: string, scope?: SessionScope) => Promise<InputReceipt>;
  }
}

export function activate(context: ClientModuleContext) {
  return context.register("plugin.remote_send", async (args, call) => {
    if (args.length < 3 || args.length > 4 || !args.slice(0, 3).every((arg) => typeof arg === "string")) throw new Error("Expected text, session name, host and optional scope");
    const [text, session, host] = args as [string, string, string];
    const scope = args[3] ?? {};
    if (!scope || typeof scope !== "object" || Array.isArray(scope)
      || Object.entries(scope).some(([key, value]) => !["where", "project"].includes(key) || typeof value !== "string")) throw new Error("Invalid session scope");
    const target = context.sdk.getSession(host, session, scope);
    if (!target) throw new Error("Target session is not registered in this scope");
    if (!target.running || !target.writable) throw new Error("Target session is not writable");
    const assertCurrent = context.assertSource(call, target);
    assertCurrent();
    if (call.signal.aborted) throw new Error("Remote Send was disabled");
    return context.sdk.terminal.sendText(target, text, { submit: true, signal: call.signal, assertCurrent });
  });
}
