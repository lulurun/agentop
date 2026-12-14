"""Audited scripts: a fixed argument list run under the Worker sandbox, with a durable record of what ran."""

import hashlib
import os
import re
import time
import uuid
from pathlib import Path

import psutil

from agentop.core import Projects

from . import confine, meter, relay

DEFAULT_SECONDS = 300
MAX_SECONDS = 3600
STORED_BYTES = 16 * 1024 * 1024
TAIL = 4000
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SYSTEM_PATH = '/usr/bin:/bin'


def environment(pairs):
    found = {}
    for pair in pairs:
        name, separator, value = pair.partition('=')
        if not separator or not ENV_NAME.fullmatch(name) or name in ('HOME', 'PATH') or '\0' in value:
            raise ValueError(f'--env takes NAME=VALUE, other than HOME and PATH: {name}')
        found[name] = value
    return found


def output_folder(project_name):
    # Hidden from every Worker, so a record cannot be rewritten by the code it describes.
    return Projects.meta_dir(project_name) / 'scripts'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def hashes(argv, cwd, roots):
    """The executable and every argument naming a file the Worker sandbox could change."""
    found = {argv[0]: digest(argv[0])}
    for value in argv[1:]:
        try:
            path = (cwd / value).resolve()
            if any(confine.within(path, root) for root in roots) and path.is_file():
                found[str(path)] = digest(path)
        except (OSError, ValueError):
            continue
    return found


def start(project, data, action, argv, *, cwd=None, timeout=DEFAULT_SECONDS, env=(), launched_by=None):
    """Admit one run and record it before it starts. Returns the record."""
    from .engine import actions, plan

    if data['run_state'] == 'closed':
        raise relay.Conflict('This project is closed')
    target = actions(plan(data)).get(action)
    if not target:
        raise relay.Conflict(f'No current action {action}')
    if not argv:
        raise ValueError('Give the command after --cmd')
    if any('\0' in a for a in argv):
        raise ValueError('An argument contains a NUL byte')
    if not 0 < timeout <= MAX_SECONDS:
        raise ValueError(f'--timeout must be 1 to {MAX_SECONDS} seconds')
    scoped = environment(env)
    confine.probe('codex')
    own = project.dir.resolve()
    cwd = Path(cwd or own)
    cwd = (cwd if cwd.is_absolute() else own / cwd).resolve()
    tree = next((t for t in data.get('worktrees', {}).values()
                 if t['state'] != 'removed' and confine.within(cwd, Path(t['path']))), None)
    roots = [Path(tree['path'])] if tree else confine.writable_roots(project, data)
    if not cwd.is_dir() or not any(confine.within(cwd, root) for root in roots):
        raise relay.Conflict(f'{cwd} is not a folder in the work areas')
    if os.sep in argv[0]:
        program = os.path.abspath(cwd / argv[0])
    else:
        program = next((str(Path(p) / argv[0]) for p in SYSTEM_PATH.split(':') if os.access(Path(p) / argv[0], os.X_OK)),
                       None)
    if not program or not Path(program).is_file():
        raise relay.Conflict(f'{argv[0]} is not a program the sandbox can see. Use a system program or its path')
    argv = [program, *argv[1:]]
    records = data.setdefault('scripts', {})
    sid = f'S{len(records) + 1}'
    attempt = next((w['id'] for w in data['workers'].values() if w['status'] == 'open' and w['plan'] == data['current_plan']
                    and w.get('action') == action), None)
    record = records[sid] = {
        'id': sid, 'launch_id': uuid.uuid4().hex, 'plan': data['current_plan'], 'action': action, 'attempt': attempt,
        'revision': plan(data).get('revision', 1), 'launched_by': launched_by, 'grant': None, 'argv': argv,
        'cwd': str(cwd), 'env': scoped, 'timeout': timeout, 'worktree': tree['id'] if tree else None,
        'executable': str(Path(program).resolve()), 'hashes': hashes(argv, cwd, roots), 'state': 'running',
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
            tree = data.get('worktrees', {}).get(record['worktree']) if record['worktree'] else None
            code, timed_out = confine.run_script(
                project, data, record['argv'], cwd=record['cwd'], timeout=record['timeout'], env=record['env'],
                worktree=tree, stdout=stdout, stderr=stderr)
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
    """A run whose launcher vanished has ended with it: the sandbox dies with its parent."""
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
