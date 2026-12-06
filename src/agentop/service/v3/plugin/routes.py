"""/plugin: every plugin with its state and its manifest's params, and switching one on or off."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..common.context import AUTHED, Ctx
from ..common.plugins import ENABLED, Plugin

router = APIRouter(prefix="/plugin", dependencies=AUTHED)


class PluginParams(BaseModel):
    version: str
    description: str
    plugin_api: int | None
    default_enabled: bool | None
    ui: list[str] = Field(description="The UI slots the plugin fills")
    cli: list[str] = Field(description="The agentop commands the plugin adds")


class PluginState(BaseModel):
    id: str
    name: str
    enabled: bool
    state: Literal["enabled", "disabled", "failed", "incompatible"]
    error: str | None
    params: PluginParams


def describe(plugin: Plugin) -> dict:
    m = plugin.manifest
    return {
        "id": plugin.id,
        "name": m.name if m else plugin.id,
        "enabled": plugin.state == ENABLED,
        "state": plugin.state,
        "error": plugin.error,
        "params": {
            "version": m.version if m else "",
            "description": m.description if m else "",
            "plugin_api": m.plugin_api if m else None,
            "default_enabled": m.default_enabled if m else None,
            "ui": list(m.ui) if m else [],
            "cli": list(m.cli) if m else [],
        },
    }


@router.get("/list", response_model=list[PluginState])
async def list_plugins(ctx: Ctx):
    if ctx.plugins is None:
        return []
    return [describe(p) for p in sorted(ctx.plugins.plugins.values(), key=lambda p: p.id)]


async def _switch(ctx: Ctx, name: str, enabled: bool) -> dict:
    if ctx.plugins is None or name not in ctx.plugins.plugins:
        raise HTTPException(404, "No such plugin")
    await ctx.plugins.set_enabled(name, enabled)
    return describe(ctx.plugins.plugins[name])


@router.post("/{name}/enable", response_model=PluginState)
async def enable(name: str, ctx: Ctx):
    return await _switch(ctx, name, True)


@router.post("/{name}/disable", response_model=PluginState)
async def disable(name: str, ctx: Ctx):
    return await _switch(ctx, name, False)
