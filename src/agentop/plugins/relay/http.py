"""Authenticated owner routes over Relay command operations."""


import asyncio

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict

from agentop.core import OpsError, Project, ProjectError, Projects

from . import cli, progress, relay


def register_routes(api) -> None:
    class Selection(BaseModel):
        model_config = ConfigDict(extra="forbid")
        tool: str
        model: str | None = None

    class NewProject(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str
        paxton: Selection
        fox: Selection

    def own(name: str) -> Project:
        found = Projects.find(name)
        if found is None or found.owner != api.id:
            raise HTTPException(404, "No such project")
        return found

    async def call(operation, *args):
        try:
            return await asyncio.to_thread(operation, *args)
        except (relay.Conflict, ProjectError) as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OpsError, OSError) as exc:
            raise HTTPException(502, str(exc)) from None

    @api.routes.get("/agents")
    async def agents():
        return await call(relay.catalog, False)

    @api.routes.get("/projects")
    async def listing():
        return [p.to_dict() for p in await call(relay.list_projects)]

    @api.routes.get("/projects/closed")
    async def closed_projects():
        return [p.to_dict() for p in await call(lambda: relay.list_projects(closed=True))]

    @api.routes.post("/projects/{name}/reopen")
    async def reopen(name: str):
        own(name)
        return await call(relay.reopen_project, name)

    @api.routes.post("/projects", status_code=201)
    async def create(body: NewProject):
        return await call(relay.create_project, body.name.strip(),
                          {role: getattr(body, role).model_dump() for role in relay.ROLE_NAMES})

    @api.routes.get("/projects/{name}/status")
    async def status(name: str):
        return await call(cli.project_status, own(name))

    @api.routes.get("/projects/{name}/status/summary")
    async def status_summary(name: str):
        return await call(relay.status_summary, own(name))

    @api.routes.get("/projects/{name}/progress")
    async def project_progress(name: str, generation: int | None = Query(None, ge=1)):
        own(name)
        return await call(progress.read, name, generation)
