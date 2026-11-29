"""Find the git repositories in a folder and two levels below it, and what each has not committed.

Nothing is followed out of the folder: links are never entered, and git runs only where a repository starts.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agentop import files

MAX_DEPTH = 2
MAX_DIRS = 2000
MAX_REPOS = 50
MAX_FILES = 500
# Folders that hold installed packages or build output, never a repository worth listing, and can be huge.
SKIP = frozenset({"node_modules", "__pycache__", "site-packages", "venv", "bower_components"})


def find(root: str) -> tuple[Path, list[str], int, bool]:
    """(real root, repository folders relative to it, folders that couldn't be read, whether the walk stopped early).

    The root counts when it is anywhere inside a work tree; a folder below it counts when it holds `.git`.
    Hidden folders (`.git`, `.venv`, `.project`) and SKIP are not entered.
    """
    real_root = Path(os.path.realpath(root))
    if not real_root.is_dir():
        raise FileNotFoundError(root)
    found: list[str] = []
    top = files._git(real_root, "rev-parse", "--is-inside-work-tree")
    if top is not None and top.returncode == 0 and top.stdout.startswith("true"):
        found.append("")
    unreadable = 0
    seen = 0
    stopped = False
    level = [real_root]
    for depth in range(1, MAX_DEPTH + 1):
        below: list[Path] = []
        for folder in level:
            try:
                with os.scandir(folder) as it:
                    entries = sorted(
                        (e for e in it if not e.name.startswith(".") and e.name not in SKIP and e.is_dir(follow_symlinks=False)),
                        key=lambda e: e.name.lower(),
                    )
            except OSError:
                if folder == real_root:
                    raise
                unreadable += 1
                continue
            for entry in entries:
                seen += 1
                if seen > MAX_DIRS or len(found) >= MAX_REPOS:
                    stopped = True
                    break
                path = Path(entry.path)
                if os.path.lexists(path / ".git"):
                    found.append(str(path.relative_to(real_root)))
                if depth < MAX_DEPTH:
                    below.append(path)
            if stopped:
                break
        if stopped:
            break
        level = below
    return real_root, found, unreadable, stopped


def parse_status(output: str) -> dict:
    """Parse `git status --porcelain=v2 --branch -z` into branch and files, each with its staged and unstaged state."""
    branch = None
    ahead = behind = 0
    rows = []
    records = iter(output.split("\0"))
    for record in records:
        if record.startswith("# branch.head "):
            branch = record.removeprefix("# branch.head ")
        elif record.startswith("# branch.ab "):
            parts = record.split()
            ahead, behind = int(parts[2]), -int(parts[3])
        elif record[:2] in ("1 ", "2 "):
            xy = record[2:4]
            path = record.split(" ", 8 if record[0] == "1" else 9)[-1]
            old = next(records, None) if record[0] == "2" else None
            rows.append(_row(path, xy, old=old))
        elif record[:2] == "u ":
            rows.append({**_row(record.split(" ", 10)[10], ".."), "conflict": True})
        elif record[:2] == "? ":
            rows.append({**_row(record[2:], ".."), "untracked": True})
    return {"branch": None if branch == "(detached)" else branch, "ahead": ahead, "behind": behind, "files": rows}


def _row(path: str, xy: str, old: str | None = None) -> dict:
    return {
        "path": path,
        "old_path": old,
        "staged": None if xy[0] == "." else xy[0],
        "unstaged": None if xy[1] == "." else xy[1],
        "untracked": False,
        "conflict": False,
    }


def status(real_root: Path, repo: str) -> dict:
    """One repository's changes, paths relative to `repo`. For the root inside a larger work tree, only what is under it."""
    folder = real_root / repo
    name = folder.name or str(folder)
    args = ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"]
    prefix = ""
    if not repo:
        shown = files._git(folder, "rev-parse", "--show-prefix", "--show-toplevel")
        if shown is not None and shown.returncode == 0:
            lines = shown.stdout.splitlines()
            prefix, name = (lines[0], Path(lines[1]).name) if len(lines) > 1 else ("", Path(lines[0]).name)
        args += ["--", "."]
    result = files._git(folder, *args)
    row = {"path": repo, "name": name, "branch": None, "ahead": 0, "behind": 0, "files": [], "total": 0, "truncated": False, "error": None}
    if result is None or result.returncode != 0:
        message = (result.stderr.strip().splitlines() or [""])[-1] if result is not None else ""
        return {**row, "error": message or "git could not read this repository"}
    parsed = parse_status(result.stdout)
    changed = []
    for change in parsed["files"]:
        if prefix:
            if not change["path"].startswith(prefix):
                continue
            change["path"] = change["path"][len(prefix):]
            old = change["old_path"]
            change["old_path"] = old[len(prefix):] if old and old.startswith(prefix) else None
        changed.append(change)
    return {
        **row,
        **{k: parsed[k] for k in ("branch", "ahead", "behind")},
        "files": changed[:MAX_FILES],
        "total": len(changed),
        "truncated": len(changed) > MAX_FILES,
    }


def changes(root: str) -> dict:
    """The repositories under root with uncommitted changes, or that git couldn't read, and how many were clean."""
    real_root, found, unreadable, stopped = find(root)
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(lambda repo: status(real_root, repo), found))
    shown = [r for r in rows if r["files"] or r["error"]]
    return {
        "root": str(real_root),
        "repos": shown,
        "clean": len(rows) - len(shown),
        "unreadable": unreadable,
        "truncated": stopped,
    }
