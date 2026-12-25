"""A dialogue's Host: the session in the dialogue's folder that the owner talks to."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from agentop import harnesses, ops
from agentop.core import Projects

from .texts import INSTRUCTIONS, WELCOME

HOST = "Host"
PREFERRED = ("codex", "claude")
_starting: dict[str, threading.Lock] = {}


def _write_instructions(folder: Path) -> None:
    """AGENTS.md and CLAUDE.md, unless there already: they are the owner's to edit."""
    agents = folder / "AGENTS.md"
    if not agents.exists():
        agents.write_text(f"# Host of this dialogue\n\n{INSTRUCTIONS}\n")
    claude = folder / "CLAUDE.md"
    if not claude.exists():
        claude.write_text("@AGENTS.md\n")


def _welcome() -> str:
    # One line: a prompt with newlines would be sent in parts.
    return (
        "You have just been started as this dialogue's Host in agentop; AGENTS.md in this folder says what that means. "
        f"Write the owner a short welcome, then \"You can ask me to:\" and a bulleted list of: {WELCOME}. "
        "Then wait for their request."
    )


def running(project: str, rows: list[dict]) -> dict | None:
    return next((r for r in rows if r.get("project") == project and r.get("display_name") == HOST
                 and r.get("status") in ("starting", "running")), None)


def ensure(project: str, rows: Callable[[], list[dict]]) -> str | None:
    """The id of the dialogue's running Host, or of one started now; None when no tool is installed. Raises OpsError."""
    # A dialogue's creation and "Open the Host" may ask together: the second waits, then finds the first's.
    with _starting.setdefault(project, threading.Lock()):
        return _ensure(project, rows())


def _ensure(project: str, rows: list[dict]) -> str | None:
    if found := running(project, rows):
        return found["id"]
    found = Projects.find(project)
    if found is None:
        raise ops.OpsError(f"No dialogue called {project}")
    available = [a.name for a in harnesses.installed(harnesses.AGENTS)]
    tool = next((t for t in PREFERRED if t in available), available[0] if available else None)
    if tool is None:
        return None
    _write_instructions(found.dir)
    started = ops.start(tool, str(found.dir), HOST, project=project)
    ops.first_prompt(started.name, _welcome(), HOST)
    return started.name


def tell(project: str, text: str) -> None:
    """Type a note into the Host, if it runs; a dialogue never fails over it."""
    try:
        ops.send(HOST, f"[agentop dialogue]\n{text}", project=project)
    except ops.OpsError:
        pass
