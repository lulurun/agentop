"""Each plan's documents under track/, written from the records."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from . import quotes, records, role_instructions, snapshot, telemetry


def _direction(pid, direction):
    return f'# {pid}\n\n## Direction\n\n{direction}\n'


def _plan_document(pid, milestones):
    lines = [f'# {pid} plan\n']
    for m in milestones:
        lines.append(f'\n## {m["id"]}: {m["title"]}\n')
        for a in m['actions']:
            lines.append(f'\n### {a["id"]}: {a["title"]} [{a["status"]}]\n\n{a["goal"]}\n')
            lines.extend(f'- {c}\n' for c in a['acceptance'])
    return ''.join(lines)


def _executions(pid, entries):
    return '\n\n'.join(f'## {heading}\n\n```json\n{json.dumps(quotes.record(record), indent=2)}\n```' for heading, record in entries)


def render(project, data, memory=None):
    """Write each plan's documents. With `memory`, only those whose inputs or file changed since it saw them."""
    workers = {}
    for w in data['workers'].values():
        workers.setdefault(w['plan'], []).append(w)
    memory = {} if memory is None else memory
    for pid, p in data['plans'].items():
        folder = project.dir / 'track' / pid[1:]
        folder.mkdir(parents=True, exist_ok=True)
        role_instructions.discussion(folder)
        entries = [[f'{w["id"]} {w["action"]}', w] for w in workers.get(pid, ())]
        entries.extend([f'{a["id"]} closed as {a["status"]}', a['closure']]
                       for a in records.actions(p).values() if a.get('closure', {}).get('authorization'))
        for name, inputs, build in (('DIRECTION.md', p['direction'], _direction),
                                    ('PLAN.md', p['milestones'], _plan_document),
                                    ('EXECUTIONS.md', entries, _executions)):
            path = folder / name
            seen = memory.get(path)
            if seen and seen[1] and seen[0] == inputs and seen[1] == telemetry.file_stamp(path):
                continue
            stamp = write_text(path, build(pid, inputs))
            memory[path] = snapshot.copy(inputs), stamp


def write_text(path, text):
    """Replace a generated document whole, as the Progress Viewer reads it without the lock. Returns its stamp."""
    stamp = telemetry.file_stamp(path)
    if stamp and path.read_text() == text:
        return stamp
    # A linked document stays a link.
    target = Path(os.path.realpath(path))
    # Not mkstemp, which would make the document private whatever the umask.
    tmp = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        with tmp.open('x') as stream:
            stream.write(text)
        if target.exists():
            tmp.chmod(target.stat().st_mode & 0o7777)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return telemetry.file_stamp(path)
