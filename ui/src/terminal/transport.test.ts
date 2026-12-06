import { afterEach, expect, it, vi } from "vitest";
import { ServiceClient } from "../api/client";
import { connectTerminal, reconcileTerminals, terminalGuard } from "./transport";

class Socket {
  static OPEN = 1;
  readyState = 0;
  binaryType = "";
  onopen?: () => void;
  onmessage?: (event: MessageEvent) => void;
  onclose?: (event: CloseEvent) => void;
  frames: { type: string; data: string; id: string }[] = [];
  ack = true;
  send(value: string | Uint8Array) {
    if (typeof value !== "string") return;
    const frame = JSON.parse(value);
    if (frame.type !== "input") return;
    this.frames.push(frame);
    if (this.ack) queueMicrotask(() => this.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "input-ack", id: frame.id, status: "accepted" }) })));
  }
  close() { this.readyState = 3; this.onclose?.(new CloseEvent("close")); }
  open(ready = true) { this.readyState = 1; this.onopen?.(); if (ready) this.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "ready", input_protocol: 1 }) })); }
}
const clients: ServiceClient[] = [];
async function connection() {
  vi.stubGlobal("WebSocket", Socket);
  const client = new ServiceClient("https://host", "token");
  clients.push(client);
  vi.spyOn(client, "terminalUrl").mockResolvedValue("wss://host/api/v3/core/sessions/session/terminal?ticket=one");
  const transport = await connectTerminal(client, "session");
  const socket = transport.socket as unknown as Socket;
  socket.open();
  return { transport, socket, client };
}
afterEach(() => { for (const client of clients.splice(0)) reconcileTerminals(client, new Set()); vi.unstubAllGlobals(); vi.useRealTimers(); });

it("shares visible/background transport and orders complete submissions without shell interpretation", async () => {
  const { transport, socket, client } = await connection();
  const view = transport.attach();
  expect(await connectTerminal(client, "session")).toBe(transport);
  const text = "日本語 🧪\n$(literal); `text`";
  await Promise.all([transport.input(text, true, 0, () => {}), transport.input("second", true, 0, () => {})]);
  expect(socket.frames.map((frame) => frame.data)).toEqual([`\x1b[200~${text}\x1b[201~`, "\r", "\x1b[200~second\x1b[201~", "\r"]);
  view.close();
});

it("blocks known drafts and UI ownership, and preserves an SDK paste until an explicit Enter", async () => {
  const { transport, socket, client } = await connection();
  const unguard = terminalGuard(client, "session", () => "owned");
  await expect(transport.input("blocked", true, 0, () => {})).rejects.toThrow("owned");
  unguard();
  transport.manual(new TextEncoder().encode("draft"));
  await expect(transport.input("blocked", true, 0, () => {})).rejects.toThrow("draft");
  transport.manual(new TextEncoder().encode("\r"));
  await transport.input("paste", false, 0, () => {});
  await expect(transport.input("another", true, 0, () => {})).rejects.toThrow("draft");
  await transport.input("\r", false, 0, () => {}, undefined, true);
  expect(socket.frames.map((frame) => frame.data)).toEqual(["\x1b[200~paste\x1b[201~", "\r"]);
});

it("never replays unknown input and refuses subsequent writes after a lost acknowledgement", async () => {
  vi.useFakeTimers();
  const { transport, socket } = await connection();
  socket.ack = false;
  const write = transport.input("once", true, 0, () => {});
  const outcome = expect(write).rejects.toMatchObject({ outcome: "unknown" });
  await vi.advanceTimersByTimeAsync(10_001);
  await outcome;
  socket.ack = true;
  await expect(transport.input("retry", true, 0, () => {})).rejects.toThrow("draft");
  expect(socket.frames).toHaveLength(1);
});

it("cancels before paste, and reports unknown without Enter if cancelled after paste", async () => {
  vi.useFakeTimers();
  const { transport, socket } = await connection();
  const cancelled = new AbortController(); cancelled.abort();
  await expect(transport.input("none", true, 0, () => {}, cancelled.signal)).rejects.toMatchObject({ outcome: "rejected" });
  expect(socket.frames).toHaveLength(0);
  const controller = new AbortController();
  const input = transport.input("partial", true, 500, () => {}, controller.signal);
  const outcome = expect(input).rejects.toMatchObject({ outcome: "unknown" });
  await vi.advanceTimersByTimeAsync(1);
  controller.abort();
  await vi.advanceTimersByTimeAsync(500);
  await outcome;
  expect(socket.frames.map((frame) => frame.data)).toEqual(["\x1b[200~partial\x1b[201~"]);
});

it("waits for terminal readiness before sending any SDK bytes", async () => {
  vi.stubGlobal("WebSocket", Socket);
  const client = new ServiceClient("https://host", "token"); clients.push(client);
  vi.spyOn(client, "terminalUrl").mockResolvedValue("wss://host/terminal");
  const transport = await connectTerminal(client, "session");
  const socket = transport.socket as unknown as Socket;
  socket.open(false);
  const pending = transport.input("ready", true, 0, () => {});
  await Promise.resolve();
  expect(socket.frames).toEqual([]);
  socket.onmessage?.(new MessageEvent("message", { data: JSON.stringify({ type: "ready", input_protocol: 1 }) }));
  await pending;
  expect(socket.frames.map((frame) => frame.data)).toEqual(["\x1b[200~ready\x1b[201~", "\r"]);
});

it("preserves known UI copy mode instead of typing a prompt into tmux's scrollback controls", async () => {
  const { transport, socket } = await connection();
  transport.manual(new TextEncoder().encode("\x1b[<64;1;1M"));
  await expect(transport.input("blocked", true, 0, () => {})).rejects.toThrow("copy mode");
  expect(socket.frames).toEqual([]);
  transport.manual(new TextEncoder().encode("\x1b"));
  await transport.input("after owner exits", true, 0, () => {});
  expect(socket.frames).toHaveLength(2);
});

it("keeps terminal capability replies out of draft tracking", async () => {
  const { transport, socket } = await connection();
  transport.manual(new TextEncoder().encode("\x1b[?1;2c"));
  await transport.input("no draft", true, 0, () => {});
  expect(socket.frames).toHaveLength(2);
});
