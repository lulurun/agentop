import { afterEach, expect, it, vi } from "vitest";
import { ServiceClient } from "./client";
import { bridgeBase, bridgePost, bridgeTerminalUrl } from "./bridgeTransport";

afterEach(() => vi.unstubAllGlobals());

it.each([
  "http://remote.example", "http://127.example", "ws://remote.example", "ws://127.0.0.1",
  "https://user:password@remote.example", "https://remote.example/?token=secret",
])("rejects %s before sending credentials", async (address) => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const client = new ServiceClient(address, "source-token");
  await expect(bridgePost(client, "tickets", {})).rejects.toThrow("Bridge requires HTTPS");
  await expect(bridgeTerminalUrl(client, "sid", 80, 24)).rejects.toThrow("Bridge requires HTTPS");
  expect(fetch).not.toHaveBeenCalled();
});

it.each(["http://127.0.0.1:9775", "http://localhost:9775", "http://[::1]:9775", "https://remote.example"])(
  "accepts %s", (address) => expect(bridgeBase(address).origin).toBe(address),
);

it.each([["https://remote.example/proxy", "wss:"], ["http://127.0.0.1:9775/proxy", "ws:"]])(
  "uses scoped tickets from the original %s origin", async (address, protocol) => {
    const fetch = vi.fn(async () => Response.json({ ticket: "one-use" }));
    vi.stubGlobal("fetch", fetch);
    const url = new URL(await bridgeTerminalUrl(new ServiceClient(address, "source-token"), "sid", 80, 24));
    expect(url.protocol).toBe(protocol);
    expect(url.pathname).toBe("/proxy/api/v2/ws/sessions/sid/terminal");
    expect(url.searchParams.get("ticket")).toBe("one-use");
    expect(url.searchParams.get("attachment")).toBe("true");
    expect(fetch).toHaveBeenCalledWith(new URL(address + "/api/v2/tickets"), expect.objectContaining({
      redirect: "error",
      credentials: "omit",
      headers: expect.objectContaining({ Authorization: "Bearer source-token" }),
      body: JSON.stringify({ purpose: "terminal", session_id: "sid" }),
    }));
  },
);

it("requests redirect rejection for HTTPS, including downgrade responses", async () => {
  const fetch = vi.fn(async (_url: URL, request: RequestInit) => {
    if (request.redirect === "error") throw new TypeError("redirect rejected");
    return Response.redirect("http://127.0.0.1/capture", 307);
  });
  vi.stubGlobal("fetch", fetch);
  const client = new ServiceClient("https://remote.example", "source-token");
  await expect(bridgePost(client, "plugins/remote-bridge/private", { capability: "private" })).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(1);
});
