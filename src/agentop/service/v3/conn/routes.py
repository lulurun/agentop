"""/conn: what the service on this connection runs, the agent tools it has with their models, and each one's default model."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from ... import API_VERSION
from ..common.context import AUTHED, Ctx
from ..common.models import DiagnosticsReport, Health, ServiceInfo, StartTool, ToolInfo
from ..core.listing import gate
from . import defaults, listed, save_default_models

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


@router.get("/diagnostics", response_model=DiagnosticsReport)
async def diagnostics(ctx: Ctx, request: Request):
    """What the service measured of itself: numbers and the code's own names, never a path, id, query or text."""
    return await ctx.diagnostics.answer(
        # Noted at startup, so this runs nothing: the answer must not need a free thread.
        commit=ctx.instance.started_commit(),
        version=ctx.instance.version(), api_version=API_VERSION,
        events=ctx.stream.events.stats(), listings=gate(request).stats(),
    )


@router.get("/harnesses", response_model=list[StartTool])
async def harnesses(ctx: Ctx, refresh: bool = False):
    """Each agent tool with the models it lists, from the harness catalogue; `refresh` asks the tools again first."""
    return await listed(ctx, refresh)


@router.get("/default_models", response_model=dict[str, str | None])
async def default_models():
    """The model each CLI starts with when none is named; null runs the CLI's own default."""
    return await asyncio.to_thread(defaults)


@router.post("/default_models", response_model=dict[str, str | None])
async def set_default_models(body: dict[str, str | None], ctx: Ctx):
    """Merged per CLI: those not given keep theirs."""
    try:
        return await save_default_models(ctx, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
