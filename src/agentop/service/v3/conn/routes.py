"""/conn: what the service on this connection runs, the agent CLIs it has with their models, and each CLI's default model."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import Field

from ..common.context import AUTHED, Ctx
from ..common.models import Health, ServiceInfo, StartTool, ToolInfo
from . import default_models, models, save_default_models

router = APIRouter(prefix="/conn", dependencies=AUTHED)
# No token, so it answers whether the service is up and nothing else.
public = APIRouter(prefix="/conn")


@public.get("/health", response_model=Health)
async def health():
    return {"status": "ok"}


class ConnInfo(ServiceInfo):
    tools: list[ToolInfo]
    max_active_sessions: int = Field(description="How many counted sessions agentop started may be active at once (config.toml)")


@router.get("/info", response_model=ConnInfo)
async def info(ctx: Ctx):
    plugins = len(ctx.plugins.plugins) if ctx.plugins else 0
    return {**await ctx.instance.info(plugins), "tools": await ctx.instance.tools(),
            "max_active_sessions": ctx.instance.config.max_active_sessions}


@router.get("/cli_models", response_model=list[StartTool])
async def cli_models(ctx: Ctx, refresh: bool = False):
    """Each CLI with the models it lists; `refresh` asks the CLIs again first."""
    return await models(ctx, refresh)


@router.get("/default_cli_models", response_model=dict[str, str | None])
async def default_cli_models():
    """The model each CLI starts with when none is named; null runs the CLI's own default."""
    return await asyncio.to_thread(default_models)


@router.post("/default_cli_models", response_model=dict[str, str | None])
async def set_default_cli_models(body: dict[str, str | None], ctx: Ctx):
    """Merged per CLI: those not given keep theirs."""
    try:
        return await save_default_models(ctx, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
