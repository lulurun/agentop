import { afterEach, expect, it, vi } from "vitest";
import { ServiceClient } from "../../api/client";
import type { Connection } from "../../connections";
import { BridgeBackground } from "./background";
import { prepareRemote } from "./delivery";

const source = "https://source.example";
const destination = "https://destination.example";
const text = "私的な 🧪\r\n\t$(command); `other` | $HOME >file\n";
const session = { id: "build-1", project: "work", display_name: "build", managed: true, readonly: false,
  status: "running", tmux: { session: "build-1" }, pid: 123, created_at: 42 };
const send = { operation: "send", connection: "Desk", session: "build", text };

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function exercise(payload: Record<string, unknown>, options: {
  saved?: (entry: Connection) => Connection[];
  grant?: (entry: Connection) => void;
  destination?: (path: string) => Response | undefined;
} = {}) {
  vi.useFakeTimers();
  const saved: Connection = { id: "b", url: destination, label: "Destination", alias: "Desk",
    token: "destination-token", clientId: "client-b", expiresAt: Date.now() + 20_000 };
  const calls: { origin: string; path: string; method: string; token: string | null; body?: Record<string, unknown> }[] = [];
  let claimed = false;
  vi.stubGlobal("fetch", vi.fn(async (url: URL, request: RequestInit) => {
    const path = url.pathname.replace("/api/v2/", "");
    const body = request.body ? JSON.parse(String(request.body)) : undefined;
    calls.push({ origin: url.origin, path, method: request.method!, token: new Headers(request.headers).get("Authorization"), body });
    expect(request).toMatchObject({ redirect: "error", credentials: "omit", cache: "no-store" });
    if (url.origin === source) {
      expect(calls.at(-1)?.token).toBe("Bearer source-token");
      const action = path.split("/").at(-1);
      if (action === "attach") return Response.json({ capability: "private-capability" });
      expect(body.capability).toBe("private-capability");
      if (action === "claim" && !claimed) {
        claimed = true;
        return Response.json({ request_id: "request", payload });
      }
      if (action === "dispatch") {
        options.grant?.(saved);
        return Response.json({ granted: true });
      }
      return Response.json(null);
    }
    expect(url.origin).toBe(destination);
    expect(body?.capability).toBeUndefined();
    const reply = options.destination?.(path);
    if (reply) return reply;
    if (path === "sessions") return Response.json([session]);
    if (path === "projects") return Response.json([{ name: "work" }]);
    if (path === "sessions/build-1/submit-prompt/request") return Response.json({ status: "submitted" });
    throw new Error("Unexpected destination request");
  }));
  const worker = new BridgeBackground(prepareRemote(() => options.saved?.(saved) ?? [saved]));
  try {
    worker.attach("a", new ServiceClient(source, "source-token"), "source-session", "proof");
    await vi.advanceTimersByTimeAsync(8000);
  } finally {
    worker.close();
    await vi.advanceTimersByTimeAsync(0);
  }
  return {
    calls: calls.filter((call) => call.origin === destination),
    grants: calls.filter((call) => call.path.endsWith("/dispatch")),
    receipts: calls.filter((call) => call.path.endsWith("/receipt")).map(({ body }) => body),
  };
}

it("resolves the destination alias, reads its sessions, and submits exact text once using its renewed token", async () => {
  const { calls, grants, receipts } = await exercise(send, {
    grant: (entry) => { entry.token = "rotated-destination-token"; },
  });
  const target = { connection: "Desk", project: "work", session: "build-1", name: "build" };
  expect(grants.map(({ body }) => body?.target)).toEqual([target]);
  expect(receipts).toEqual([{ capability: "private-capability", status: "submitted", reason: "submitted" }]);
  expect(calls.map(({ path, method, token, body }) => ({ path, method, token, body }))).toEqual([
    { path: "sessions", method: "GET", token: "Bearer destination-token", body: undefined },
    { path: "sessions/build-1/submit-prompt/request", method: "POST", token: "Bearer rotated-destination-token",
      body: { project: "work", pid: 123, created_at: 42, name: "build", route: "session", text } },
  ]);
});

it.each(["Coordinator", "Paxton"])("uses the destination's exact %s role session", async (name) => {
  const { calls, grants } = await exercise({ operation: "send", connection: "Desk", project: "work", text }, {
    destination: (path) => {
      if (path === "projects/work/prompt-target") return Response.json({ status: "resolved", session: "build-1" });
      if (path === "sessions/build-1") return Response.json({ ...session, display_name: name });
    },
  });
  expect(calls.map(({ path }) => path)).toEqual(["projects/work/prompt-target", "sessions/build-1", "sessions/build-1/submit-prompt/request"]);
  expect(calls[2].body).toMatchObject({ route: "project", name });
  expect(grants[0].body?.target).toMatchObject({ name, session: "build-1" });
});

it("returns listings without a dispatch grant", async () => {
  const listed = await exercise({ operation: "list" });
  expect(listed.calls).toHaveLength(0);
  expect(listed.grants).toHaveLength(0);
  expect(listed.receipts[0]).toMatchObject({ status: "listed", inventory: { connections: ["Desk"] } });
  const detail = await exercise({ operation: "list", connection: "Desk" });
  expect(detail.grants).toHaveLength(0);
  expect(detail.receipts[0]).toMatchObject({
    status: "listed", inventory: { projects: ["work"], sessions: [{ project: "work", session: "build-1", name: "build" }] },
  });
  expect(detail.calls.every(({ method }) => method === "GET")).toBe(true);
});

it("rejects duplicate saved aliases before reaching a destination", async () => {
  const result = await exercise(send, { saved: (entry) => [entry, { ...entry, id: "c", url: "https://other.example" }] });
  expect(result.calls).toHaveLength(0);
  expect(result.grants).toHaveLength(0);
  expect(result.receipts[0]).toMatchObject({ status: "failed", reason: "ambiguous_connection" });
});

it("reports duplicate session names and accepts an explicit project scope", async () => {
  const options = { destination: (path: string) => path === "sessions"
    ? Response.json([session, { ...session, id: "build-2", project: "other" }]) : undefined };
  const ambiguous = await exercise(send, options);
  expect(ambiguous.grants).toHaveLength(0);
  expect(ambiguous.receipts[0]).toMatchObject({
    reason: "ambiguous_target", matches: ["work/build (build-1)", "other/build (build-2)"],
  });
  const scoped = await exercise({ ...send, scope: "work" }, options);
  expect(scoped.calls.at(-1)?.path).toBe("sessions/build-1/submit-prompt/request");
});

it.each([{ status: "exited" }, { readonly: true }, { managed: false }])("rejects an ineligible exact target %j", async (change) => {
  const result = await exercise(send, { destination: (path) => path === "sessions"
    ? Response.json([{ ...session, ...change }, { ...session, display_name: "builder" }]) : undefined });
  expect(result.grants).toHaveLength(0);
  expect(result.receipts[0]).toMatchObject({ status: "failed", reason: "target_not_writable" });
});

it("does not sign in or dispatch on an expired or rejected destination token", async () => {
  const expired = await exercise(send, { saved: (entry) => [{ ...entry, expiresAt: 0, serviceToken: "never-use" }] });
  expect(expired.calls).toHaveLength(0);
  expect(expired.grants).toHaveLength(0);
  expect(expired.receipts[0]).toMatchObject({ reason: "destination_signed_out" });
  const revoked = await exercise(send, { destination: () => new Response(null, { status: 401 }) });
  expect(revoked.calls).toHaveLength(1);
  expect(revoked.grants).toHaveLength(0);
  expect(revoked.receipts[0]).toMatchObject({ reason: "destination_signed_out" });
});

it("refuses an insecure destination and never forwards a renewed token to a changed origin", async () => {
  const insecure = await exercise(send, { saved: (entry) => [{ ...entry, url: "http://destination.example" }] });
  expect(insecure.calls).toHaveLength(0);
  expect(insecure.receipts[0]).toMatchObject({ reason: "destination_transport" });
  const changed = await exercise(send, { grant: (entry) => { entry.url = "https://other.example"; } });
  expect(changed.calls).toHaveLength(1);
  expect(changed.receipts[0]).toMatchObject({ reason: "stale_target" });
});

it.each(["stale_target", "lost-response"])("never retries or falls back after %s", async (outcome) => {
  const result = await exercise(send, { destination: (path) => {
    if (!path.endsWith("/submit-prompt/request")) return;
    if (outcome === "lost-response") throw new TypeError("response lost");
    return Response.json({ status: "rejected", reason: outcome });
  } });
  expect(result.calls.filter(({ method }) => method === "POST")).toHaveLength(1);
  expect(result.grants).toHaveLength(1);
  expect(result.receipts).toHaveLength(1);
  expect(result.receipts[0]).toMatchObject(outcome === "stale_target"
    ? { status: "failed", reason: outcome } : { status: "unknown", reason: "dispatch_unconfirmed" });
});
