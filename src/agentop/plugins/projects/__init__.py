"""The Projects feature and its pursuit checks."""

# No `from __future__ import annotations`: FastAPI reads the request body's model,
# defined inside register(), from the route's annotations.


def register(api) -> None:
    import asyncio

    from fastapi import HTTPException, Query
    from pydantic import BaseModel

    from agentop import coordinator, ops
    from agentop.core import Project, ProjectError, Projects, ProjectState
    from agentop.core.tmux import PasteError
    from agentop.harnesses import get_agent

    from . import progress, pursuit, review, track, wake
    from .checker import Checker
    from .texts import INSTRUCTIONS, WELCOME

    BY_OWNER = "the owner, in the app"

    def deliver(project: str, row: dict, text: str) -> None:
        agent = get_agent(row.get("tool") or "")
        tmux_name = (row.get("tmux") or {}).get("session")
        if agent is None or not tmux_name:
            return
        try:
            agent.deliver(tmux_name, text)
        except PasteError as exc:
            api.log.warning("%s/%s: %s", project, row.get("display_name"), exc)

    checker = Checker(deliver, status_feed=api.status_feed)
    api.on("scan", checker.tick)
    api.on_disable(checker.reset)

    class NewProject(BaseModel):
        name: str
        tool: str | None = None

    class Wake(BaseModel):
        text: str
        source: str = "task.report"

    def own(name: str) -> Project:
        found = Projects.find(name)
        if found is None or found.owner != api.id:
            raise HTTPException(404, "No such project")
        return found

    @api.routes.get("/projects")
    async def list_projects():
        return [p.to_dict() for p in Projects.list(owner=api.id)]

    @api.routes.get("/projects/closed")
    async def closed_projects():
        closed = await asyncio.to_thread(Projects.list, owner=api.id, state=ProjectState.CLOSED)
        return [p.to_dict() for p in closed]

    @api.routes.post("/projects/{name}/reopen", status_code=201)
    async def reopen_project(name: str):
        if not any(p.name == name for p in await asyncio.to_thread(Projects.list, owner=api.id, state=ProjectState.CLOSED)):
            raise HTTPException(404, "No such closed project")
        return await create_project(NewProject(name=name))

    @api.routes.post("/projects", status_code=201)
    async def create_project(body: NewProject):
        """A new project, or a closed one's kept folder taken back as it is."""
        name = body.name.strip()
        try:
            # Before the kept folder is marked reopened, so a refused tool changes nothing.
            if body.tool is not None:
                await api.check_coordinator_tool(name, body.tool)
            if await asyncio.to_thread(Projects.kept, name):
                await asyncio.to_thread(track.reopen, name, BY_OWNER)
            return await api.create_project(name, WELCOME, INSTRUCTIONS, body.tool)
        except ProjectError as exc:
            raise HTTPException(400, str(exc)) from None

    @api.routes.post("/projects/{name}/coordinator", status_code=202)
    async def start_coordinator(name: str):
        own(name)
        row = await api.start_coordinator(name)
        if row is None:
            raise HTTPException(409, "No agent tool is installed")
        return row

    @api.routes.get("/projects/{name}/pursuit")
    async def pursuit_state(name: str):
        own(name)
        latest = pursuit.latest_review(name)
        return {
            "tasks": pursuit.load_tasks(name),
            "measure": {k: v for k, v in review.measure(name, 0.0).items() if k != "closed_tasks"},
            "latest_review": str(latest) if latest else None,
        }

    @api.routes.get("/projects/{name}/progress")
    async def progress_state(name: str, generation: int | None = Query(None, ge=1)):
        """One direction's documents, tasks and notes, read only; the current direction by default."""
        own(name)
        return await asyncio.to_thread(progress.read, name, generation)

    @api.routes.post("/projects/{name}/wake")
    async def wake_coordinator(name: str, body: Wake):
        """A task event for the Coordinator, typed as it is; here so it queues with other prompts."""
        own(name)
        row = next((r for r in api.sessions() if r.get("project") == name and r.get("managed")
                    and r.get("status") == "running" and r.get("display_name") == coordinator.COORDINATOR), None)
        if row is None:
            raise HTTPException(409, f"{name} has no running Coordinator")
        pane = wake.pane_of(row, api.status_feed.latest)
        try:
            if pane is None:
                await asyncio.to_thread(deliver, name, row, pursuit.wake_note(name, body.source) + body.text)
                return {"outcome": "not cleared"}
            outcome = await asyncio.to_thread(wake.deliver_event, name, pane, body.text, body.source)
        except PasteError as exc:
            raise HTTPException(502, f"The event didn't reach the Coordinator: {exc}") from exc
        return {"outcome": outcome}

    def stop_all() -> None:
        mine = {p.name for p in Projects.list(owner=api.id)}
        for row in api.sessions():
            if row.get("project") in mine and row.get("managed") and row["status"] == "running":
                try:
                    ops.stop(row["id"])
                except ops.OpsError as exc:
                    api.log.warning("Turning off: %s", exc)

    api.on_disable(stop_all)
