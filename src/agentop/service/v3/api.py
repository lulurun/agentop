"""The /api/v3 sub-app: one folder per area, as its paths are, and each plugin's /plugin/{id}/ routes."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from agentop.core import ProjectNotFound, SessionNotFound
from agentop.results import OpsError

from . import ui
from .auth import routes as auth_routes
from .auth import sign_in_for
from .common.context import AUTHED, Context
from .common.instance import Instance
from .conn import routes as conn_routes
from .core import routes as core_routes
from .core import sockets as core_sockets
from .ops import routes as ops_routes
from .plugin import routes as plugin_routes


def create_api(ctx: Context) -> FastAPI:
    api = FastAPI(title="agentop", version=Instance.version(), docs_url=None, redoc_url=None)
    api.state.ctx = ctx
    # Outside auth, so that a preflight succeeds. Credentials stay off: tokens are attached by the client, never by the browser.
    api.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["Authorization", "Content-Type"],
    )

    # What a plugin's route lets through from ops and the core, as the /core routes answer them.
    @api.exception_handler(ProjectNotFound)
    @api.exception_handler(SessionNotFound)
    async def not_found(_request: Request, exc: Exception):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @api.exception_handler(OpsError)
    async def refused(_request: Request, exc: OpsError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    # Before any plugin's routes, so /plugin/list and /plugin/{name}/enable are never a plugin's.
    for routes in (core_routes, core_sockets, plugin_routes, auth_routes, ops_routes, conn_routes, ui):
        api.include_router(routes.router)
    api.include_router(conn_routes.public)
    if ctx.plugins is not None:
        ctx.plugins.attach_v3(api, AUTHED, sign_in_for(ctx))
    return api
