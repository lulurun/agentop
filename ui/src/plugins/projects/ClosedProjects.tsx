import { useEffect, useState } from "react";
import { isShown, useApp, type ViewOwner } from "../../store";
import type { PluginContext } from "../types";
import type { Project, projectState } from "./state";

type ProjectsState = ReturnType<typeof projectState>;

export type MigrationSelections = Record<"paxton" | "fox", { tool: string; model: string | null }>;

export function ClosedProjects({ plugin, state, busy, migration }: {
  plugin: PluginContext;
  state: ProjectsState;
  busy: boolean;
  migration?: MigrationSelections;
}) {
  const service = useApp((s) => s.activeId);
  const [result, setResult] = useState<{ service: string; projects?: Project[]; error?: string } | null>(null);
  const [opening, setOpening] = useState<{ service: string; name: string } | null>(null);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let live = true;
    setResult(null);
    void plugin.client.get<Project[]>("/projects/closed").then(
      (projects) => live && setResult({ service, projects }),
      (error: unknown) => live && setResult({ service, error: error instanceof Error ? error.message : String(error) }),
    );
    return () => { live = false; };
  }, [plugin, service, refresh]);

  const isLegacy = (project: Project) => state.FEATURE === "plugin:project-relay" && project.owner === "projects";

  async function reopen(project: Project) {
    const name = project.name;
    const convert = isLegacy(project);
    if (busy || (convert && !migration)) return;
    const owner: ViewOwner = { connection: service, feature: state.FEATURE };
    setOpening({ service, name });
    state.updateDraft(service, { busy: true, reopening: name, error: "" });
    try {
      const path = `/projects/${encodeURIComponent(name)}`;
      if (convert) await plugin.client.post(`${path}/migrate`, migration);
      else await plugin.client.post(`${path}/reopen`);
    } catch (error) {
      state.updateDraft(service, { busy: false, reopening: "", error: error instanceof Error ? error.message : String(error) });
      setOpening(null);
      return;
    }
    state.updateDraft(service, { busy: false, reopening: "", error: "" });
    setOpening(null);
    setRefresh((value) => value + 1);
    await state.listing.load(plugin, service).catch(() => undefined);
    useApp.getState().closeTabsIn(owner, state.isCreator);
    if (isShown(useApp.getState(), owner)) await state.openProject(service, name, true);
  }

  const current = result?.service === service ? result : null;
  return <section className="closed-projects" aria-label="Closed projects">
    <h2>Closed projects</h2>
    <p className="view-row-meta">Reopen a project to continue with its saved files and history.</p>
    {state.FEATURE === "plugin:project-relay" && <p className="view-row-meta">Legacy Projects can be converted using the Paxton and Fox selections above.</p>}
    {!current && <p className="view-row-meta" role="status">Loading closed projects…</p>}
    {current?.error && <div role="alert"><p className="form-error">Couldn't list closed projects: {current.error}</p><button type="button" onClick={() => setRefresh((value) => value + 1)}>Retry</button></div>}
    {current?.projects?.length === 0 && <p className="view-row-meta">No closed projects.</p>}
    {current?.projects?.map((project) => <div className="view-row" key={project.name}>
      <div className="view-row-main"><div className="view-row-title">{project.name}</div>{isLegacy(project) && <p className="view-row-meta">Legacy Projects</p>}<p className="view-row-meta">{project.folder}</p></div>
      <button type="button" aria-label={`${isLegacy(project) ? "Convert and reopen" : "Reopen"} ${project.name}`} disabled={busy || (isLegacy(project) && !migration)} onClick={() => void reopen(project)}>
        {opening?.service === service && opening.name === project.name ? "Reopening…" : isLegacy(project) ? "Convert and reopen" : "Reopen"}
      </button>
    </div>)}
  </section>;
}
