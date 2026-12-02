import { afterEach, expect, it, vi } from "vitest";
import { ServiceClient } from "../../api/client";
import { BridgeBackground, type Receipt } from "./background";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each(["submitted", "no_handler", "grant_lost", "delivery_lost"])(
  "keeps using the source connection and handles %s once", async (outcome) => {
    vi.useFakeTimers();
    let active = "source";
    let token = "original";
    let claimed = false;
    const calls: { action: string; token: string | null; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: URL, request: RequestInit) => {
      expect(url.origin).toBe("https://source.example");
      const action = url.pathname.split("/").at(-1)!;
      const body = JSON.parse(String(request.body));
      calls.push({ action, token: new Headers(request.headers).get("Authorization"), body });
      if (action === "attach") return Response.json({ capability: "private" });
      expect(body.capability).toBe("private");
      if (action === "claim" && !claimed && active === "destination") {
        claimed = true;
        return Response.json({ request_id: "id", payload: { operation: "test" } });
      }
      if (action === "dispatch" && outcome === "grant_lost") throw new Error("response lost");
      if (action === "dispatch") return Response.json({ granted: true });
      return Response.json(null);
    }));
    const deliver = vi.fn(async (): Promise<Receipt> => {
      if (outcome === "delivery_lost") throw new Error("destination response lost");
      return { status: "submitted", reason: "submitted" };
    });
    const target = { connection: "B", project: "p", session: "id", name: "dev" };
    const prepare = vi.fn(async () => ({ target, submit: deliver }));
    const receiver = new BridgeBackground(outcome === "no_handler" ? undefined : prepare);
    const source = new ServiceClient("https://source.example", () => token);
    try {
      receiver.attach("source", source, "sid", "proof");
      await vi.advanceTimersByTimeAsync(100);
      active = "destination";
      token = "renewed";
      receiver.attach("source", source, "sid", "second-proof");
      await vi.advanceTimersByTimeAsync(7500);
      expect(calls.filter(({ action }) => action === "attach")).toHaveLength(1);
      expect(calls.filter(({ action }) => action === "dispatch")).toHaveLength(outcome === "no_handler" ? 0 : 1);
      if (outcome !== "no_handler") expect(calls.find(({ action }) => action === "dispatch")?.body.target).toEqual(target);
      expect(deliver).toHaveBeenCalledTimes(["submitted", "delivery_lost"].includes(outcome) ? 1 : 0);
      const receipts = calls.filter(({ action }) => action === "receipt");
      if (outcome === "grant_lost") expect(receipts).toHaveLength(0);
      else {
        expect(receipts).toHaveLength(1);
        expect(receipts[0].token).toBe("Bearer renewed");
        expect(receipts[0].body.status).toBe({ submitted: "submitted", no_handler: "failed", delivery_lost: "unknown" }[outcome]);
      }
    } finally {
      receiver.close();
      await vi.advanceTimersByTimeAsync(0);
    }
    expect(calls.at(-1)?.action).toBe("release");
  },
);
