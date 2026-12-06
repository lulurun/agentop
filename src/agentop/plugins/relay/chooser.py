"""The chooser behind Relay's recommend: the model of a tier on the installed tool with the most quota left."""

from __future__ import annotations

from typing import Optional

from agentop import harnesses

# Near quota ties are broken in this order.
ORDER = ("codex", "claude", "antigravity")
# A tool this used is full, and goes last; otherwise use counts only in steps of CLEAR_LEAD.
FULL = 90.0
CLEAR_LEAD = 20.0
# What a tool that can't tell its quota is taken to have used.
UNKNOWN = 50.0


def _used(windows: Optional[list[dict]]) -> Optional[float]:
    return max(w["used_percent"] for w in windows) if windows else None


def choose(tier: str, installed: list[str], seen: dict[str, Optional[list[dict]]], order=ORDER, named_tool=None, named_model=None) -> dict:
    """{tool, model, why}: the tier's model on the tool with the most quota left, `order` breaking near ties."""
    if named_tool and named_model:
        return {"tool": named_tool, "model": named_model, "why": "named in the prompt"}
    pool = [named_tool] if named_tool else [n for n in installed]
    options = []
    for name in pool:
        agent = harnesses.get_agent(name)
        model = next((m for m in (agent.listed_models() if agent else ()) if m.tier == tier), None)
        if agent and (model or named_tool):
            options.append((name, model.id if model else None))
    if not options:
        name = named_tool or (installed[0] if installed else None)
        return {"tool": name, "model": None, "why": "no model of that tier: the tool's default"}

    def rank(option):
        used = _used(seen.get(option[0]))
        known = UNKNOWN if used is None else used
        position = order.index(option[0]) if option[0] in order else len(order)
        return (known >= FULL, int(known // CLEAR_LEAD), position)

    options.sort(key=rank)
    tool, model = options[0]

    def said(name):
        used = _used(seen.get(name))
        return f"{name} {'unknown' if used is None else f'at {used:.0f}%'}"

    if named_tool:
        why = f"{tier}: {tool} named in the prompt"
    elif len(options) == 1:
        why = f"{tier}: only {tool} has one"
    else:
        why = f"{tier}: " + ", ".join(said(n) for n, _ in options) + f", so {tool}"
    return {"tool": tool, "model": model, "why": why}
