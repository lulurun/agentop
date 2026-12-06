"""/api/v3/plugin/files: `list` a folder and read a file's `content`.

From `?session=` (its working directory, or `source=memory`, its tool's memory folder) or `?project=` (the project's folder).
A project's own records, `.project/`, are never listed or read.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from fastapi import HTTPException

from agentop import files
from agentop.core import Projects
from agentop.harnesses import session_files

Source = Literal["workdir", "memory"]


def add_routes(api) -> None:
    def root_of(session: str | None, project: str | None, source: Source) -> Path:
        if project is not None:
            if session is not None:
                raise HTTPException(422, "Give ?session= or ?project=, not both")
            if not Projects.exists(project):
                raise HTTPException(404, "No such project")
            return Projects.folder(project)
        if session is None:
            raise HTTPException(422, "Give ?session= or ?project=")
        if source == "workdir":
            return api.work_dir(session)
        row = api.session(session)
        if row is None:
            raise HTTPException(404, "Session not found")
        folder = session_files.memory_folder(row.get("tool"), row.get("session_id"), row.get("cwd"))
        if folder is None or not folder.is_dir():
            raise HTTPException(404, "This session's tool keeps no memory folder")
        return folder

    async def guarded(work):
        try:
            return await asyncio.to_thread(work)
        except files.OutsideRoot:
            raise HTTPException(403, "That path is outside the folder") from None
        except (FileNotFoundError, NotADirectoryError):
            raise HTTPException(404, "No such file or directory") from None
        except PermissionError:
            raise HTTPException(403, "Permission denied") from None

    @api.routes.get("/list")
    async def list_folder(path: str = "", session: str | None = None, project: str | None = None, source: Source = "workdir"):
        root = await asyncio.to_thread(root_of, session, project, source)

        def listing() -> dict:
            api.inside(root, path)
            found = files.list_directory(str(root), path)
            if api.is_project_folder(root) and not found["path"]:
                found["entries"] = [e for e in found["entries"] if e["name"] != Projects.META_DIR]
            return found

        return await guarded(listing)

    @api.routes.get("/content")
    async def read_content(path: str, session: str | None = None, project: str | None = None, source: Source = "workdir"):
        root = await asyncio.to_thread(root_of, session, project, source)

        def read() -> dict:
            target = api.inside(root, path)
            if not target.is_file():
                raise FileNotFoundError(path)
            return {"path": path, "absolute": str(target), **files.read_text(target)}

        return await guarded(read)
