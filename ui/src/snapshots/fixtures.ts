/** For tests only: a snapshot of every kind of tab, and what a service says of it when nothing has changed. */
import type { PluginInfo, Session } from "../api/client";
import type { SavedService, SavedTab, SavedView, Snapshot } from "./format";
import { fileKey, type ServiceFacts } from "./look";

export const session = (id: string, at = 100, more: Partial<Session> = {}): Session => ({
  id, display_name: `name of ${id}`, description: "", tool: "claude", status: "running", step: null, error: null, managed: true, project: "default",
  readonly: false, human_input: "normal", human_input_notice: "", counted: true, attachable: true, cwd: "/w", created_at: at, pid: 1,
  runtime_seconds: 1, memory_mb: 1, tmux: { session: id, clients: 0 }, ...more,
});

export const plugin = (id: string, state: PluginInfo["state"] = "enabled"): PluginInfo =>
  ({ id, name: { viewer: "File viewer", relay: "Relay", dialogue: "Dialogues", memory: "Memory" }[id] ?? id, state, error: null, description: "", version: "1", ui: id === "viewer" ? ["file-viewer"] : ["feature"] });

const file = { sessionId: "s-1", source: "workdir" as const, path: "docs/plan.md" };
const projectFile = { sessionId: "alpha", source: "project" as const, path: "notes.md" };

export const tab = (id: string, content: SavedTab["content"]): SavedTab => ({ id, content });

export const sessionsView = (more: Partial<SavedView> = {}): SavedView => ({
  feature: "sessions", project: "default", leftOpen: true, rightOpen: false, leftWidth: 300, split: 0.4,
  left: { open: true, active: "t2", tabs: [tab("t1", { kind: "session", sessionId: "s-1" }), tab("t2", { kind: "file", file }), tab("t3", { kind: "past", historyId: "old-1" })] },
  right: { open: false, active: "t5", tabs: [tab("t4", { kind: "status" }), tab("t5", { kind: "session", sessionId: "s-2" })] },
  focused: "left", selected: "s-1", ...more,
});

export const relayView = (more: Partial<SavedView> = {}): SavedView => ({
  feature: "plugin:relay", project: "alpha", leftOpen: true, rightOpen: true,
  left: { open: true, active: "r1", tabs: [tab("r1", { kind: "plugin", plugin: "relay", view: "progress", key: "alpha" }), tab("r2", { kind: "file", file: projectFile })] },
  right: null, focused: "left", ...more,
});

export const service = (connection = "c1", more: Partial<SavedService> = {}): SavedService => ({
  connection, origin: `http://${connection}.test`, path: "", name: "box", feature: "sessions", projects: { alpha: 50 },
  sessions: { "s-1": { name: "one", at: 100 }, "s-2": { name: "two", at: 100 }, "old-1": { name: "old", at: null } },
  views: [sessionsView(), relayView()], ...more,
});

export const snapshot = (more: Partial<Snapshot> = {}): Snapshot => ({
  version: 1, id: "id1", rev: "r1", name: "Morning", savedAt: 1000, active: "c1",
  panels: { leftOpen: true, rightOpen: true }, services: [service()], ...more,
});

export const facts = (more: Partial<ServiceFacts> = {}): ServiceFacts => ({
  sessions: { "s-1": session("s-1"), "s-2": session("s-2") },
  plugins: ["viewer", "relay", "dialogue", "memory"].map((id) => plugin(id)),
  projects: { alpha: 50 }, past: { "old-1": "old" },
  files: { [fileKey(file)]: "there", [fileKey(projectFile)]: "there" }, unreadable: [], ...more,
});
