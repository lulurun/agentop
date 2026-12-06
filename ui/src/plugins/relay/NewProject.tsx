import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { create } from "zustand";
import { isShown, useActiveClient, useApp, type ViewOwner } from "../../store";
import type { PluginContext } from "../types";
import { ClosedProjects } from "../projects/ClosedProjects";
import { state } from "./state";

const { EMPTY_DRAFT, FEATURE, isCreator, listing, NAME_PATTERN, openProject, preferredTool, updateDraft, useDrafts } = state;
type Selection = { tool: string; model: string };
type Roles = Record<"paxton" | "fox", Selection>;
export type Agent = { tool: string; installed: boolean; models: { id: string | null; label: string }[] };
const emptyRoles: Roles = { paxton: { tool: "", model: "" }, fox: { tool: "", model: "" } };
const useRoles = create<{ drafts: Record<string, Roles> }>(() => ({ drafts: {} }));

/** A role's pick against the installed catalogue: a tool no longer listed, or a model its tool doesn't offer, falls back. */
export function resolveSelection(stored: Selection, agents: Agent[] | undefined): Selection {
  if (!agents) return stored;
  const tool = agents.some((a) => a.tool === stored.tool) ? stored.tool : preferredTool(agents.map((a) => a.tool));
  const offered = tool === stored.tool && !!stored.model && !!agents.find((a) => a.tool === tool)?.models.some((m) => m.id === stored.model);
  return { tool, model: offered ? stored.model : "" };
}

export function NewProject({ plugin }: { plugin: PluginContext }) {
  const service = useApp((s) => s.activeId);
  const draft = useDrafts((s) => s.drafts[service]) ?? EMPTY_DRAFT;
  const roles = useRoles((s) => s.drafts[service]) ?? emptyRoles;
  const focus = useDrafts((s) => s.focusAsked);
  const [catalog, setCatalog] = useState<{ service: string; agents?: Agent[]; error?: string } | null>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const core = useActiveClient();
  useEffect(() => {
    let live = true;
    setCatalog(null);
    // The service's first model refresh since sign-in may still be running; its list is the one to show.
    void core.catalogueReady().then(() => plugin.client.get<Agent[]>("/agents")).then(
      (agents) => live && setCatalog({ service, agents: agents.filter((a) => a.installed) }),
      (error: unknown) => live && setCatalog({ service, error: error instanceof Error ? error.message : String(error) }),
    );
    return () => { live = false; };
  }, [core, plugin, service]);
  useEffect(() => { nameRef.current?.focus(); }, [focus, service]);
  const agents = catalog?.service === service ? catalog.agents : undefined;
  const selection = (role: keyof Roles): Selection => resolveSelection(roles[role], agents);
  const valid = (role: keyof Roles) => !!agents?.some((a) => a.tool === selection(role).tool);
  function change(role: keyof Roles, pair: Selection) {
    useRoles.setState((s) => ({ drafts: { ...s.drafts, [service]: { ...(s.drafts[service] ?? emptyRoles), [role]: pair } } }));
  }
  const pair = (role: keyof Roles) => ({ tool: selection(role).tool, model: selection(role).model || null });
  const wanted = draft.name.trim();
  const badName = !!wanted && !NAME_PATTERN.test(wanted);
  const ready = !draft.busy && !!wanted && !badName && valid("paxton") && valid("fox");
  async function submit(event?: FormEvent) {
    event?.preventDefault();
    if (!ready) return;
    const owner: ViewOwner = { connection: service, feature: FEATURE };
    updateDraft(service, { busy: true, error: "" });
    try {
      await plugin.client.post("/projects", { name: wanted, paxton: pair("paxton"), fox: pair("fox") });
    } catch (error) {
      updateDraft(service, { busy: false, error: error instanceof Error ? error.message : String(error) });
      return;
    }
    updateDraft(service, { name: "", busy: false, error: "" });
    await listing.load(plugin, service).catch(() => undefined);
    useApp.getState().closeTabsIn(owner, isCreator);
    if (isShown(useApp.getState(), owner)) await openProject(service, wanted, true);
  }
  function onKeyDown(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key === "Enter" && event.target instanceof HTMLSelectElement) {
      event.preventDefault();
      void submit();
    }
  }
  return (
    <section className="view project-creator" aria-label="New project">
      <form onSubmit={(event) => void submit(event)} onKeyDown={onKeyDown} aria-busy={draft.busy}>
        <h2>New project</h2>
        <p className="view-row-meta">Plan with Paxton. Fox starts execution when Paxton starts an approved run.</p>
        <label className="field">Name<input ref={nameRef} value={draft.name} disabled={draft.busy} maxLength={96} autoComplete="off" spellCheck={false} aria-invalid={badName || undefined} aria-describedby="relay-name-hint" onChange={(e) => updateDraft(service, { name: e.target.value, error: "" })} /></label>
        <p id="relay-name-hint" className={badName ? "form-error" : "field-hint"}>Lowercase letters, digits, '-' and '_', starting with a letter or digit.</p>
        {(["paxton", "fox"] as const).map((role) => {
          const pair = selection(role);
          const label = role === "paxton" ? "Paxton" : "Fox";
          const agent = agents?.find((a) => a.tool === pair.tool);
          return <div key={role}>
            <label className="field">{label} tool<select value={pair.tool} disabled={draft.busy || !agents?.length} onChange={(e) => change(role, { tool: e.target.value, model: "" })}>
              {!agents?.length && <option value="">{agents ? "No agent tool installed" : "Loading…"}</option>}
              {agents?.map((a) => <option key={a.tool} value={a.tool}>{a.tool}</option>)}
            </select></label>
            <label className="field">{label} model<select value={pair.model} disabled={draft.busy || !agent} onChange={(e) => change(role, { ...pair, model: e.target.value })}>
              <option value="">Configured default</option>
              {agent?.models.filter((m) => m.id).map((m) => <option key={m.id!} value={m.id!}>{m.label}</option>)}
            </select></label>
          </div>;
        })}
        {agents?.length === 0 && <p className="form-error" role="alert">No agent tool is installed on this service.</p>}
        {catalog?.service === service && catalog.error && <p className="form-error" role="alert">{catalog.error}</p>}
        {draft.error && <p className="form-error" role="alert">{draft.error}</p>}
        <div className="placard-actions"><button type="submit" className="primary" disabled={!ready}>{draft.busy ? (draft.reopening ? "Reopening…" : "Creating…") : "Create"}</button></div>
      </form>
      <ClosedProjects plugin={plugin} state={state} busy={draft.busy} migration={valid("paxton") && valid("fox") ? { paxton: pair("paxton"), fox: pair("fox") } : undefined} />
    </section>
  );
}
