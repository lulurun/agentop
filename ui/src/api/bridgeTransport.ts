import { ApiError, type ServiceClient } from "./client";

export function bridgeBase(address: string): URL {
  const url = new URL(address);
  const host = url.hostname;
  const loopback = host === "localhost" || host === "[::1]" || /^127(?:\.\d{1,3}){3}$/.test(host);
  if ((url.protocol !== "https:" && !(url.protocol === "http:" && loopback))
      || url.username || url.password || url.search || url.hash) {
    throw new Error("Bridge requires HTTPS or loopback HTTP");
  }
  return url;
}

export function supportsBridge(client: ServiceClient): boolean {
  try {
    if (typeof window !== "undefined" && window.location.protocol === "http:") {
      bridgeBase(window.location.origin);
    }
    bridgeBase(client.baseUrl);
    return true;
  } catch {
    return false;
  }
}

export async function bridgePost<T>(
  client: ServiceClient, path: string, body: unknown, signal?: AbortSignal, keepalive = false,
): Promise<T> {
  const base = bridgeBase(client.baseUrl);
  const prefix = `${base.pathname.replace(/\/+$/, "")}/api/v2/`;
  const target = new URL(base.origin + prefix + path);
  if (!target.pathname.startsWith(prefix)) throw new Error("Invalid bridge API path");
  const timeout = AbortSignal.timeout(5_000);
  const response = await fetch(target, {
    method: "POST",
    headers: { Authorization: `Bearer ${client.token}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
    redirect: "error",
    credentials: "omit",
    cache: "no-store",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    keepalive,
  });
  if (!response.ok) throw new ApiError(response.status, "Bridge request rejected");
  return response.json() as Promise<T>;
}

export async function bridgeTerminalUrl(client: ServiceClient, session: string, cols: number, rows: number): Promise<string> {
  const url = bridgeBase(client.baseUrl);
  const { ticket } = await bridgePost<{ ticket: string }>(client, "tickets", { purpose: "terminal", session_id: session });
  // Browser WebSockets reject redirects during the opening handshake.
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.pathname = `${url.pathname.replace(/\/+$/, "")}/api/v2/ws/sessions/${encodeURIComponent(session)}/terminal`;
  url.search = new URLSearchParams({ ticket, cols: String(cols), rows: String(rows), attachment: "true" }).toString();
  return url.href;
}
