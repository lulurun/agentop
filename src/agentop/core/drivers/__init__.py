"""One Driver per agent tool: what differs between tools while one runs, and how each keeps its conversations."""

from __future__ import annotations

from agentop.core.drivers.antigravity import AntigravityDriver
from agentop.core.drivers.base import Driver
from agentop.core.drivers.claude import ClaudeDriver
from agentop.core.drivers.codex import CodexDriver

_drivers: dict[str, Driver] = {d.name: d for d in (ClaudeDriver(), CodexDriver(), AntigravityDriver())}


def use(drivers: list[Driver]) -> None:
    """Make these the instances the core uses: agentclis gives its own, so a tool has one object everywhere."""
    _drivers.update({d.name: d for d in drivers})


def get(name: str) -> Driver | None:
    return _drivers.get(name)


def all() -> list[Driver]:
    return list(_drivers.values())
