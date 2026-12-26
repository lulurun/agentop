"""Version-gated generated role guidance and editable project memory."""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from agentop import jsonfile
from agentop.core import Project

from . import records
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

At startup, reopening, after `/clear` or context compaction, and before acting on
a new request, establish your role from Relay's registration, never from the
folder, a session title or an old prompt: run `agentop relay status --json` and
read `current_role` and `folder` (the project root; resolve these files there).

- `paxton`: read `PROJECT_GUIDE.md` and `PAXTON_SKILL.md` completely. Recover
  from Relay records and continue as Paxton.
- `fox`: read `PROJECT_GUIDE.md` and `FOX_SKILL.md` completely. Recover from
  Relay records and continue as Fox.
- `null`, and this conversation's Relay assignment says `You are Worker W…`: you
  are that Worker. Your responsibility is its brief, result path and report
  command; `PROJECT_GUIDE.md` has the project's rules, and Paxton and Fox
  coordinate the project.
- Anything else, including a failed status command: you are a session outside
  Relay's roles. Do what your user asks; the Relay records here describe other
  sessions' work.

When you are about to do an operation, or it failed with a symptom, search
`WORKAROUNDS.md` in the project root for that operation or error if the file
exists, and read only what matches. It is not needed at startup or after a
reset, and a missing file is normal.

Workers and coordinators are ordinary sessions of their agent CLIs. What they may
do is what the owner's CLI configuration allows; Relay adds no restriction of its
own.

`AGENTS.md`, `CLAUDE.md`, `PAXTON_SKILL.md` and `FOX_SKILL.md` are regenerated
by agentop, so edits there are overwritten. Paxton and Fox keep project-wide
rules, preferences and verified facts in editable `PROJECT_GUIDE.md`, and the
discussion, decisions and progress of one direction in its
`track/<N>/DISCUSSION.md` (`discussion` in status), from before it is approved.
"""


def body(role: str) -> str:
    return (Path(__file__).with_name("skills") / FILES[role]).read_text().strip()


def _with_rules(text: str) -> str:
    block = f"{BEGIN}\n{RULES.strip()}\n{END}"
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
    if (start >= 0) != (end >= 0) or (start >= 0 and end < start) or text.count(BEGIN) > 1 or text.count(END) > 1:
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


def mark_refreshed(data, role, via):
    """Record that a role started a new session or ran a command after an upgrade asked it to reread."""
    record = data.get('upgrade')
    entry = record and record.get('roles', {}).get(role)
    if not entry or entry.get('state') not in ('requested', 'restarting'):
        return
    session = data['roles'].get(role, {}).get('session')
    entry.update(state='completed', via=via, session=session, at=time.time())
    records.event(data, 'role.upgrade-completed', role=role, session=session, via=via, upgrade=record['id'])
