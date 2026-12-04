"""Persistent role instructions reloaded through project AGENTS.md and CLAUDE.md."""

import os
import tempfile
from pathlib import Path

from agentop import projects

FILES = {"paxton": "PAXTON_SKILL.md", "fox": "FOX_SKILL.md"}
BEGIN = "<!-- agentop:relay-rules begin: agentop rewrites this block -->"
END = "<!-- agentop:relay-rules end -->"
RULES = """## Project Relay roles

Before every request, including initialization, reopening, `/clear`, and context
compaction, identify your role and follow only its conditional section below.
Run `agentop project-relay status --json` from this
project and read `current_role`, which identifies the registered session, and
`folder`, the absolute project directory used to resolve the skill paths:

- `paxton`: read `<folder>/PAXTON_SKILL.md` completely and continue as Paxton. Recover the
  direction, draft, approved plan, run state and inbox. Route approved execution
  to Fox through Relay instead of doing the implementation yourself.
- `fox`: read `<folder>/FOX_SKILL.md` completely and continue as Fox. Recover the approved
  plan, tasks and recovery checkpoint before dispatching or deciding reports.
- `null`: you are a Worker or an external session. Follow your assigned task;
  do not load either role skill or take over Paxton or Fox.

Identify your role from the registered session, never just from the working
folder, a session title or an old prompt. Reload the same skill after every
context reset. The role files are agentop-managed; keep project-specific
requirements outside the managed rules block. The complete role guidance below
is persistent context, not a role assignment: only the section matching
`current_role` applies. If it is `null`, neither section applies. After a context
reset, recover from the matching skill and durable records before acting; do
not rely on remembered instructions or an earlier `oriented` flag.
"""


def body(role: str) -> str:
    return (Path(__file__).with_name("skills") / FILES[role]).read_text().strip()


def _with_rules(text: str) -> str:
    sections = '\n\n'.join(
        f'<project-relay-skill when-current-role="{role}">\n{body(role)}\n</project-relay-skill>'
        for role in FILES
    )
    block = f"{BEGIN}\n{RULES.strip()}\n\n{sections}\n{END}"
    start, end = text.find(BEGIN), text.find(END)
    if start >= 0 and end > start:
        return text[:start] + block + text[end + len(END):]
    return text.rstrip() + "\n\n" + block + "\n"


def _write(path: Path, text: str) -> None:
    try:
        if path.read_text() == text:
            return
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write(project: dict) -> None:
    """Refresh managed skills and rules while preserving the owner's instruction text."""
    if project.get("owner") != projects.RELAY:
        return
    folder = Path(project["folder"])
    for role, filename in FILES.items():
        _write(folder / filename, body(role) + "\n")
    agents = folder / "AGENTS.md"
    _write(agents, _with_rules(agents.read_text() if agents.exists() else f"# Project Relay: {project['name']}\n"))
    claude = folder / "CLAUDE.md"
    if not claude.exists():
        _write(claude, "@AGENTS.md\n")
    else:
        text = claude.read_text()
        if BEGIN in text or not any(line.strip() == "@AGENTS.md" for line in text.splitlines()):
            _write(claude, _with_rules(text))
