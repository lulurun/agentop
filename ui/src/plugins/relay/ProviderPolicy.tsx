import { useEffect, useState } from "react";
import { ApiError } from "../../api/client";
import { SelectField } from "../../components/Select";
import type { PluginContext } from "../types";

type Role = "preferred" | "fallback" | "excluded" | "unlisted";
export interface ProviderRow {
  tool: string;
  role: Role;
  available: boolean;
  /** Why it can't be used now, in words. */
  detail: string | null;
  used_by: string[];
}
export interface PolicyReport {
  configured: boolean;
  problem: string | null;
  token: string;
  providers: ProviderRow[];
  warnings: string[];
  excluded_open?: string[];
}
type Draft = Pick<ProviderRow, "tool" | "role">[];

const LABELS: Record<Role, string> = { preferred: "Preferred", fallback: "Fallback", excluded: "Excluded", unlisted: "No preference" };
const OPTIONS = (Object.keys(LABELS) as Role[]).map((value) => ({ value, label: LABELS[value] }));

/** The three lists the service takes, each in the order shown. */
export function listsOf(draft: Draft) {
  const named = (role: Role) => draft.filter((row) => row.role === role).map((row) => row.tool);
  return { prefer: named("preferred"), fallback: named("fallback"), exclude: named("excluded") };
}

export function moveUp(draft: Draft, index: number): Draft {
  const next = [...draft];
  next.splice(index - 1, 0, ...next.splice(index, 1));
  return next;
}

function explain(error: unknown): string {
  // An unknown route, not Relay's own "No such project".
  if (error instanceof ApiError && error.status === 404 && error.message === "Not Found") {
    return "This service is too old for provider preferences. Update agentop on it.";
  }
  return error instanceof Error ? error.message : String(error);
}

/** Which agent tools the project prefers, falls back to and excludes. `token` names the saved policy; none means there is none. */
export function ProviderPolicy({ plugin, project, token }: { plugin: PluginContext; project: string; token?: string }) {
  const path = `/projects/${encodeURIComponent(project)}/providers`;
  const [report, setReport] = useState<PolicyReport | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!token) return setReport(null);
    const controller = new AbortController();
    plugin.client.get<PolicyReport>(path, { signal: controller.signal }).then(
      (found) => { if (!controller.signal.aborted) { setReport(found); setError(""); } },
      (err: unknown) => { if (!controller.signal.aborted) setError(explain(err)); },
    );
    return () => controller.abort();
  }, [plugin, path, token]);

  async function run(work: () => Promise<PolicyReport>, done: (found: PolicyReport) => void) {
    setBusy(true);
    setError("");
    try {
      const found = await work();
      setReport(found);
      done(found);
    } catch (err) {
      setError(explain(err));
    }
    setBusy(false);
  }
  const edit = () => run(() => plugin.client.get<PolicyReport>(path),
    (found) => setDraft(found.providers.map(({ tool, role }) => ({ tool, role }))));
  const save = () => run(() => plugin.client.post<PolicyReport>(path, { ...listsOf(draft!), token: report!.token }), () => setDraft(null));
  const remove = () => run(() => plugin.client.delete<PolicyReport>(`${path}?token=${encodeURIComponent(report!.token)}`), () => setDraft(null));

  const rowOf = (tool: string) => report?.providers.find((row) => row.tool === tool);
  const set = !!report && (report.configured || !!report.problem);
  return (
    <div className="provider-policy" role="group" aria-label="Provider preferences" aria-busy={busy}>
      <h4>Providers</h4>
      {error && <p className="form-error" role="alert">{error}</p>}
      {report?.problem && <p className="form-error" role="alert">No agent starts in this project: its provider preferences can't be read. {report.problem}</p>}
      {report?.warnings.map((warning) => <p key={warning} className="form-error" role="alert">{warning}</p>)}
      {draft ? <>
        <p className="field-hint">Fox and Paxton hire on the first preferred tool that can run, then the first fallback. An excluded tool is never used. Order counts from the top.</p>
        {draft.map(({ tool, role }, index) => {
          const row = rowOf(tool);
          const notes = [
            ...(row && !row.available && row.role !== "excluded" && row.detail ? [`Can't be used now: ${row.detail}.`] : []),
            ...(row?.used_by.length ? [`${row.used_by.join(" and ")} ${row.used_by.length > 1 ? "run" : "runs"} on it, so it can't be excluded.`] : []),
          ];
          return (
            <div key={tool} className="provider-row">
              <SelectField className="field" label={tool} value={role} disabled={busy} options={OPTIONS}
                onChange={(value) => setDraft(draft.map((r) => (r.tool === tool ? { ...r, role: value as Role } : r)))} />
              <button type="button" disabled={busy || index === 0} aria-label={`Move ${tool} up`} title="Move up" onClick={() => setDraft(moveUp(draft, index))}>↑</button>
              {notes.map((note) => <p key={note} className="field-hint">{note}</p>)}
            </div>
          );
        })}
        <div className="provider-actions">
          <button type="button" className="primary" disabled={busy} onClick={() => void save()}>{busy ? "Saving…" : "Save"}</button>
          <button type="button" disabled={busy} onClick={() => { setDraft(null); setError(""); }}>Cancel</button>
          {set && <button type="button" disabled={busy} onClick={() => void remove()}>Remove preferences</button>}
        </div>
      </> : <>
        {set && !report.problem && <ul>{report.providers.map((row) => (
          <li key={row.tool}>{row.tool}: {LABELS[row.role]}{!row.available && row.role !== "excluded" && row.detail ? ` (can't be used now: ${row.detail})` : ""}</li>
        ))}</ul>}
        {!!report?.excluded_open?.length && <p>Still open on an excluded tool: {report.excluded_open.join(", ")}. They are not stopped.</p>}
        {!token && !set && !error && <p>No preferences: Relay chooses among every installed tool.</p>}
        <button type="button" disabled={busy} onClick={() => void edit()}>{busy ? "Loading…" : "Edit provider preferences"}</button>
      </>}
    </div>
  );
}
