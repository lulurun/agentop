"""Version-gated generated role guidance and editable project memory."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from agentop import coordinator, jsonfile
from agentop.core import Project

FILES = {"paxton": "PAXTON_SKILL.md", "fox": "FOX_SKILL.md"}
BEGIN = "<!-- agentop:relay-rules begin: agentop rewrites this block -->"
END = "<!-- agentop:relay-rules end -->"
MANIFEST = "relay-instructions.json"
GUIDE = "PROJECT_GUIDE.md"
GUIDE_TEMPLATE = """# Project guide

Keep durable project rules, preferences and working habits here. Paxton and Fox
read this editable guide at initialization, reopening and after context resets.
Paxton keeps project-specific notes, memos, corrections, useful findings and
reminders worth retaining here, consolidating concise entries and distinguishing
verified facts from open questions. Do not scatter this memory into note files
or generated guidance; omit transient thoughts and logs.
Keep approved plans, task evidence and run controls in Relay records.
"""
RULES = """## Project Relay roles

Before every request, including initialization, reopening, `/clear`, and context
compaction, identify your role and follow only its conditional section below.
Read `PROJECT_GUIDE.md` from the project root on every initialization, reopening,
context clear or compaction, and before acting on a new request. Run
`agentop project-relay status --json` and read `current_role`, which identifies
the registered session. Resolve these relative files from the project root
(`folder` in status), including when your current directory is elsewhere:

- `paxton`: read `PAXTON_SKILL.md` completely and continue as Paxton. Recover the
  direction, draft, approved plan, run state and inbox. Route approved execution
  to Fox through Relay instead of doing the implementation yourself.
- `fox`: read `FOX_SKILL.md` completely and continue as Fox. Recover the approved
  plan, tasks and current recovery checkpoint before dispatching or deciding reports.
  Review reports and pursue eligible approved actions from durable Relay records.
  Clearing context is a token-saving optimization for Fox and
  requires no acknowledgement from another role.
- `null`: you are a Worker or an external session. Follow your assigned task;
  do not load either role skill or take over Paxton or Fox.

Identify your role from the registered session, never just from the working
folder, a session title or an old prompt. Reload the same skill after every
context reset. `AGENTS.md`, `CLAUDE.md`, `PAXTON_SKILL.md` and `FOX_SKILL.md`
are generated agentop guidance: agents must not edit them. Agentop updates them
only when its shipped instruction templates change. Keep durable project rules,
preferences and habits in editable `PROJECT_GUIDE.md`; Paxton and Fox maintain
it as they learn the project. Do not put project memory into the generated files.
The complete role guidance below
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
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    try:
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass


def bundle() -> dict[str, str]:
    return {"AGENTS.md": _with_rules("# Project Relay\n"), "CLAUDE.md": "@AGENTS.md\n",
            **{filename: body(role) + "\n" for role, filename in FILES.items()}}


def _owner_text(text: str, *, claude: bool = False) -> str:
    start, end = text.find(BEGIN), text.find(END)
    if (start >= 0) != (end >= 0) or (start >= 0 and end < start):
        raise ValueError("Cannot migrate malformed Relay instruction markers")
    if start >= 0:
        text = text[:start] + text[end + len(END):]
    if claude:
        text = ''.join(line for line in text.splitlines(keepends=True) if line.strip() != '@AGENTS.md')
    return text


def _memory_section(filename: str, owner: str) -> str:
    digest = hashlib.sha256(json.dumps([filename, owner]).encode()).hexdigest()
    marker = f'<!-- agentop:relay-owner {filename} {digest} -->'
    scope = ('Claude Code-specific guidance; other agents must not adopt these instructions.\n\n'
             if filename == 'CLAUDE.md' else '')
    return f'{marker}\n## Preserved from {filename}\n\n{scope}{owner}'


def write(project: Project) -> None:
    """Install a changed packaged bundle once, preserving project memory in the guide."""
    if project.owner != coordinator.RELAY:
        return
    folder = project.dir
    manifest = folder / '.project' / MANIFEST
    contents = bundle()
    fingerprint = hashlib.sha256(json.dumps(contents, sort_keys=True).encode()).hexdigest()
    try:
        installed = json.loads(manifest.read_text())
    except FileNotFoundError:
        installed = {}
    if not isinstance(installed, dict) or installed.get('schema_version', 1) != 1:
        raise ValueError("Unsupported Relay instruction manifest")
    guide = folder / GUIDE
    if installed.get('template_sha256') == fingerprint:
        if not guide.exists():
            _write(guide, GUIDE_TEMPLATE)
        return
    memory = guide.read_text() if guide.exists() else GUIDE_TEMPLATE
    for filename in ('AGENTS.md', 'CLAUDE.md'):
        path = folder / filename
        if not path.exists():
            continue
        text = path.read_text()
        if text == contents[filename]:
            continue
        owner = _owner_text(text, claude=filename == 'CLAUDE.md')
        for heading in ('# Project Relay\n', f"# Project Relay: {project.name}\n"):
            if owner.startswith(heading):
                owner = owner[len(heading):]
                break
        section = _memory_section(filename, owner)
        if owner.strip() and section not in memory:
            memory += ('\n' if memory.endswith('\n') else '\n\n') + section
    _write(guide, memory)
    for filename, text in contents.items():
        _write(folder / filename, text)
    jsonfile.write_json_atomic(manifest, {'schema_version': 1, 'template_sha256': fingerprint})
