import { useEffect, useState } from "react";
import { Section } from "../../components/Section";
import { useApp } from "../../store";
import { projectFeature } from "../projects";
import type { PluginContext } from "../types";
import { NewProject } from "./NewProject";
import { state } from "./state";

type Status = { run_state: string; inbox_unread: number; roles: Record<string, { tool: string; effective_model: string }> };

function RelayStatus({ plugin }: { plugin: PluginContext }) {
  const project = useApp((s) => s.scopes[s.activeId]?.[state.FEATURE]);
  const service = useApp((s) => s.activeId);
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    setStatus(null);
    setError("");
    async function load() {
      try {
        const found = await plugin.client.get<Status>(`/projects/${encodeURIComponent(project!)}/status`);
        if (live) { setStatus(found); setError(""); }
      } catch (err) {
        if (live) setError(err instanceof Error ? err.message : String(err));
      }
    }
    if (project) void load();
    const timer = setInterval(() => { if (project) void load(); }, 5000);
    return () => { live = false; clearInterval(timer); };
  }, [plugin, project, service]);
  return <Section id="relay:status" title="Project Relay">
    {error && <p className="form-error" role="alert">{error}</p>}
    {status && <>
      <p>Run: {status.run_state} · Unread inbox: {status.inbox_unread}</p>
      {Object.entries(status.roles).map(([role, pair]) => <p key={role}>{role === "paxton" ? "Paxton" : "Fox"}: {pair.tool} · {pair.effective_model}</p>)}
    </>}
  </Section>;
}

export const plugin = projectFeature(state, "Project Relay", "Paxton", NewProject, RelayStatus);
