import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Connection } from "../connections";
import type { PaletteItem, PaletteService } from "../palette/types";
import { useApp } from "../store";
import { palette as dialogues } from "./dialogue/palette";
import { registeredDialogues, type DialogueSummary } from "./dialogue/state";
import { palette as relay } from "./relay/palette";
import { useOverview } from "./relay/overview";

const app = useApp.getState();
const overview = useOverview.getState();
const connection = { id: "a", label: "a", url: "http://a.test", token: "t", clientId: "c", expiresAt: Date.now() + 1e9, issuedAt: 0, ttl: 1e6 } as Connection;
const service = (fields: Partial<PaletteService> = {}): PaletteService => ({ connection: "a", sessions: {}, current: true, linked: true, projects: [], ...fields });
const fetched = vi.fn();
const find = (items: PaletteItem[], name: string) => items.find((i) => i.name === name)!;

beforeEach(() => {
  fetched.mockReset();
  vi.stubGlobal("fetch", fetched);
  useApp.setState({ connections: [connection], activeId: "a", features: {}, scopes: {} } as never);
});
afterEach(() => {
  useApp.setState(app, true);
  useOverview.setState(overview, true);
  registeredDialogues.clear();
  vi.unstubAllGlobals();
});

describe("Relay's entries", () => {
  const site = {
    loaded: true, name: "site", run_state: "running", plan: { direction: "Paint it" }, actions: [{ id: "M1A1", title: "Fix the login" }],
    workers: [{ id: "W1", action: "M1A1", state: "working", opened_at: 5 }, { id: "W2", action: "M1A1", state: "reported", opened_at: 6 }],
  };
  beforeEach(() => useOverview.setState({ services: { a: { url: "http://a.test", state: "current", projects: ["site"], bodies: { site } } } } as never));

  it("are the projects and Workers already known, asking for nothing; one with a session is that session", () => {
    const items = relay.items(service({ sessions: { x: { id: "x", project: "site", display_name: "W1" } } as never, projects: ["site", "found"] }));
    expect(items.map((i) => `${i.kind}: ${i.name}`)).toEqual(["Relay project: site", "Relay Worker: W2", "Relay project: found", "Action: New Relay project", "Page: Relay overview"]);
    expect(find(items, "W2")).toMatchObject({ project: "site", keywords: "Fix the login" });
    expect(fetched).not.toHaveBeenCalled();
  });

  it("a service away keeps them, without what makes something new", () => {
    const items = relay.items(service({ current: false, linked: false }));
    expect(items.map((i) => i.name)).toEqual(["site", "W1", "W2"]);
  });

  it("a Worker is looked up only when chosen, and what it left opens", async () => {
    fetched.mockImplementation(async () => new Response(JSON.stringify({ session: "s2", state: "gone", report: "r/W2.md" })));
    const worker = find(relay.items(service()), "W2");
    expect(await worker.find!(new AbortController().signal)).toEqual({
      connection: "a", feature: "plugin:relay", project: "site", content: { kind: "file", file: { sessionId: "site", source: "project", path: "r/W2.md" } },
    });
    expect(fetched).toHaveBeenCalledOnce();
    fetched.mockImplementation(async () => new Response(JSON.stringify({ session: "s2", state: "gone", report: null })));
    expect(await worker.find!(new AbortController().signal)).toContain("W2 left nothing to open");
  });
});

describe("Dialogues' entries", () => {
  const dialogue = { id: "d1", title: "Tabs or spaces", scenario: "debate", name_a: "A", name_b: "B", running: true } as unknown as DialogueSummary;
  beforeEach(() => registeredDialogues.set("a", [dialogue]));

  it("stop and remove only the one shown, and both ask", () => {
    expect(dialogues.items(service()).map((i) => i.name)).toEqual(["Tabs or spaces", "New dialogue"]);
    useApp.setState({
      features: { a: "plugin:dialogue" }, scopes: { a: { "plugin:dialogue": "d1" } }, pluginsLoaded: true,
      plugins: [{ id: "dialogue", name: "Dialogues", state: "enabled", ui: ["feature"] }],
    } as never);
    const items = dialogues.items(service());
    for (const name of ["Stop dialogue Tabs or spaces", "Remove dialogue Tabs or spaces"]) expect(find(items, name).ask, name).toBeTruthy();
    expect(find(items, "Remove dialogue Tabs or spaces").ask!.text).toContain("Both agents are stopped first");
    expect(fetched).not.toHaveBeenCalled();
  });
});
