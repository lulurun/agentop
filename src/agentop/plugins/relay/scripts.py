"""Recorded scripts: a fixed argument list run on the host, with a durable record of what ran and its output."""

import hashlib
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import psutil

from agentop.core import Projects

from . import errors, meter, proc
from .records import actions, plan

DEFAULT_SECONDS = 300
MAX_SECONDS = 3600
STORED_BYTES = 16 * 1024 * 1024
TAIL = 4000
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def environment(pairs):
    found = {}
    for pair in pairs:
        name, separator, value = pair.partition('=')
        if not separator or not ENV_NAME.fullmatch(name) or '\0' in value:
            raise ValueError(f'--env takes NAME=VALUE: {name}')
        found[name] = value
    return found


def output_folder(project_name):
    return Projects.meta_dir(project_name) / 'scripts'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def hashes(argv, cwd):
    """The executable and every argument naming a file."""
    found = {argv[0]: digest(argv[0])}
    for value in argv[1:]:
        try:
            path = (cwd / value).resolve()
            if path.is_file():
                found[str(path)] = digest(path)
        except (OSError, ValueError):
            continue
    return found


def start(project, data, action, argv, *, cwd=None, timeout=DEFAULT_SECONDS, env=(), launched_by=None):
    """Admit one run and record it before it starts. Returns the record."""
    if data['run_state'] == 'closed':
        raise errors.Conflict('This project is closed')
    target = actions(plan(data)).get(action)
    if not target:
        raise errors.Conflict(f'No current action {action}')
    if not argv:
        raise ValueError('Give the command after --cmd')
    if any('\0' in a for a in argv):
        raise ValueError('An argument contains a NUL byte')
    if not 0 < timeout <= MAX_SECONDS:
        raise ValueError(f'--timeout must be 1 to {MAX_SECONDS} seconds')
    scoped = environment(env)
    own = project.dir.resolve()
    cwd = Path(cwd or own)
    cwd = (cwd if cwd.is_absolute() else own / cwd).resolve()
    tree = next((t for t in data.get('worktrees', {}).values()
                 if t['state'] != 'removed' and cwd.is_relative_to(Path(t['path']))), None)
    if not cwd.is_dir():
        raise errors.Conflict(f'{cwd} is not a folder')
    program = os.path.abspath(cwd / argv[0]) if os.sep in argv[0] else shutil.which(argv[0])
    if not program or not Path(program).is_file():
        raise errors.Conflict(f'{argv[0]} is not a program on PATH. Give its path')
    argv = [program, *argv[1:]]
    records = data.setdefault('scripts', {})
    sid = f'S{len(records) + 1}'
    attempt = next((w['id'] for w in data['workers'].values() if w['status'] == 'open' and w['plan'] == data['current_plan']
                    and w.get('action') == action), None)
    record = records[sid] = {
        'id': sid, 'launch_id': uuid.uuid4().hex, 'plan': data['current_plan'], 'action': action, 'attempt': attempt,
        'revision': plan(data).get('revision', 1), 'launched_by': launched_by, 'grant': None, 'argv': argv,
        'cwd': str(cwd), 'env': scoped, 'timeout': timeout, 'worktree': tree['id'] if tree else None,
        'executable': str(Path(program).resolve()), 'hashes': hashes(argv, cwd), 'state': 'running',
        'started_at': time.time(), 'runner': {'pid': os.getpid(), 'started': psutil.Process().create_time()},
    }
    meter.event(data, 'script.started', script=sid, launch=record['launch_id'], action=action,
                executable_sha256=record['hashes'][argv[0]])
    return record


def run(project, data, record):
    """Run the recorded command outside the state lock. Returns the fields which complete its record."""
    folder = output_folder(project.name)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    out, err = folder / f'{record["id"]}.stdout', folder / f'{record["id"]}.stderr'
    result = {'exit': None, 'timed_out': False}
    try:
        with out.open('xb') as stdout, err.open('xb') as stderr:
            code, timed_out = proc.run(record['argv'], cwd=record['cwd'], timeout=record['timeout'],
                                       env={**os.environ, **record['env']}, stdout=stdout, stderr=stderr)
        result.update(state='finished', exit=code, timed_out=timed_out)
    except (OSError, ValueError) as exc:
        result.update(state='failed', error=str(exc))
    for name, path in (('stdout', out), ('stderr', err)):
        if not path.exists():
            continue
        size = path.stat().st_size
        result[name] = {'path': str(path), 'sha256': digest(path), 'bytes': size, 'truncated': size > STORED_BYTES}
        if size > STORED_BYTES:
            os.truncate(path, STORED_BYTES)
    changed = []
    for path, before in record['hashes'].items():
        try:
            if digest(path) != before:
                changed.append(path)
        except OSError:
            changed.append(path)
    result['changed_during_run'] = changed
    result['ended_at'] = time.time()
    return result


def finish(data, sid, result):
    record = data['scripts'][sid]
    record.update(result)
    meter.event(data, 'script.finished', script=sid, launch=record['launch_id'], state=record['state'],
                exit=record['exit'], timed_out=record['timed_out'],
                stdout_sha256=record.get('stdout', {}).get('sha256'), stderr_sha256=record.get('stderr', {}).get('sha256'))
    return record


def tail(record, name):
    """The end of a stored output, without control characters a terminal would act on."""
    path = record.get(name, {}).get('path')
    if not path:
        return ''
    with Path(path).open('rb') as stream:
        stream.seek(max(0, stream.seek(0, 2) - TAIL))
        text = stream.read().decode(errors='replace')
    return ''.join(c if c.isprintable() or c in '\n\t' else ' ' for c in text)


def reconcile(data):
    """A run whose launcher vanished is recorded as interrupted; its outcome is unknown."""
    for record in data.get('scripts', {}).values():
        if record['state'] != 'running':
            continue
        runner = record['runner']
        try:
            alive = psutil.Process(runner['pid']).create_time() == runner['started']
        except psutil.Error:
            alive = False
        if not alive:
            record.update(state='interrupted', ended_at=time.time(), exit=None, timed_out=False)
            meter.event(data, 'script.interrupted', script=record['id'], launch=record['launch_id'])
