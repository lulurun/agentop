import { useEffect, useState } from "react";
import { isShown, useApp, type ViewOwner } from "../../store";
import type { PluginContext } from "../types";
import { FEATURE, isCreator, listing, openProject, updateDraft, type Project } from "./state";

export function ClosedProjects({ plugin, busy }: { plugin: PluginContext; busy: boolean }) {
  const service = useApp((s) => s.activeId);
  const [result, setResult] = useState<{ service: string; projects?: Project[]; error?: string } | null>(null);
  const [opening, setOpening] = useState<{ service: string; name: string } | null>(null);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let live = true;
    const controller = new AbortController();
    setResult(null);
    void plugin.client.get<Project[]>("/projects/closed", { signal: controller.signal }).then(
      (projects) => live && setResult({ service, projects }),
      (error: unknown) => live && setResult({ service, error: error instanceof Error ? error.message : String(error) }),
    );
    return () => { live = false; controller.abort(); };
  }, [plugin, service, refresh]);

  async function reopen(project: Project) {
    const name = project.name;
    if (busy) return;
    const owner: ViewOwner = { connection: service, feature: FEATURE };
    setOpening({ service, name });
    updateDraft(service, { busy: true, reopening: name, error: "" });
    try {
      await plugin.client.post(`/projects/${encodeURIComponent(name)}/reopen`);
    } catch (error) {
      updateDraft(service, { busy: false, reopening: "", error: error instanceof Error ? error.message : String(error) });
      setOpening(null);
      return;
    }
    updateDraft(service, { busy: false, reopening: "", error: "" });
    setOpening(null);
    setRefresh((value) => value + 1);
    await listing.load(plugin, service).catch(() => undefined);
    useApp.getState().closeTabsIn(owner, isCreator);
    if (isShown(useApp.getState(), owner)) await openProject(service, name, true);
  }

  const current = result?.service === service ? result : null;
  return <section className="closed-projects" aria-label="Closed projects">
    <h2>Closed projects</h2>
    <p className="view-row-meta">Reopen a project to continue with its saved files and history.</p>
    {!current && <p className="view-row-meta" role="status">Loading closed projects…</p>}
    {current?.error && <div role="alert"><p className="form-error">Couldn't list closed projects: {current.error}</p><button type="button" onClick={() => setRefresh((value) => value + 1)}>Retry</button></div>}
    {current?.projects?.length === 0 && <p className="view-row-meta">No closed projects.</p>}
    {current?.projects?.map((project) => <div className="view-row" key={project.name}>
      <div className="view-row-main"><div className="view-row-title">{project.name}</div><p className="view-row-meta">{project.folder}</p></div>
      <button type="button" aria-label={`Reopen ${project.name}`} disabled={busy} onClick={() => void reopen(project)}>
        {opening?.service === service && opening.name === project.name ? "Reopening…" : "Reopen"}
      </button>
    </div>)}
  </section>;
}
