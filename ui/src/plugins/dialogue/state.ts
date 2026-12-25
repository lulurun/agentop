/**
 * The Dialogues feature's shared state: the list of dialogues on the service,
 * polled while any of the feature's pieces is on screen, and the dialogue
 * picked last. Also the tabs it opens, and how picking a dialogue lays them out.
 */
import { useEffect } from "react";
import { create } from "zustand";
import { activeClient, isShown, layoutIn, layoutOf, ownerOf, refreshSessionRegistry, useApp, type ViewOwner } from "../../store";
import type { Session } from "../../api/client";
import { busyKey, once } from "../../sessionActions";
import { areasOf, focusArea, focusedTab, open, type Layout, type TabContent } from "../../tabs";
import type { PluginClient } from "../types";

export const PLUGIN_ID = "dialogue";
export const FEATURE = `plugin:${PLUGIN_ID}` as const;
const POLL_MS = 3_000;

export type Side = "a" | "b";

export interface DialogueSummary {
  id: string;
  title: string;
  scenario: string;
  status: string;
  /** Not finished yet: starting or running. */
  running: boolean;
  agent_a: string | null;
  agent_b: string | null;
  name_a: string;
  name_b: string;
  session_a: string | null;
  session_b: string | null;
  session_a_alive: boolean;
  session_b_alive: boolean;
  start_time: string | null;
  end_time: string | null;
  max_turns: number | null;
  error: string | null;
}

export interface DialogueStats {
  turns: number;
  turns_a: number;
  turns_b: number;
  words_a: number;
  words_b: number;
  retries: number;
  duration_seconds: number | null;
  completed_by: string | null;
}

export interface DialogueDetail extends DialogueSummary {
  cwd: string;
  brief: string;
  progress: string;
  log_tail: string;
  stats: DialogueStats;
}

export interface Turn {
  turn: number;
  side: Side;
  name: string;
  status: string;
  body: string;
  at: string | null;
}

export interface DialogueFile {
  path: string;
  size: number;
  modified: number;
}

export interface FileText {
  path: string;
  size: number;
  truncated: boolean;
  binary: boolean;
  text: string;
}

export interface Scenario {
  id: string;
  name: string;
  summary: string;
  shelf: boolean;
  name_a: string;
  name_b: string;
  max_turns: number;
  description: string;
  fields: string[];
}

export const dialoguePath = (id: string) => `/dialogues/${encodeURIComponent(id)}`;

// ------------------------------------------------------------------ the list

interface DialogueState {
  items: DialogueSummary[] | null;
  /** The dialogue picked last. The right panel shows the focused tab's dialogue, or this one. */
  selected: string | null;
}

export const useDialogues = create<DialogueState>(() => ({ items: null, selected: null }));

export const registeredDialogues = new Map<string, DialogueSummary[]>();

export function registerSessions(hostId: string, sessions: Record<string, Session>) {
  return (registeredDialogues.get(hostId) ?? []).flatMap((dialogue) => Object.values(sessions)
    .filter((session) => session.managed && session.attachable
      && (session.project === dialogue.id || session.id === dialogue.session_a || session.id === dialogue.session_b))
    .map((session) => ({ hostId, sessionId: session.id, where: "Dialogue", project: dialogue.id,
      name: session.id === dialogue.session_a ? dialogue.name_a
        : session.id === dialogue.session_b ? dialogue.name_b : session.display_name })));
}

/** The dialogues of a service as last listed, shown now or not. */
export const knownDialogues = (connection: string) => registeredDialogues.get(connection) ?? [];

let watchers = 0;
let timer: ReturnType<typeof setInterval> | undefined;
let polled: PluginClient | null = null;

export async function refreshDialogues(client: PluginClient): Promise<void> {
  const hostId = useApp.getState().activeId;
  const items = await client.get<DialogueSummary[]>("/dialogues").catch(() => null);
  // A reply for a service the app has since left is dropped.
  if (items && client === polled && hostId === useApp.getState().activeId) {
    registeredDialogues.set(hostId, items);
    useDialogues.setState({ items });
    refreshSessionRegistry();
  }
}

/** The dialogues on the service, kept fresh while a component using this is mounted. */
export function useDialogueList(client: PluginClient): DialogueSummary[] | null {
  useEffect(() => {
    if (polled !== client) {
      polled = client;
      useDialogues.setState({ items: null, selected: null });
    }
    watchers += 1;
    void refreshDialogues(client);
    timer ??= setInterval(() => polled && document.visibilityState !== "hidden" && void refreshDialogues(polled), POLL_MS);
    return () => {
      watchers -= 1;
      if (watchers === 0) {
        clearInterval(timer);
        timer = undefined;
      }
    };
  }, [client]);
  return useDialogues((s) => s.items);
}

export function useDialogue(client: PluginClient, id: string): DialogueSummary | null | undefined {
  const items = useDialogueList(client);
  if (items === null) return undefined; // not loaded yet
  return items.find((d) => d.id === id) ?? null;
}

// ------------------------------------------------------------------ tabs

/** A tab's key is the dialogue's ID, a colon, then the agent's side or a file's path. IDs have no colon. */
export function keyOf(id: string, rest: string): string {
  return `${id}:${rest}`;
}

export function splitKey(key: string): [id: string, rest: string] {
  const at = key.indexOf(":");
  return at < 0 ? [key, ""] : [key.slice(0, at), key.slice(at + 1)];
}

export const agentTab = (id: string, side: Side): TabContent => ({ kind: "plugin", plugin: PLUGIN_ID, view: "agent", key: keyOf(id, side) });
export const fileTab = (id: string, path: string): TabContent => ({ kind: "plugin", plugin: PLUGIN_ID, view: "file", key: keyOf(id, path) });
export const wizardTab: TabContent = { kind: "plugin", plugin: PLUGIN_ID, view: "new" };

function isView(content: TabContent, view: string): boolean {
  return content.kind === "plugin" && content.plugin === PLUGIN_ID && content.view === view;
}

/** The dialogue a tab of this feature belongs to, if any. */
export function dialogueOf(content: TabContent | undefined): string | null {
  if (!content || content.kind !== "plugin" || content.plugin !== PLUGIN_ID || !content.key) return null;
  return splitKey(content.key)[0];
}

/** A dialogue's two agents, side by side: A in the left area and B in the right one. */
export function showAgents(layout: Layout, id: string): Layout {
  return focusArea(open(open(layout, agentTab(id, "a"), "left"), agentTab(id, "b"), "right"), "left");
}

/**
 * Each dialogue is a project with its own tabs: show this one's as they were left, or its two agents
 * if it has none or is picked again. `connection` is the service it was asked on, when asked after an await.
 */
export async function selectDialogue(id: string, connection = useApp.getState().activeId): Promise<void> {
  if (useApp.getState().activeId !== connection) return;
  useDialogues.setState({ selected: id });
  const owner: ViewOwner = { connection, feature: FEATURE, project: id };
  const again = isShown(useApp.getState(), owner);
  await useApp.getState().setProject(FEATURE, id);
  // Whatever is shown by now, the agents go only into this dialogue's own tabs.
  if (!again && areasOf(layoutIn(useApp.getState(), owner)).length > 0) return;
  const app = useApp.getState();
  app.openTabIn(owner, agentTab(id, "a"), "left");
  app.openTabIn(owner, agentTab(id, "b"), "right");
  app.focusAreaIn(owner, "left");
}

export async function openFile(id: string, path: string): Promise<void> {
  const owner: ViewOwner = { connection: useApp.getState().activeId, feature: FEATURE, project: id };
  useDialogues.setState({ selected: id });
  if (!isShown(useApp.getState(), owner)) await useApp.getState().setProject(FEATURE, id);
  useApp.getState().openTabIn(owner, fileTab(id, path), "right", "tab");
}

/** Open a dialogue's Host in that dialogue's own tabs, on the service asked, whatever is shown by the time it answers. */
export async function openHostFor(id: string, client: PluginClient = activeClient(useApp.getState()).plugin(PLUGIN_ID)): Promise<void> {
  const owner: ViewOwner = { connection: useApp.getState().activeId, feature: FEATURE, project: id };
  const service = activeClient(useApp.getState());
  const row = await useApp.getState().act(() => client.post<Session>(`${dialoguePath(id)}/host`));
  const app = useApp.getState();
  if (!row || !app.rememberSession(owner.connection, service, row) || app.activeId !== owner.connection) return;
  app.openTabIn(owner, { kind: "session", sessionId: row.id }, "left");
}

/** The wizard belongs to no dialogue, so it opens with none shown. */
export function openWizard(): void {
  useApp.getState().setFeature(FEATURE);
  void useApp.getState().setProject(FEATURE, null);
  useApp.getState().openTab(wizardTab, "left");
}

export function closeWizard(owner: ViewOwner = ownerOf(useApp.getState(), FEATURE)): void {
  useApp.getState().closeTabsIn(owner, (c) => isView(c, "new"));
}

/** A removed dialogue's tabs go with its folder; the feature shows none, on the service it was removed from. */
export function forgetDialogue(id: string, connection: string): void {
  const app = useApp.getState();
  if (app.activeId !== connection) return;
  if (useDialogues.getState().selected === id) useDialogues.setState({ selected: null });
  if (app.scopes[connection]?.[FEATURE] === id) void app.setProject(FEATURE, null);
}

/** One action at a time on a dialogue, whether from its buttons or the command palette. */
export const dialogueKey = (id: string, connection?: string) => busyKey("dialogue", id, connection);

/** Of the service shown: `polled` may still be the one just left. */
const shownClient = () => activeClient(useApp.getState()).plugin(PLUGIN_ID);

export async function stopDialogue(id: string, client: PluginClient = shownClient()): Promise<void> {
  await once(dialogueKey(id), async () => {
    await useApp.getState().act(() => client.post(`${dialoguePath(id)}/stop`));
    await refreshDialogues(client);
  });
}

export const removeWords = (running: boolean) =>
  `Remove this dialogue and everything in it: the brief, both transcripts, the log and every artifact.${running ? " Both agents are stopped first." : ""} This can't be undone.`;

/** Remove a dialogue, which its owner has confirmed. */
export async function removeDialogue(id: string, client: PluginClient = shownClient()): Promise<void> {
  await once(dialogueKey(id), async () => {
    const connection = useApp.getState().activeId;
    const done = await useApp.getState().act(() => client.delete(dialoguePath(id)));
    if (done !== undefined) forgetDialogue(id, connection);
    await refreshDialogues(client);
  });
}

/** The dialogue the right panel is about: the focused tab's, or else the one shown. */
export function useCurrentDialogue(): string | null {
  const focused = useApp((s) => dialogueOf(focusedTab(layoutOf(s, FEATURE))?.content));
  const shown = useApp((s) => s.scopes[s.activeId]?.[FEATURE] ?? null);
  return focused ?? shown;
}
