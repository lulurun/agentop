"""What /conn tells about this connection's host: the agent tools it has, the models each lists, and each one's default model."""

from __future__ import annotations

import asyncio

from agentop import harnesses, starting
from agentop.harnesses import catalogue

from ..common.context import Context


def _tools(installed: list[str], seen: dict) -> list[dict]:
    """Each tool with only the models it listed (none: its configured default), never the builtin ones."""
    return [
        {
            "name": agent.name,
            "installed": agent.name in installed,
            "can_probe": starting.can_probe(agent),
            "ask_model": starting.light_model(agent),
            "models": [vars(m) for m in agent.listed_models()],
            "quota": seen.get(agent.name),
            "discovery": catalogue.describe(agent),
        }
        for agent in harnesses.AGENTS
    ]


async def listed(ctx: Context, refresh: bool = False) -> list[dict]:
    if refresh:
        await asyncio.to_thread(catalogue.refresh)
    found = await ctx.instance.installed_tools()
    seen = await asyncio.to_thread(starting.quotas, found)
    return await asyncio.to_thread(_tools, found, seen)


def defaults() -> dict[str, str | None]:
    saved = starting.settings()["default_models"]
    return {agent.name: saved.get(agent.name) for agent in harnesses.AGENTS}


async def save_default_models(ctx: Context, chosen: dict[str, str | None]) -> dict[str, str | None]:
    """Merged per tool: those not given keep theirs. ValueError for an unknown tool or model."""
    await asyncio.to_thread(starting.save_settings, {"default_models": chosen}, await ctx.instance.installed_tools())
    return await asyncio.to_thread(defaults)
