"""Sessions' start from a prompt: probe a prompt, launch what it chose, list what was started, and the settings (docs/0_04_start.md)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from agentop import agentclis, cli_models, projects, starting

from ..models import SessionModel, StartDecision, StartLaunch, StartProbe, StartRecent, StartSettings, StartSettingsPatch, StartTool
from .context import AUTHED, Ctx
from .projects import available_tools

router = APIRouter(prefix="/start", dependencies=AUTHED)


async def _available(ctx: Ctx) -> list[str]:
    catalogue = await asyncio.to_thread(cli_models.ready)
    entries = catalogue.get("tools", {})
    if any("installed" in entry for entry in entries.values() if isinstance(entry, dict)):
        return [agent.name for agent in agentclis.AGENTS if entries.get(agent.name, {}).get("installed")]
    return await available_tools(ctx)


@router.post("/probe", response_model=StartDecision)
async def probe(body: StartProbe, ctx: Ctx):
    installed = await _available(ctx)
    return await asyncio.to_thread(starting.probe, body.prompt, installed)


@router.post("/launch", response_model=SessionModel, status_code=202)
async def launch(body: StartLaunch, ctx: Ctx):
    name = ctx.store.free_name(projects.DEFAULT, starting.slug(body.name) or "session")
    await ctx.store.make_room()
    row = await ctx.store.create(
        body.tool, body.cwd, name, project=projects.DEFAULT, prompt=body.prompt.strip() or None, model=body.model, description=body.title or None
    )
    await asyncio.to_thread(
        starting.record,
        {"event": "launched", "probe": body.probe, "session": row["id"], "name": name, "title": body.title,
         "tool": body.tool, "model": body.model, "cwd": row["cwd"], "prompt": body.prompt, "changed": body.changed},
    )
    return row


@router.get("/recent", response_model=list[StartRecent])
async def recent():
    return await asyncio.to_thread(starting.recent)


def _tools(installed: list[str], seen: dict) -> list[dict]:
    """Each tool as Sessions offers it: only the models it listed (none: its configured default), never the builtin ones."""
    cli_models.ready()
    return [
        {
            "name": agent.name,
            "installed": agent.name in installed,
            "can_probe": starting.can_probe(agent),
            "ask_model": starting.light_model(agent),
            "models": [vars(m) for m in agent.listed_models()],
            "quota": seen.get(agent.name),
            "discovery": cli_models.describe(agent),
        }
        for agent in agentclis.AGENTS
    ]


@router.get("/models", response_model=list[StartTool])
async def models(ctx: Ctx):
    installed = await _available(ctx)
    seen = await asyncio.to_thread(starting.quotas, installed)
    return await asyncio.to_thread(_tools, installed, seen)


@router.post("/models/refresh", response_model=list[StartTool])
async def refresh_models(ctx: Ctx):
    # Joins a refresh already running (the service's start, another client's bootstrap) instead of queueing one.
    await asyncio.to_thread(cli_models.wait_shared, cli_models.FIRST_READ_WAIT)
    return await models(ctx)


@router.get("/settings", response_model=StartSettings)
async def get_settings():
    return await asyncio.to_thread(starting.settings)


@router.put("/settings", response_model=StartSettings)
async def put_settings(body: StartSettingsPatch, ctx: Ctx):
    installed = await _available(ctx)
    try:
        return await asyncio.to_thread(starting.save_settings, body.model_dump(exclude_unset=True), installed)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
