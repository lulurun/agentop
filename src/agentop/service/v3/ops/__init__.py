"""The service acting on itself: restart, stop and update, whoever runs it (systemd or `agentop serve`)."""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import HTTPException

from .. import self_update
from ..common.context import Context
from ..common.instance import REPO_ROOT

# Long enough for the response to leave before the service goes away.
LIFECYCLE_DELAY_SECONDS = 0.3


LOG = logging.getLogger(__name__)


async def _after_responding(action) -> None:
    await asyncio.sleep(LIFECYCLE_DELAY_SECONDS)
    try:
        await asyncio.to_thread(action)
    except Exception:
        LOG.exception("The accepted %s failed", action.__name__)


async def finish_accepted(ctx: Context) -> None:
    """At shutdown: what was answered 202 still happens, though its delay hasn't passed."""
    await asyncio.gather(*ctx.background)


async def lifecycle(ctx: Context, action: str) -> dict:
    current, allowed = await asyncio.to_thread(ctx.instance.capabilities)
    if not allowed[action]:
        raise HTTPException(409, "This service can't control itself.")
    task = asyncio.create_task(_after_responding(getattr(current, action)))
    ctx.background.add(task)
    task.add_done_callback(ctx.background.discard)
    return {"status": action}


async def update_state(ctx: Context) -> dict:
    mode = ctx.instance.config.update_from
    available = await asyncio.to_thread(self_update.available, REPO_ROOT, mode)
    found = {"latest": self_update.running_version(REPO_ROOT, mode), "checked_at": time.time(), "check_error": "This service isn't a git checkout."}
    if ctx.instance.install_kind() == "git":
        found = await asyncio.to_thread(self_update.latest, REPO_ROOT, mode)
    return {
        **available,
        "running": await asyncio.to_thread(self_update.is_running),
        "last_run": self_update.read_status(),
        "version": {
            "update_from": mode,
            "current": self_update.running_version(REPO_ROOT, mode),
            "ui_build": await asyncio.to_thread(ctx.instance.ui_build),
            **found,
        },
    }


async def start_update(ctx: Context) -> dict:
    current, allowed = await asyncio.to_thread(ctx.instance.capabilities)
    if not allowed["update"]:
        raise HTTPException(409, "This service can't update itself. It needs to run from a git checkout.")
    scheme = "https" if ctx.instance.config.tls else "http"
    health_url = f"{scheme}://127.0.0.1:{ctx.instance.config.port}/api/v3/conn/health"
    try:
        await asyncio.to_thread(self_update.launch, REPO_ROOT, health_url, current, ctx.instance.config.update_from)
    except self_update.UpdateError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"status": "updating"}
