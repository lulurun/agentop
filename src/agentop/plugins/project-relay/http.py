"""Authenticated owner routes over Project Relay command operations."""


def register_routes(api) -> None:
    import asyncio

    from fastapi import HTTPException, Query
    from pydantic import BaseModel, ConfigDict

    from agentop import projects
    from agentop.plugins.projects import progress, track
    from agentop.results import OpsError

    from . import cli, migration, relay

    class Selection(BaseModel):
        model_config = ConfigDict(extra="forbid")
        tool: str
        model: str | None = None

    class MigrateProject(BaseModel):
        model_config = ConfigDict(extra="forbid")
        paxton: Selection
        fox: Selection

    class NewProject(MigrateProject):
        name: str

    def own(name: str) -> dict:
        found = projects.get(name)
        if found is None or found.get("owner") != api.id:
            raise HTTPException(404, "No such project")
        return found

    async def call(operation, *args):
        try:
            return await asyncio.to_thread(operation, *args)
        except (relay.Conflict, track.TrackError, projects.ProjectError) as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OpsError, OSError) as exc:
            raise HTTPException(502, str(exc)) from None

    @api.router.get("/agents")
    async def agents():
        return await call(relay.catalog, False)

    @api.router.get("/projects")
    async def listing():
        return await call(relay.list_projects)

    @api.router.get("/projects/closed")
    async def closed_projects():
        return await call(migration.closed_projects)

    @api.router.post("/projects/{name}/migrate")
    async def migrate(name: str, body: MigrateProject):
        return await call(migration.migrate, name,
                          {role: getattr(body, role).model_dump() for role in relay.ROLE_NAMES})

    @api.router.post("/projects/{name}/reopen")
    async def reopen(name: str):
        own(name)
        return await call(relay.reopen_project, name)

    @api.router.post("/projects", status_code=201)
    async def create(body: NewProject):
        return await call(relay.create_project, body.name.strip(),
                          {role: getattr(body, role).model_dump() for role in relay.ROLE_NAMES})

    @api.router.get("/projects/{name}/status")
    async def status(name: str):
        return await call(cli.project_status, own(name))

    @api.router.get("/projects/{name}/progress")
    async def project_progress(name: str, generation: int | None = Query(None, ge=1)):
        own(name)
        return await call(progress.read, name, generation)
