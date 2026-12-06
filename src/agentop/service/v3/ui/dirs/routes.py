"""GET /ui/dirs: a folder's subfolders on the service's machine, which the client may not be able to see."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()


class DirListing(BaseModel):
    path: str
    parent: str | None
    dirs: list[str]


@router.get("/dirs", response_model=DirListing)
async def list_dirs(path: str = "~", hidden: bool = False):
    resolved = Path(os.path.abspath(os.path.expanduser(path)))
    try:
        entries = await asyncio.to_thread(lambda: sorted(e.name for e in os.scandir(resolved) if e.is_dir()))
    except FileNotFoundError:
        raise HTTPException(404, f"No such directory: {resolved}") from None
    except NotADirectoryError:
        raise HTTPException(400, f"Not a directory: {resolved}") from None
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {resolved}") from None
    return {
        "path": str(resolved),
        "parent": str(resolved.parent) if resolved.parent != resolved else None,
        "dirs": [name for name in entries if hidden or not name.startswith(".")],
    }
