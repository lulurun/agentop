"""Authenticated owner routes over Relay command operations."""


import asyncio

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict

from agentop.core import OpsError, Project, ProjectError, Projects

from . import (
    activity,
    cli,
    decisions,
    errors,
    overview,
    progress,
    provider_policy,
    providers,
    relay,
    reuse,
    store,
)
from .names import ROLE_NAMES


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

    class ProviderPolicy(BaseModel):
        model_config = ConfigDict(extra="forbid")
        # All three: one left out must not quietly drop an exclusion.
        prefer: list[str]
        fallback: list[str]
        exclude: list[str]
        token: str | None = None

    class Seen(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        revision: int
        recommendation: int
        answers: int
        stale: bool

    class OwnerAnswer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        # Which question this answers, as the app was shown it: all of it is checked again under the project's lock.
        service: str | None
        created_at: float | None
        asked_at: float
        seen: Seen
        # The same for each try of one answer, so a retry never records a second one.
        request: str
        answer: str | None = None
        accept: bool = False

    def own(name: str) -> Project:
        found = Projects.find(name)
        if found is None or found.owner != api.id:
            raise HTTPException(404, "No such project")
        return found

    async def call(operation, *args):
        try:
            return await asyncio.to_thread(operation, *args)
        except decisions.Refused as exc:
            raise HTTPException(409, exc.detail) from None
        except (errors.Conflict, ProjectError) as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OpsError, OSError) as exc:
            raise HTTPException(502, str(exc)) from None

    @api.routes.get("/agents")
    async def agents():
        return await call(relay.catalog, False)

    board = overview.Board()

    @api.routes.get("/overview")
    async def read_overview(since: str | None = Query(None, max_length=64)):
        return await call(board.answer, since)

    @api.routes.get("/projects/{name}/actions/{action}/workers")
    async def ended_workers(name: str, action: str):
        return await call(board.attempts, own(name), action)

    @api.routes.get("/projects/{name}/workers/{worker}/session")
    async def worker_session(name: str, worker: str):
        return await call(board.session, own(name), worker)

    @api.routes.get("/projects/{name}/questions/settled")
    async def settled_questions(name: str):
        return await call(decisions.settled, own(name))

    @api.routes.get("/projects/{name}/questions/{question}")
    async def read_question(name: str, question: str, request: str | None = Query(None, max_length=64)):
        return await call(decisions.read, own(name), question, request)

    @api.routes.post("/projects/{name}/questions/{question}/answer")
    async def answer_question(name: str, question: str, body: OwnerAnswer):
        own(name)
        found = await call(decisions.record, name, question, body.model_dump())
        await asyncio.to_thread(board.changed, name)
        return found

    @api.routes.get("/reuse")
    async def read_reuse():
        return await call(reuse.CACHE.report)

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
                          {role: getattr(body, role).model_dump() for role in ROLE_NAMES})

    @api.routes.get("/projects/{name}/status")
    async def status(name: str):
        return await call(cli.project_status, own(name))

    @api.routes.get("/projects/{name}/status/summary")
    async def status_summary(name: str):
        return await call(relay.status_summary, own(name))

    @api.routes.get("/projects/{name}/providers")
    async def read_providers(name: str):
        project = own(name)
        return await call(lambda: provider_policy.report(project, store.load(name)))

    @api.routes.post("/projects/{name}/providers")
    async def set_providers(name: str, body: ProviderPolicy):
        project, lists = own(name), body.model_dump(include=set(provider_policy.LISTS))
        return await call(lambda: providers.change(project, lists, token=body.token))

    @api.routes.delete("/projects/{name}/providers")
    async def clear_providers(name: str, token: str | None = None):
        project = own(name)
        return await call(lambda: providers.clear(project, token=token))

    @api.routes.get("/projects/{name}/progress")
    async def project_progress(name: str, generation: int | None = Query(None, ge=1)):
        own(name)
        return await call(progress.read, name, generation)

    @api.routes.get("/projects/{name}/activity")
    async def project_activity(name: str, show: str = "main", action: str | None = None, worker: str | None = None,
                               question: str | None = None, before: str | None = Query(None, max_length=64),
                               limit: int = activity.LIMIT):
        project = own(name)
        return await call(lambda: activity.read(project, show=show, action=action, worker=worker, question=question,
                                                before=before, limit=limit))

    @api.routes.get("/projects/{name}/activity/workers/{worker}/session")
    async def any_worker_session(name: str, worker: str):
        return await call(activity.worker_session, own(name), worker)
