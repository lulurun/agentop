import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Connection } from "../connections";
import { useApp } from "../store";
import { go } from "./go";

const app = useApp.getState();
const connection = (id: string): Connection => ({ id, label: id, url: `http://${id}.test`, token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: 0, ttl: 1e6 } as Connection);
const content = { kind: "session", sessionId: "w" } as const;

let entered: () => void;
const openTabIn = vi.fn();
const setFeature = vi.fn((feature: string) => useApp.setState((s) => ({ features: { ...s.features, [s.activeId]: feature } } as never)));
const switchTo = vi.fn((id: string) => useApp.setState({ activeId: id }));

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("fetch", () => new Promise(() => undefined));
  const plugins = [{ id: "relay", name: "Relay", state: "enabled", ui: ["feature"] }];
  useApp.setState({
    connections: [connection("a"), connection("b")], activeId: "a", plugins, pluginsLoaded: true, features: {}, scopes: {}, layouts: {}, projectViews: {},
    openTabIn, setFeature, switchTo, setProject: () => new Promise<void>((done) => { entered = done; }),
  } as never);
});
afterEach(() => {
  useApp.setState(app, true);
  vi.unstubAllGlobals();
});

it("goes to the service, then its feature, then opens the tab in that very project", async () => {
  const going = go({ connection: "b", feature: "plugin:relay", project: "site", content });
  expect(switchTo).toHaveBeenCalledWith("b");
  expect(setFeature).toHaveBeenCalledWith("plugin:relay");
  expect(openTabIn).not.toHaveBeenCalled();
  entered();
  await going;
  expect(openTabIn).toHaveBeenCalledWith({ connection: "b", feature: "plugin:relay", project: "site" }, content, "left");
});

it("a late answer moves nobody who went elsewhere: its tab waits in its own view", async () => {
  const going = go({ connection: "b", feature: "plugin:relay", project: "site", content });
  useApp.getState().switchTo("a");
  switchTo.mockClear();
  setFeature.mockClear();
  entered();
  await going;
  expect(useApp.getState().activeId).toBe("a");
  expect(switchTo).not.toHaveBeenCalled();
  expect(setFeature).not.toHaveBeenCalled();
  expect(openTabIn).toHaveBeenCalledWith({ connection: "b", feature: "plugin:relay", project: "site" }, content, "left");
});

it("does nothing for a service that was forgotten", async () => {
  await go({ connection: "gone", feature: "sessions", content });
  expect(switchTo).not.toHaveBeenCalled();
  expect(openTabIn).not.toHaveBeenCalled();
});
