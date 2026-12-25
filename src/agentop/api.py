"""The service's FastAPI app and running it (`agentop serve`): /api/v3, each plugin's routes, and the web app at /.

The API's areas are in service/v3/, one folder each, as their paths are.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import signal
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from agentop import harnesses
from agentop.harnesses import catalogue
from agentop.core import OpsError, ProjectNotFound, SessionNotFound
from agentop.measure import MEASURES
from agentop.service.v3 import self_update, service_control, ui
from agentop.service.v3.auth import routes as auth_routes
from agentop.service.v3.auth import sign_in_for
from agentop.service.v3.common import auth
from agentop.service.v3.common.context import AUTHED, Context
from agentop.service.v3.common.instance import REPO_ROOT, Config, Identity, Instance
from agentop.service.v3.common.plugins import PluginHost
from agentop.service.v3.common.stream import SessionStream
from agentop.service.v3.common.timing import RequestTimes
from agentop.service.v3.conn import routes as conn_routes
from agentop.service.v3.core import routes as core_routes
from agentop.service.v3.core import sockets as core_sockets
from agentop.service.v3.ops import finish_accepted
from agentop.service.v3.ops import routes as ops_routes
from agentop.service.v3.plugin import routes as plugin_routes

LOG = logging.getLogger(__name__)
GRACEFUL_SHUTDOWN_SECONDS = 5

WEB_DIR = REPO_ROOT / "webdist"
# Python knows this type only from 3.13; browsers ignore a manifest served as text/plain.
mimetypes.add_type("application/manifest+json", ".webmanifest")


class AppFiles(StaticFiles):
    """Static files that can't go stale: pages are always revalidated, and assets/, named by their hash, kept forever."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        hashed = path.startswith("assets/")
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return response


def create_api(ctx: Context) -> FastAPI:
    """The /api/v3 sub-app: one folder per area, as its paths are, and each plugin's /plugin/{id}/ routes."""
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
        ctx.plugins.attach(api, AUTHED, sign_in_for(ctx))
    return api


def create_app(
    config: Config | None = None,
    identity: Identity | None = None,
    stream: SessionStream | None = None,
    plugins: PluginHost | None = None,
    clients: auth.ClientStore | None = None,
) -> FastAPI:
    config = config or Config.load()
    # A given identity is a test's: its clients live in memory unless it gives a store too.
    clients = clients or auth.ClientStore(None if identity else auth.clients_path())
    instance = Instance(config, identity) if identity else Instance.load(config)
    stream = stream or SessionStream()
    plugins = plugins or PluginHost(stream)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        MEASURES.reset()
        await asyncio.to_thread(self_update.running_version, REPO_ROOT, config.update_from)
        await asyncio.to_thread(instance.note_start)
        await stream.startup()
        # After the first scan, so plugins don't hear every existing session as new.
        await plugins.startup()
        # A plugin's register() may change session records; publish them before serving.
        await stream.refresh()
        yield
        await finish_accepted(ctx)
        await plugins.shutdown()
        await stream.shutdown()

    app = FastAPI(title="agentop", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(RequestTimes)
    ctx = Context(instance, stream, clients=clients, plugins=plugins)
    app.mount("/api/v3", create_api(ctx))

    # The app was at /app/ until 2026-11-14. Relative, so it also works behind a proxy's path prefix.
    @app.get("/app", include_in_schema=False)
    @app.get("/app/{rest:path}", include_in_schema=False)
    async def moved(rest: str | None = None):
        up = "./" if rest is None else "../" * (rest.count("/") + 1)
        return RedirectResponse(up + (rest or ""), status_code=308)

    if WEB_DIR.is_dir():
        app.mount("/", AppFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


def _check(config: Config) -> None:
    """What must hold before listening, the harness catalogue made and skills installed; exits with the reason otherwise."""
    if not config.is_loopback and not config.tls:
        LOG.error(
            "Refusing to listen on %s without TLS: the token and all terminal traffic could be read on the network. "
            "Bind 127.0.0.1 and use an SSH tunnel or an HTTPS proxy, or set tls_cert and tls_key. See README.md.",
            config.host,
        )
        raise SystemExit(1)
    try:
        config.client_ttl_seconds, config.client_max_age_seconds  # noqa: B018
    except ValueError as e:
        LOG.error("%s (in config.toml)", e)
        raise SystemExit(1) from None
    if not catalogue.load():
        LOG.info("No %s yet: asking the agent tools on this host", catalogue.path().name)
        catalogue.refresh()
    try:
        harnesses.prepare()
    except harnesses.NoAgentTools as e:
        LOG.error("%s", e)
        raise SystemExit(1) from None


def serve(config: Config | None = None) -> None:
    """Run until stopped (SIGINT, SIGTERM, /ops/stop); on service_control.RESTART_SIGNAL or /ops/restart, run again in this process."""
    import uvicorn

    config = config or Config.load()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")
    _check(config)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config),
            host=config.host,
            port=config.port,
            ssl_certfile=config.tls_cert,
            ssl_keyfile=config.tls_key,
            # Open terminals would otherwise hold a restart up indefinitely.
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        )
    )
    restarting = False

    def on_restart(signum, frame):
        nonlocal restarting
        restarting = True
        server.should_exit = True

    signal.signal(service_control.RESTART_SIGNAL, on_restart)
    service_control.serving_here(lambda: setattr(server, "should_exit", True))
    server.run()
    if restarting:
        # Same process, terminal and arguments, with whatever code is installed now.
        LOG.info("Restarting")
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


if __name__ == "__main__":
    serve()
