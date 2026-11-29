import { useEffect, useState } from "react";
import { FileRow } from "../../components/FilesSection";
import type { PluginContext, UiPlugin } from "../types";
import { groups, repoLabels, STATE_LABELS, summary, type Changes, type Repo } from "./state";

const REFRESH_MS = 10_000;

function message(failure: unknown): string {
  return failure instanceof Error ? failure.message : String(failure);
}

function RepoGroup({ sessionId, repo, label, root, open, onToggle }: { sessionId: string; repo: Repo; label: string; root: string; open: boolean; onToggle: () => void }) {
  const position = [repo.branch ?? "Detached HEAD", repo.ahead && `${repo.ahead} ahead`, repo.behind && `${repo.behind} behind`].filter(Boolean).join(", ");
  const where = repo.path ? `${root}/${repo.path}` : root;
  return (
    <li className="changes-repo">
      <button type="button" className="file-row" aria-expanded={open} title={where} onClick={onToggle}>
        <span className="file-glyph" aria-hidden="true">{open ? "−" : "+"}</span>
        <span className="changes-repo-name">{label}</span>
        <span className="file-size">{repo.error ? "!" : repo.total}</span>
      </button>
      {open && (
        <div className="changes-repo-body">
          {repo.error ? (
            <p className="file-note">Git couldn't read it: {repo.error}</p>
          ) : (
            <>
              <p className="file-note">{position}</p>
              {groups(sessionId, repo).map((group) => (
                <div key={group.stage} className="changes-stage">
                  <p className="changes-stage-title">
                    {group.label} <span>{group.entries.length}</span>
                  </p>
                  <ul>
                    {group.entries.map((entry) => (
                      <li key={entry.path}>
                        <FileRow absolute={`${root}/${entry.path}`} file={entry.ref}>
                          <span className="file-state" data-state={entry.state === "N" ? "?" : entry.state} title={STATE_LABELS[entry.state]}>
                            {entry.state}
                          </span>
                          <span>
                            {entry.file.path}
                            {group.stage === "staged" && entry.file.old_path && <span className="changes-from"> from {entry.file.old_path}</span>}
                          </span>
                        </FileRow>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
              {repo.truncated && <p className="file-note">Showing the first {repo.files.length} of {repo.total} files.</p>}
            </>
          )}
        </div>
      )}
    </li>
  );
}

/** The repositories in the session's directory, and two folders down, that have uncommitted changes. */
function ChangesPanel({ sessionId, session, reload, plugin }: { sessionId: string; session?: { cwd: string | null }; reload: number; plugin: PluginContext }) {
  const [changes, setChanges] = useState<Changes | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Folded or unfolded by hand, by repository path; the rest follow the default.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});

  useEffect(() => {
    let cancelled = false;
    const load = () => {
      if (document.visibilityState === "hidden") return;
      const query = new URLSearchParams({ session: sessionId });
      plugin.client.get<Changes>(`/changes?${query}`).then(
        (result) => {
          if (cancelled) return;
          setChanges(result);
          setError(null);
        },
        (failure: unknown) => !cancelled && setError(message(failure)),
      );
    };
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [plugin.client, sessionId, reload]);

  if (session && !session.cwd) return <p className="file-note">This session has no directory.</p>;
  if (error) return <p className="file-note">{error}</p>;
  if (!changes) return null;
  const labels = repoLabels(changes.repos);
  // One repository opens by itself; with more, the list is the overview.
  const openByDefault = changes.repos.length === 1;
  return (
    <>
      <p className="file-note">{summary(changes)}</p>
      {changes.repos.length > 0 && (
        <ul className="file-list changes-list">
          {changes.repos.map((repo) => (
            <RepoGroup
              key={repo.path}
              sessionId={sessionId}
              repo={repo}
              label={labels.get(repo.path) ?? repo.name}
              root={changes.root}
              open={toggled[repo.path] ?? openByDefault}
              onToggle={() => setToggled((t) => ({ ...t, [repo.path]: !(t[repo.path] ?? openByDefault) }))}
            />
          ))}
        </ul>
      )}
      {changes.unreadable > 0 && <p className="file-note">{changes.unreadable === 1 ? "A folder" : `${changes.unreadable} folders`} couldn't be read.</p>}
      {changes.truncated && <p className="file-note">Stopped looking at the first {changes.repos.length + changes.clean} repositories or 2000 folders.</p>}
    </>
  );
}

export const plugin: UiPlugin = {
  rightPanel: ChangesPanel,
};
