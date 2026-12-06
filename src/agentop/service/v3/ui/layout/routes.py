"""GET and POST /ui/layout/project/{name}: a project's layout, saved in its `.project/layout.json`."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Response

from agentop.core import Project, Projects

from .models import ProjectLayout

router = APIRouter(prefix="/layout")


def _find(name: str) -> Project | None:
    return Projects.default() if name == Projects.DEFAULT else Projects.find(name)


async def _project(name: str) -> Project:
    found = await asyncio.to_thread(_find, name)
    if found is None:
        raise HTTPException(404, "No such project")
    return found


@router.get("/project/{name}", responses={200: {"description": "The saved layout as written"}, 204: {"description": "None saved"}})
async def get_layout(name: str):
    """As written, so a hand edit with a mistake in one tab still loads; the app reads it leniently."""
    found = await asyncio.to_thread((await _project(name)).layout)
    return Response(status_code=204) if found is None else found


@router.post("/project/{name}", status_code=204)
async def save_layout(name: str, layout: ProjectLayout):
    data = layout.model_dump(by_alias=True)
    for part, size in ((data["left-panel"], "width"), (data["right-panel"], "width"), (data["mid-panel"], "split")):
        if part[size] is None:
            del part[size]
    for area in (data["mid-panel"]["left"], data["mid-panel"]["right"]):
        for tab in area["tabs"]:
            content = {k: v for k, v in tab["content"].items() if v is not None}
            if "file" in content:
                content["file"] = {k: v for k, v in content["file"].items() if v is not None}
            tab["content"] = content
    await asyncio.to_thread((await _project(name)).set_layout, data)
    return Response(status_code=204)
