"""Changes: the repositories in a folder, and two levels below it, with uncommitted changes."""

from __future__ import annotations

import asyncio
from pathlib import Path

from . import repos, routes


def register(api):
    @api.work_dir_route("/changes")
    async def list_changes(root: Path):
        return await asyncio.to_thread(repos.changes, str(root))

    routes.add_routes(api)
