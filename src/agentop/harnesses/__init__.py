"""Each agent tool's harness, one module per tool and the one place for its differences; registered as the core's.

Which are installed, and the models each lists, is the catalogue's (catalogue.py), which `agentop serve` fills first.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Optional

from agentop import skills
from agentop.core import harness as core_harness
from agentop.harnesses import catalogue
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.base import Harness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness

LOG = logging.getLogger(__name__)

# The tool used when none is named.
DEFAULT = "claude"

# Order matters: more specific entries first
AGENTS: list[Harness] = [
    ClaudeHarness(),
    CodexHarness(),
    AntigravityHarness(),
]
core_harness.register(*AGENTS)


class NoAgentTools(RuntimeError):
    pass


def get_agent(name: str) -> Optional[Harness]:
    """Return the registered agent with the given name, or None."""
    return next((a for a in AGENTS if a.name == name), None)


def quotas(names: Iterable[str]) -> dict[str, Optional[list[dict]]]:
    """Each named tool's quota windows as dicts, or None where the tool can't tell."""
    found = {}
    for name in names:
        agent = get_agent(name)
        try:
            windows = agent.quota() if agent else None
        except Exception:
            windows = None
        found[name] = [{"name": w.name, "used_percent": w.used_percent, "resets_at": w.resets_at}
                       for w in windows] if windows else None
    return found


def names() -> list[str]:
    """The tools' names, as the CLI and the API take them."""
    return [a.name for a in AGENTS]


def installed(agents: Iterable[Harness] | None = None) -> list[Harness]:
    """The tools the catalogue found on this host, each with its `executable`. Raises catalogue.NotSetUp without one."""
    tools = catalogue.load().get("tools")
    if tools is None:
        raise catalogue.NotSetUp()
    found = []
    for agent in AGENTS if agents is None else agents:
        entry = tools.get(agent.name)
        if isinstance(entry, dict) and entry.get("installed"):
            agent.executable = entry.get("executable") or agent.executable
            found.append(agent)
    return found


def prepare() -> list[Harness]:
    """The installed tools, after installing or updating agentop's skills for each. Raises NoAgentTools for none."""
    tools = installed()
    if not tools:
        wanted = ", ".join(f"{a.name} ({a.binary})" for a in AGENTS)
        raise NoAgentTools(f"No agent tool found on this host's PATH. Install at least one of: {wanted}, "
                           "then run `agentop harness-catalogue refresh`.")
    LOG.info("Agent tools: %s", ", ".join(a.name for a in tools))
    for agent in tools:
        root = agent.skills_dir()
        if root is None:
            continue
        try:
            results = skills.install(root)
        except OSError as e:
            # Sessions still work without the skills.
            LOG.warning("Could not install skills for %s in %s: %s", agent.name, root, e)
            continue
        for r in results:
            if r.action == skills.SKIPPED:
                LOG.warning("Skill %s not installed for %s: %s is not agentop's copy", r.name, agent.name, r.path)
            elif r.action in (skills.INSTALLED, skills.UPDATED):
                LOG.info("Skill %s %s for %s in %s", r.name, r.action, agent.name, r.path)
    return tools
