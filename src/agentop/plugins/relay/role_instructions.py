"""Version-gated generated role guidance and editable project memory."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from agentop import jsonfile
from agentop.core import Project

from .names import OWNER

FILES = {"paxton": "PAXTON_SKILL.md", "fox": "FOX_SKILL.md"}
BEGIN = "<!-- agentop:relay-rules begin: agentop rewrites this block -->"
END = "<!-- agentop:relay-rules end -->"
MANIFEST = "relay-instructions.json"
GUIDE = "PROJECT_GUIDE.md"
DISCUSSION = "DISCUSSION.md"
DISCUSSION_TEMPLATE = """# Track {n} discussion

The conversation behind this track's direction and plan, newest last: what the
owner asked, options weighed, recommendations, decisions and their reasons,
corrections, findings, experiment results and open questions. Start recording
here before a direction is approved, and keep going while it runs. Knowledge
and rules every future track needs go in PROJECT_GUIDE.md instead.
"""
GUIDE_TEMPLATE = """# Project guide

Project-wide knowledge only: what the project is, its rules, the owner's
preferences and flavor, conventions, and verified facts that every direction
needs. Paxton and Fox reread this guide after every context reset, so keep it
short, consolidated and current; rewrite entries rather than appending history.

Do not record steps, discussions, options, decisions about one direction or
plan, progress or logs here. Those belong in that track's
`track/<N>/DISCUSSION.md` (see `discussion` in `agentop relay status --json`).
Approved plans, task evidence and run controls stay in Relay records.
"""
RULES = """## Relay roles

Before every request, including initialization, reopening, `/clear`, and context
compaction, identify your role and follow only its conditional section below.
Read `PROJECT_GUIDE.md` from the project root on every initialization, reopening,
context clear or compaction, and before acting on a new request. Run
`agentop relay status --json` and read `current_role`, which identifies
the registered session. Resolve these relative files from the project root
(`folder` in status), including when your current directory is elsewhere:

- `paxton`: read `PAXTON_SKILL.md` completely and continue as Paxton. Recover the
  direction, current plan, run state and questions, and the discussion files
  listed under `discussion` in status. Route approved execution
  to Fox through Relay instead of doing the implementation yourself.
- `fox`: read `FOX_SKILL.md` completely and continue as Fox. Recover the approved
  plan, Workers, reports and questions before dispatching or deciding reports.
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
preferences and flavor in editable `PROJECT_GUIDE.md`; Paxton and Fox maintain
it as they learn the project. It holds only knowledge every direction needs.
Record the conversation, options, decisions, findings and progress of one
direction or plan in its `track/<N>/DISCUSSION.md`, even before the direction
is approved; status `discussion` gives the paths. Do not put project memory
into the generated files.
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
        f'<relay-skill when-current-role="{role}">\n{body(role)}\n</relay-skill>'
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
    return {"AGENTS.md": _with_rules("# Relay\n"), "CLAUDE.md": "@AGENTS.md\n",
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


def discussion(folder: Path) -> Path:
    """Create `<track>/<n>/DISCUSSION.md` if missing and return its path."""
    path = folder / DISCUSSION
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        _write(path, DISCUSSION_TEMPLATE.format(n=folder.name))
    return path


def _first_discussion(folder: Path) -> None:
    """A new project discusses its first direction in track/1 before any plan exists."""
    track = folder / "track"
    if not (track.is_dir() and any(p.name.isdigit() for p in track.iterdir())):
        discussion(track / "1")


def write(project: Project) -> None:
    """Install a changed packaged bundle once, preserving project memory in the guide."""
    if project.owner != OWNER:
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
        _first_discussion(folder)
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
        for heading in ('# Relay\n', f"# Relay: {project.name}\n"):
            if owner.startswith(heading):
                owner = owner[len(heading):]
                break
        section = _memory_section(filename, owner)
        if owner.strip() and section not in memory:
            memory += ('\n' if memory.endswith('\n') else '\n\n') + section
    _first_discussion(folder)
    _write(guide, memory)
    for filename, text in contents.items():
        _write(folder / filename, text)
    jsonfile.write_json_atomic(manifest, {'schema_version': 1, 'template_sha256': fingerprint})
