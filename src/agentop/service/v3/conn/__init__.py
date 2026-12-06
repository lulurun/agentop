"""What /conn tells about this connection's host: the agent CLIs it has, the models each lists, and each one's default model."""

from __future__ import annotations

import asyncio

from agentop import harnesses, cli_models, starting

from ..common.context import Context


async def installed(ctx: Context) -> list[str]:
    """The CLIs the catalogue marks installed, or else those found on the host."""
    catalogue = await asyncio.to_thread(cli_models.ready)
    entries = catalogue.get("tools", {})
    if any("installed" in entry for entry in entries.values() if isinstance(entry, dict)):
        return [agent.name for agent in harnesses.AGENTS if entries.get(agent.name, {}).get("installed")]
    return await ctx.instance.installed_tools()


def _tools(installed: list[str], seen: dict) -> list[dict]:
    """Each CLI with only the models it listed (none: its configured default), never the builtin ones."""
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
        for agent in harnesses.AGENTS
    ]


async def models(ctx: Context, refresh: bool = False) -> list[dict]:
    if refresh:
        # Joins a refresh already running (the service's start, another client's) instead of queueing one.
        await asyncio.to_thread(cli_models.wait_shared, cli_models.FIRST_READ_WAIT)
    found = await installed(ctx)
    seen = await asyncio.to_thread(starting.quotas, found)
    return await asyncio.to_thread(_tools, found, seen)


def default_models() -> dict[str, str | None]:
    saved = starting.settings()["default_models"]
    return {agent.name: saved.get(agent.name) for agent in harnesses.AGENTS}


async def save_default_models(ctx: Context, chosen: dict[str, str | None]) -> dict[str, str | None]:
    """Merged per CLI: those not given keep theirs. ValueError for an unknown CLI or model."""
    await asyncio.to_thread(starting.save_settings, {"default_models": chosen}, await installed(ctx))
    return await asyncio.to_thread(default_models)
