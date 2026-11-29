/** The Changes plugin's data, and how a repository and its files are shown. Pure, so it is tested on its own. */
import type { DiffStage, FileRef } from "../../tabs";

export interface ChangedFile {
  path: string;
  old_path: string | null;
  staged: string | null;
  unstaged: string | null;
  untracked: boolean;
  conflict: boolean;
}

export interface Repo {
  /** Relative to the session's directory; "" for the directory itself. */
  path: string;
  name: string;
  branch: string | null;
  ahead: number;
  behind: number;
  files: ChangedFile[];
  total: number;
  truncated: boolean;
  error: string | null;
}

export interface Changes {
  root: string;
  repos: Repo[];
  clean: number;
  unreadable: number;
  truncated: boolean;
}

export interface Entry {
  file: ChangedFile;
  /** The state letter shown: M, A, D, R, U, or N for a new file. */
  state: string;
  /** The diff tab it opens, or null for what can't be diffed (a folder git doesn't look into, as a nested repository). */
  ref: FileRef | null;
  /** From the session's directory, for copying. */
  path: string;
}

export interface Group {
  stage: DiffStage | "conflict";
  label: string;
  entries: Entry[];
}

const STAGE_LABELS: Record<Group["stage"], string> = {
  conflict: "Conflicts",
  staged: "Staged",
  unstaged: "Unstaged",
  untracked: "Untracked",
};

export const STATE_LABELS: Record<string, string> = {
  M: "Modified",
  A: "Added",
  D: "Deleted",
  R: "Renamed",
  C: "Copied",
  T: "Type changed",
  U: "Conflict",
  N: "New file",
};

/** Each repository's label: its name, or its path where two share a name. */
export function repoLabels(repos: Repo[]): Map<string, string> {
  const count = new Map<string, number>();
  for (const repo of repos) count.set(repo.name, (count.get(repo.name) ?? 0) + 1);
  return new Map(repos.map((repo) => [repo.path, (count.get(repo.name) ?? 0) > 1 && repo.path ? repo.path : repo.name]));
}

const join = (repo: string, path: string) => (repo ? `${repo}/${path}` : path);

/** A repository's files by stage, conflicts first. A file staged and changed again since is in both. */
export function groups(sessionId: string, repo: Repo): Group[] {
  const by: Record<Group["stage"], Entry[]> = { conflict: [], staged: [], unstaged: [], untracked: [] };
  for (const file of repo.files) {
    const path = join(repo.path, file.path);
    const ref = (stage: DiffStage): FileRef | null =>
      file.path.endsWith("/")
        ? null
        : {
            sessionId,
            source: "workdir",
            path,
            view: "diff",
            repo: repo.path,
            stage,
            ...(file.old_path && stage === "staged" ? { oldPath: join(repo.path, file.old_path) } : {}),
          };
    if (file.conflict) by.conflict.push({ file, state: "U", ref: ref("unstaged"), path });
    else if (file.untracked) by.untracked.push({ file, state: "N", ref: ref("untracked"), path });
    else {
      if (file.staged) by.staged.push({ file, state: file.staged, ref: ref("staged"), path });
      if (file.unstaged) by.unstaged.push({ file, state: file.unstaged, ref: ref("unstaged"), path });
    }
  }
  return (Object.keys(by) as Group["stage"][])
    .filter((stage) => by[stage].length > 0)
    .map((stage) => ({ stage, label: STAGE_LABELS[stage], entries: by[stage] }));
}

/** The line above the list: what was found, or why nothing is listed. */
export function summary(changes: Changes): string {
  const dirty = changes.repos.length;
  const clean = changes.clean;
  if (dirty === 0 && clean === 0) return "No git repositories here or two folders down.";
  const plural = (n: number) => (n === 1 ? "repository" : "repositories");
  if (dirty === 0) return `No uncommitted changes in ${clean === 1 ? "the" : `${clean}`} ${plural(clean)} here.`;
  return clean > 0 ? `${dirty} ${plural(dirty)} with changes, ${clean} clean.` : `${dirty} ${plural(dirty)} with changes.`;
}
