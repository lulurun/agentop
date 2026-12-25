import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { DetailsPanel } from "../../components/DetailsPanel";
import { Section } from "../../components/Section";
import { SessionSections } from "../../components/Sidebar";
import { useApp } from "../../store";
import type { PluginContext, UiPlugin } from "../types";
import { ActivityList } from "./Activity";
import { openActivity } from "./activity";
import { HealthList } from "./Health";
import { NewProject } from "./NewProject";
import { Overview } from "./OverviewPage";
import { openOverview, useOverview } from "./overview";
import { palette } from "./palette";
import { ProgressViewer } from "./ProgressViewer";
import { ProviderPolicy } from "./ProviderPolicy";
import {
  FEATURE, listing, openCreator, openProject, paxtonOf, PLUGIN_ID, pollEvery, readStatus, registerSessions, ROLE,
} from "./state";

export { openProject } from "./state";

function useProjects(plugin: PluginContext) {
  const service = useApp((s) => s.activeId);
  const projects = useSyncExternalStore(listing.subscribe, () => listing.snapshot(service));
  const chosen = useApp((s) => s.scopes[s.activeId]?.[FEATURE]);
  const setProject = useApp((s) => s.setProject);

  useEffect(() => listing.watch(plugin, service), [plugin, service]);

  // A project closed meanwhile is no longer shown, nor its tabs.
  const gone = !!projects && !!chosen && !projects.some((p) => p.name === chosen);
  useEffect(() => {
    if (gone) void setProject(FEATURE, null);
  }, [gone, setProject]);

  /** Show a project as it was left, its areas shown; asked for, with its Paxton tab active. */
  const open = useCallback((name: string, paxton = false) => openProject(service, name, paxton), [service]);

  const known = projects?.some((p) => p.name === chosen) ? chosen : undefined;
  return { projects, chosen: known, open };
}

function CreateButton() {
  return (
    <div className="sidebar-actions">
      <button type="button" className="primary sidebar-wide" title="Make a new Relay project" onClick={() => void openCreator()}>
        New project
      </button>
    </div>
  );
}

function OverviewButton() {
  const away = useOverview((s) => s.origin !== null);
  return (
    <div className="sidebar-actions">
      <button type="button" className="sidebar-wide" title="Every connected service's Relay projects, what needs you first" onClick={() => void openOverview()}>
        {away ? "← Back to overview" : "Overview"}
      </button>
    </div>
  );
}

function Left({ plugin }: { plugin: PluginContext }) {
  const { projects, chosen, open } = useProjects(plugin);
  const service = useApp((s) => s.activeId);

  // Paxton takes a closed project off the list; this notices.
  useEffect(() => pollEvery(() => listing.poll(plugin, service)), [plugin, service]);

  return (
    <>
      <Section id={`${PLUGIN_ID}:projects`} title="Relay" extra={projects && <span className="session-count">{projects.length}</span>}>
        <CreateButton />
        <OverviewButton />
        <nav className="session-list" aria-label="Relay">
          {projects?.map((p) => (
            <div key={p.name} className="project-row" aria-current={p.name === chosen ? "true" : undefined}>
              <button type="button" className="project-pick" title={p.folder} onClick={() => void open(p.name)}>
                {p.name}
              </button>
            </div>
          ))}
          {projects && projects.length === 0 && <p className="session-empty">No projects yet.</p>}
        </nav>
      </Section>
      {chosen && (
        <div className="sidebar-actions">
          <button type="button" className="sidebar-wide" title={`What was decided and what happened in ${chosen}, and why`} onClick={() => openActivity(service, chosen)}>
            Activity
          </button>
        </div>
      )}
      {chosen && <SessionSections project={chosen} />}
    </>
  );
}

/** With a project chosen its fixed tabs are always there, so this shows only with none. */
function Background({ plugin }: { plugin: PluginContext }) {
  const { projects } = useProjects(plugin);
  return (
    <div className="placard">
      <h2>{projects?.length ? "Pick a project, or make a new one" : "Make your first Relay project"}</h2>
      <p>You plan the work with {ROLE}; once you approve a plan, Fox carries it out through Worker sessions and checks each result.</p>
      <div className="placard-actions">
        <button type="button" className="primary" onClick={() => void openCreator()}>
          New project
        </button>
        <button type="button" onClick={() => void openOverview()}>Overview</button>
      </div>
    </div>
  );
}

/** The Paxton tab while its project has no Paxton session: the tab shows its terminal once there is one. */
function NoPaxton({ viewKey }: { plugin: PluginContext; viewKey?: string }) {
  const loaded = useApp((s) => s.sessionsLoaded);
  const linked = useApp((s) => s.link.state === "connected");
  if (!loaded) {
    return (
      <div className="placard" role="status">
        <h2>Connecting to {ROLE} of {viewKey}</h2>
      </div>
    );
  }
  return (
    <div className="placard" role="status">
      <h2>No {ROLE} is running in {viewKey}</h2>
      <p>
        {linked ? "Browsing never starts one. " : "The service is reconnecting. "}
        Its terminal shows here as soon as the owner creates or reopens the project.
      </p>
    </div>
  );
}

function RelayStatus({ plugin, project }: { plugin: PluginContext; project: string }) {
  const service = useApp((s) => s.activeId);
  const [status, setStatus] = useState<Awaited<ReturnType<typeof readStatus>> | null>(null);
  const [error, setError] = useState("");
  useEffect(() => pollEvery(
    (signal) => readStatus(plugin, service, project, signal),
    (found) => { setStatus(found); setError(""); },
    (err) => setError(err instanceof Error ? err.message : String(err)),
  ), [plugin, service, project]);
  return <Section id="relay:status" title="Relay">
    {error && <p className="form-error" role="alert">{error}</p>}
    {status && <>
      <p>Run: {status.run_state} · Open questions: {status.open_questions}</p>
      {Object.entries(status.roles).map(([role, pair]) => <p key={role}>{role === "paxton" ? "Paxton" : "Fox"}: {pair.tool} · {pair.effective_model}</p>)}
      <ProviderPolicy plugin={plugin} project={project} token={status.provider_policy} />
      {status.health && <HealthList health={status.health} />}
    </>}
  </Section>;
}

function Right({ plugin }: { plugin: PluginContext }) {
  const { chosen } = useProjects(plugin);
  const service = useApp((s) => s.activeId);
  return <><DetailsPanel />{chosen && <RelayStatus key={`${service}/${chosen}`} plugin={plugin} project={chosen} />}</>;
}

export const plugin: UiPlugin = {
  registerSessions,
  palette,
  feature: {
    label: "Relay",
    views: {
      new: { label: "New project", Component: NewProject, saved: {} },
      overview: { label: "Overview", Component: Overview, saved: {} },
      paxton: {
        label: ROLE,
        tabLabel: (project) => `${ROLE}: ${project}`,
        saved: { project: (project) => project },
        Component: NoPaxton,
        session: paxtonOf,
      },
      progress: {
        label: "Progress Viewer",
        tabLabel: (project) => `Progress: ${project}`,
        saved: { project: (project) => project },
        Component: ({ plugin, viewKey }) => viewKey ? <ProgressViewer plugin={plugin} project={viewKey} /> : null,
      },
      activity: {
        label: "Activity",
        tabLabel: (project) => `Activity: ${project}`,
        saved: { project: (project) => project },
        Component: ({ plugin, viewKey }) => viewKey ? <ActivityList key={viewKey} plugin={plugin} project={viewKey} /> : null,
      },
    },
    projects: true,
    fixed: { left: "paxton", right: "progress" },
    left: Left,
    right: Right,
    background: Background,
  },
};
