"""The v3 service on its own: its FastAPI app, with /api/v3 and the web app, and running it (`agentop serve --v3`).

It has no /api/v2, so the current app and the CLI's calls to the service (`agentop service`) need `agentop serve`.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import signal
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from agentop import cli_models

from .. import host, manager, update
from .api import create_api
from .common import auth
from .common.context import Context
from .common.instance import REPO_ROOT, Config, Identity, Instance
from .common.plugins import PluginHost
from .common.stream import SessionStream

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


def create_app(
    config: Config | None = None,
    identity: Identity | None = None,
    stream: SessionStream | None = None,
    plugins: PluginHost | None = None,
    tools: list[str] | None = None,
    clients: auth.ClientStore | None = None,
) -> FastAPI:
    config = config or Config.load()
    # A given identity is a test's: its clients live in memory unless it gives a store too.
    clients = clients or auth.ClientStore(None if identity else auth.clients_path())
    instance = Instance(config, identity, tools=tools) if identity else Instance.load(config, tools)
    stream = stream or SessionStream()
    plugins = plugins or PluginHost(stream)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await asyncio.to_thread(update.running_version, REPO_ROOT, config.update_from)
        await asyncio.to_thread(instance.note_start)
        await stream.startup()
        # After the first scan, so plugins don't hear every existing session as new.
        await plugins.startup()
        # A plugin's register() may change session records; publish them before serving.
        await stream.refresh()
        yield
        await plugins.shutdown()
        await stream.shutdown()

    app = FastAPI(title="agentop", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    ctx = Context(instance, stream, clients=clients, plugins=plugins)
    app.mount("/api/v3", create_api(ctx))
    if WEB_DIR.is_dir():
        app.mount("/", AppFiles(directory=str(WEB_DIR), html=True), name="web")
    return app


def _check(config: Config) -> list[str]:
    """What must hold before listening; exits with the reason otherwise. Answers the tools found on this host."""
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
    try:
        return [t.name for t in host.prepare()]
    except host.NoAgentTools as e:
        LOG.error("%s", e)
        raise SystemExit(1) from None


def serve(config: Config | None = None) -> None:
    """Run until stopped (SIGINT, SIGTERM, /ops/stop); on manager.RESTART_SIGNAL or /ops/restart, run again in this process."""
    import uvicorn

    config = config or Config.load()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(name)s: %(message)s")
    tools = _check(config)
    # In the background: a slow tool mustn't hold the service's start up.
    cli_models.refresh_in_background()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config, tools=tools),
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

    signal.signal(manager.RESTART_SIGNAL, on_restart)
    manager.serving_here(lambda: setattr(server, "should_exit", True))
    server.run()
    if restarting:
        # Same process, terminal and arguments, with whatever code is installed now.
        LOG.info("Restarting")
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
