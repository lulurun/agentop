"""Changes: the repositories in a session's directory, and two levels below it, with uncommitted changes."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException

from . import repos


def register(api):
    @api.router.get("/changes")
    async def list_changes(session: str):
        row = api.session(session)
        if row is None:
            raise HTTPException(404, "Session not found")
        if not row.get("cwd"):
            raise HTTPException(404, "This session has no directory")
        try:
            return await asyncio.to_thread(repos.changes, row["cwd"])
        except FileNotFoundError:
            raise HTTPException(404, "The session's directory doesn't exist") from None
        except PermissionError:
            raise HTTPException(403, "The session's directory can't be read") from None
