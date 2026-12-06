import { expect, it } from "vitest";
import type { Session } from "../../api/client";
import type { PluginContext } from "../types";
import { plugin } from "./index";
import { listing, paxtonOf, paxtonTab, registerSessions, updateDraft, useDrafts, type Project } from "./state";

it("keeps drafts per service and shows Paxton in the fixed tab", () => {
  updateDraft("a", { name: "relay-draft" });
  updateDraft("b", { name: "other-service" });
  expect(useDrafts.getState().drafts.a.name).toBe("relay-draft");
  expect(useDrafts.getState().drafts.b.name).toBe("other-service");
  const rows = {
    p: { id: "p", project: "pilot", managed: true, display_name: "Paxton", status: "running" },
    f: { id: "f", project: "pilot", managed: true, display_name: "Fox", status: "running" },
  } as unknown as Record<string, Session>;
  expect(paxtonOf("pilot", rows)).toBe("p");
  expect(paxtonTab("pilot")).toMatchObject({ plugin: "relay", view: "paxton" });
  expect(plugin.feature!.label).toBe("Relay");
  expect(plugin.feature!.views.paxton.tabLabel!("pilot")).toBe("Paxton: pilot");
});

it("a late listing stays on its original service and cannot replace a newer response", async () => {
  const pending: ((rows: Project[]) => void)[] = [];
  const context = { client: { get: () => new Promise<Project[]>((resolve) => pending.push(resolve)) } } as unknown as PluginContext;
  const a = listing.load(context, "late-a");
  const b = listing.load(context, "late-b");
  const newer = listing.load(context, "late-a");
  const row = (name: string) => ({ name } as Project);
  pending[2]([row("new-a")]);
  await newer;
  pending[1]([row("b")]);
  await b;
  pending[0]([row("old-a")]);
  await a;
  expect(listing.snapshot("late-a")?.map((p) => p.name)).toEqual(["new-a"]);
  expect(listing.snapshot("late-b")?.map((p) => p.name)).toEqual(["b"]);
  expect(listing.snapshot("missing")).toBeNull();
});

it("publishes a creation refresh while a subsequent refresh is still pending", async () => {
  const pending: ((rows: Project[]) => void)[] = [];
  const context = { client: { get: () => new Promise<Project[]>((resolve) => pending.push(resolve)) } } as unknown as PluginContext;
  const created = listing.load(context, "create");
  const next = listing.load(context, "create");
  pending[0]([{ name: "pilot" } as Project]);
  await created;
  expect(listing.snapshot("create")?.[0].name).toBe("pilot");
  pending[1]([{ name: "pilot" } as Project]);
  await next;
});

it("registers only the loaded projects' tmux sessions with their scope and project", async () => {
  const context = { client: { get: async () => [{ name: "pilot" }] } } as unknown as PluginContext;
  const rows = {
    o: { id: "o", project: "xyz", display_name: "Other", managed: true, attachable: true },
    p: { id: "p", project: "pilot", display_name: "Paxton", managed: true, attachable: true },
    h: { id: "h", project: "pilot", display_name: "Gone", managed: true, attachable: false },
  } as unknown as Record<string, Session>;
  expect(registerSessions("register", rows)).toEqual([]);
  await listing.load(context, "register");
  expect(registerSessions("register", rows)).toEqual([
    { hostId: "register", sessionId: "p", name: "Paxton", where: "Relay", project: "pilot" },
  ]);
  expect(registerSessions("other-host", rows)).toEqual([]);
});
