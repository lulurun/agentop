"""/api/v3/plugin/changes: a session folder's repositories, each one's uncommitted changes, and a changed file's diff."""

from __future__ import annotations

import asyncio
from pathlib import Path

from agentop import files

from . import repos


def add_routes(api) -> None:
    @api.work_dir_route("/repos", router=api.routes)
    async def list_repos(root: Path):
        """Every repository in the folder and two levels below it, changed or not."""
        real_root, found, unreadable, stopped = await asyncio.to_thread(repos.find, str(root))
        return {"root": str(real_root), "repos": found, "unreadable": unreadable, "truncated": stopped}

    @api.work_dir_route("/changes", router=api.routes)
    async def list_changes(root: Path, repo: str | None = None):
        """One repository's changes, given `repo` from /repos, or else every changed repository's."""
        if repo is None:
            return await asyncio.to_thread(repos.changes, str(root))
        real_root, folder = await asyncio.to_thread(files.resolve_inside, str(root), repo)
        relative = "" if folder == real_root else str(folder.relative_to(real_root))
        # Below the root only a repository's own top, so git never reports a larger work tree around it.
        if relative and not (folder / ".git").exists():
            raise FileNotFoundError(repo)
        return await asyncio.to_thread(repos.status, real_root, relative)

    @api.work_dir_route("/diff", router=api.routes)
    async def read_diff(root: Path, path: str, repo: str = "", stage: files.Stage | None = None, old: str | None = None):
        target = api.inside(root, path)
        result = await asyncio.to_thread(files.git_diff, str(root), path, repo=repo, stage=stage, old=old)
        return {"path": path, "absolute": str(target), **result}
