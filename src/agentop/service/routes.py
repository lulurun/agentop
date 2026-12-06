"""The /api/v2 app, authenticated with client tokens and one-use WebSocket tickets."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agentop.core import ProjectNotFound
from agentop.results import OpsError

from .api import (
    admin,
    clients,
    core,
    history,
    projects,
    sessions,
    sockets,
    start,
)
from .api.context import AUTHED, REPO_ROOT, Context
from .store import StoreError

__all__ = ["REPO_ROOT", "Context", "create_v2_app"]


def create_v2_app(ctx: Context) -> FastAPI:
    v2 = FastAPI(title="agentop", version=admin.version(), docs_url=None, redoc_url=None)
    v2.state.ctx = ctx
    # Outside auth, so that a preflight succeeds. Credentials stay off: tokens
    # are attached deliberately by the client, never sent by the browser.
    v2.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @v2.exception_handler(StoreError)
    async def store_error(_request: Request, exc: StoreError):
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    # A plugin's Coordinator start goes through ops.
    @v2.exception_handler(ProjectNotFound)
    async def project_not_found(_request: Request, exc: ProjectNotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @v2.exception_handler(OpsError)
    async def refused(_request: Request, exc: OpsError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    v2.include_router(clients.router)
    if ctx.plugins is not None:
        # Plugin routes go under /plugins/{id}/, behind the same token.
        ctx.plugins.attach(v2, AUTHED, clients.sign_in_for(ctx))
    for area in (admin, core, sessions, history, projects, sockets, start):
        v2.include_router(area.router)
    return v2
