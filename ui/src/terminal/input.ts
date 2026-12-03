import type { ServiceClient } from "../api/client";
import { isPlainRemote } from "../connections";
import type { SessionRef } from "../sdk";
import { connectTerminal, InputError } from "./transport";

export interface InputReceipt { readonly status: "accepted"; readonly target: SessionRef; }
export interface TerminalInputApi {
  paste(target: SessionRef, text: string): Promise<InputReceipt>;
  pressKey(target: SessionRef, key: "Enter" | "Escape" | "Tab"): Promise<InputReceipt>;
  sendText(target: SessionRef, text: string, options: { submit: boolean; signal?: AbortSignal; assertCurrent?: () => void }): Promise<InputReceipt>;
}
export interface InputTarget { client: ServiceClient; tool: string | null; assertCurrent(): void; }

export function createTerminalInput(resolve: (target: SessionRef) => InputTarget): TerminalInputApi {
  const input = async (target: SessionRef, text: string, submit: boolean, raw = false, signal?: AbortSignal, assertCurrent?: () => void): Promise<InputReceipt> => {
    if (typeof text !== "string" || (!raw && (!text.trim() || [...text].length > 100_000
      || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\ud800-\udfff]|\r(?!\n)/u.test(text)))
      || new TextEncoder().encode(text).byteLength > 500_000) throw new InputError("rejected", "Invalid terminal text");
    const pinned = Object.freeze({ hostId: target.hostId, sessionId: target.sessionId });
    const context = resolve(pinned);
    if (isPlainRemote(context.client.baseUrl)) throw new InputError("rejected", "Terminal input requires HTTPS or loopback HTTP");
    context.assertCurrent();
    if (signal?.aborted) throw new InputError("rejected", "Request cancelled");
    const connection = await connectTerminal(context.client, pinned.sessionId);
    const lease = connection.attach();
    const settle = context.tool === "codex" ? 500 + 50 * text.length / 1024 : 0;
    try {
      await connection.input(text, submit, settle, () => { context.assertCurrent(); assertCurrent?.(); }, signal, raw);
      return Object.freeze({ status: "accepted", target: pinned });
    } finally {
      lease.close();
    }
  };
  return Object.freeze({
    paste: (target: SessionRef, text: string) => input(target, text, false),
    pressKey(target: SessionRef, key: "Enter" | "Escape" | "Tab") {
      const bytes = { Enter: "\r", Escape: "\x1b", Tab: "\t" }[key];
      if (!bytes) return Promise.reject(new InputError("rejected", "Unsupported terminal key"));
      return input(target, bytes, false, true);
    },
    sendText: (target: SessionRef, text: string, options: { submit: boolean; signal?: AbortSignal; assertCurrent?: () => void }) => input(target, text, options.submit, false, options.signal, options.assertCurrent),
  });
}
