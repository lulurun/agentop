import { expect, it } from "vitest";
import type { Session } from "../../api/client";
import type { PluginContext } from "../types";
import { projectState, type Project } from "../projects/state";
import { plugin } from "./index";

it("keeps plugin drafts, listings and fixed sessions independent", async () => {
  const relay = projectState("project-relay", "Paxton");
  const projects = projectState("projects", "Coordinator");
  relay.updateDraft("a", { name: "relay-draft" });
  relay.updateDraft("b", { name: "other-service" });
  projects.updateDraft("a", { name: "projects-draft" });
  expect(relay.useDrafts.getState().drafts.a.name).toBe("relay-draft");
  expect(relay.useDrafts.getState().drafts.b.name).toBe("other-service");
  expect(projects.useDrafts.getState().drafts.a.name).toBe("projects-draft");
  const rows = {
    p: { id: "p", project: "pilot", managed: true, display_name: "Paxton", status: "running" },
    f: { id: "f", project: "pilot", managed: true, display_name: "Fox", status: "running" },
    c: { id: "c", project: "pilot", managed: true, display_name: "Coordinator", status: "running" },
  } as unknown as Record<string, Session>;
  expect(relay.coordinatorOf("pilot", rows)).toBe("p");
  expect(projects.coordinatorOf("pilot", rows)).toBe("c");
  expect(relay.coordinatorTab("pilot")).toMatchObject({ plugin: "project-relay" });
  expect(plugin.feature!.label).toBe("Project Relay");
  expect(plugin.feature!.views.coordinator.tabLabel!("pilot")).toBe("Paxton: pilot");
});

it("a late listing stays on its original service and cannot replace a newer response", async () => {
  const relay = projectState("project-relay", "Paxton");
  const pending: ((rows: Project[]) => void)[] = [];
  const context = { client: { get: () => new Promise<Project[]>((resolve) => pending.push(resolve)) } } as unknown as PluginContext;
  const a = relay.listing.load(context, "a");
  const b = relay.listing.load(context, "b");
  const newer = relay.listing.load(context, "a");
  const row = (name: string) => ({ name } as Project);
  pending[2]([row("new-a")]);
  await newer;
  pending[1]([row("b")]);
  await b;
  pending[0]([row("old-a")]);
  await a;
  expect(relay.listing.snapshot("a")?.map((p) => p.name)).toEqual(["new-a"]);
  expect(relay.listing.snapshot("b")?.map((p) => p.name)).toEqual(["b"]);
  expect(relay.listing.snapshot("missing")).toBeNull();
});

it("publishes a creation refresh while a subsequent refresh is still pending", async () => {
  const relay = projectState("project-relay", "Paxton");
  const pending: ((rows: Project[]) => void)[] = [];
  const context = { client: { get: () => new Promise<Project[]>((resolve) => pending.push(resolve)) } } as unknown as PluginContext;
  const created = relay.listing.load(context, "a");
  const next = relay.listing.load(context, "a");
  pending[0]([{ name: "pilot" } as Project]);
  await created;
  expect(relay.listing.snapshot("a")?.[0].name).toBe("pilot");
  pending[1]([{ name: "pilot" } as Project]);
  await next;
});
