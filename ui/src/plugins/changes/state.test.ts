import { describe, expect, it } from "vitest";
import { groups, repoLabels, summary, type ChangedFile, type Changes, type Repo } from "./state";

function file(path: string, fields: Partial<ChangedFile> = {}): ChangedFile {
  return { path, old_path: null, staged: null, unstaged: null, untracked: false, conflict: false, ...fields };
}

function repo(path: string, name: string, files: ChangedFile[] = [file("a.txt", { unstaged: "M" })]): Repo {
  return { path, name, branch: "main", ahead: 0, behind: 0, files, total: files.length, truncated: false, error: null };
}

const changes = (repos: Repo[], clean = 0): Changes => ({ root: "/p", repos, clean, unreadable: 0, truncated: false });

describe("repoLabels", () => {
  it("is the name, or the path where two share a name", () => {
    const labels = repoLabels([repo("code/app", "app"), repo("other/app", "app"), repo("code/lib", "lib"), repo("", "here")]);
    expect([...labels.values()]).toEqual(["code/app", "other/app", "lib", "here"]);
  });
});

describe("groups", () => {
  const files = [
    file("both.txt", { staged: "M", unstaged: "M" }),
    file("new.txt", { staged: "R", old_path: "old.txt" }),
    file("gone.txt", { unstaged: "D" }),
    file("fresh.txt", { untracked: true }),
    file("nested/", { untracked: true }),
    file("fight.txt", { conflict: true }),
  ];

  it("puts conflicts first, and a file staged and changed again in both", () => {
    const shown = groups("s", repo("code/app", "app", files)).map((g) => [g.label, g.entries.map((e) => `${e.state} ${e.file.path}`)]);
    expect(shown).toEqual([
      ["Conflicts", ["U fight.txt"]],
      ["Staged", ["M both.txt", "R new.txt"]],
      ["Unstaged", ["M both.txt", "D gone.txt"]],
      ["Untracked", ["N fresh.txt", "N nested/"]],
    ]);
  });

  it("opens each as its stage's diff, in its own repository, from the session's directory", () => {
    const [, staged, unstaged, untracked] = groups("s", repo("code/app", "app", files));
    expect(staged.entries[1].ref).toEqual({
      sessionId: "s",
      source: "workdir",
      path: "code/app/new.txt",
      view: "diff",
      repo: "code/app",
      stage: "staged",
      oldPath: "code/app/old.txt",
    });
    expect(unstaged.entries[1].ref).toMatchObject({ path: "code/app/gone.txt", stage: "unstaged" });
    expect(untracked.entries[0].ref).toMatchObject({ path: "code/app/fresh.txt", stage: "untracked" });
    // A folder git doesn't look into, as a nested repository, has no diff.
    expect(untracked.entries[1].ref).toBeNull();
  });

  it("for the directory itself, uses paths as they are", () => {
    const [group] = groups("s", repo("", "here"));
    expect(group.entries[0].ref).toMatchObject({ path: "a.txt", repo: "" });
  });
});

describe("summary", () => {
  it("says what was found, or that nothing was", () => {
    expect(summary(changes([]))).toBe("No git repositories here or two folders down.");
    expect(summary(changes([], 1))).toBe("No uncommitted changes in the repository here.");
    expect(summary(changes([], 3))).toBe("No uncommitted changes in 3 repositories here.");
    expect(summary(changes([repo("a", "a")]))).toBe("1 repository with changes.");
    expect(summary(changes([repo("a", "a"), repo("b", "b")], 2))).toBe("2 repositories with changes, 2 clean.");
  });
});
