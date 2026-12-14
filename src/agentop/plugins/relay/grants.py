"""One-use owner grants for operations a protected Worker cannot do itself."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from . import confine, meter, relay

KINDS = ('push', 'deploy', 'restart', 'write')
DEFAULT_SECONDS = 900
MAX_SECONDS = 24 * 3600
EXECUTION_SECONDS = 600
OUTPUT_LIMIT = 4000
BOUND = ('kind', 'argv', 'cwd', 'source', 'target', 'files', 'project', 'plan', 'action', 'attempt', 'revision')


class Denied(relay.Conflict):
    pass


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def digest(grant):
    return hashlib.sha256(json.dumps({k: grant.get(k) for k in BOUND}, sort_keys=True).encode()).hexdigest()


def get(data, gid):
    if gid not in data.get('grants', {}):
        raise Denied(f'No grant {gid}')
    return data['grants'][gid]


def revision(data, pid):
    return data['plans'][pid].get('revision', 1)


def bound_files(grant, roots):
    """Hashes of the Worker-writable files an operation reads or runs."""
    found = {}
    if grant['kind'] == 'write':
        found[grant['source']] = sha(grant['source'])
        return found
    cwd = Path(grant['cwd'])
    for value in grant['argv']:
        path = (cwd / value).resolve()
        if any(confine.within(path, root) for root in roots) and path.is_file():
            found[str(path)] = sha(path)
    if grant['kind'] == 'push':
        # Repository config can run programs, so the approval binds it too.
        config = next((folder / '.git' / 'config' for folder in (cwd, *cwd.parents)
                       if any(confine.within(folder, root) for root in roots) and (folder / '.git').is_dir()), None)
        if config is None:
            raise Denied('Request a push from inside a repository in the work areas')
        found[str(config)] = sha(config)
    return found


def repository_config(grant):
    return next(path for path in grant['files'] if path.endswith(f'{os.sep}.git{os.sep}config'))


def request(data, project, worker, value, roots):
    """Record what a Worker wants done. A request grants nothing."""
    kind = value.get('kind')
    if kind not in KINDS:
        raise Denied(f'Choose --kind from {", ".join(KINDS)}')
    cwd = Path(str(value.get('cwd', ''))).resolve()
    if not any(confine.within(cwd, root) for root in roots):
        raise Denied('The working folder is outside the work areas')
    grant = {'kind': kind, 'argv': [], 'cwd': str(cwd), 'source': None, 'target': str(cwd), 'project': project.name,
             'plan': worker['plan'], 'action': worker.get('action'), 'attempt': worker['id'],
             'revision': revision(data, worker['plan'])}
    if kind == 'write':
        source = Path(str(value.get('source', ''))).resolve()
        target = Path(str(value.get('target', '')))
        if not source.is_file() or not any(confine.within(source, root) for root in roots):
            raise Denied('--source must be a file in the work areas')
        if not target.is_absolute() or not target.parent.is_dir() or target.is_symlink():
            raise Denied('--target must be an absolute path in an existing folder, not a link')
        target = target.parent.resolve() / target.name
        if target.is_dir() or target == project.dir.resolve() / '.project' / 'relay.json':
            raise Denied('--target is not a file Relay can write')
        grant.update(source=str(source), target=str(target))
    else:
        argv = value.get('argv')
        if not argv or not all(isinstance(a, str) and a and '\0' not in a for a in argv):
            raise Denied('Give the exact command after --')
        if kind == 'push' and argv[:2] != ['git', 'push']:
            raise Denied('A push grant runs "git push ..." only')
        program = shutil.which(argv[0]) if os.sep not in argv[0] else str((cwd / argv[0]).resolve())
        if not program or not Path(program).is_file():
            raise Denied(f'{argv[0]} is not a program')
        if os.sep not in argv[0] and any(confine.within(Path(program).resolve(), root) for root in roots):
            raise Denied(f'Name {argv[0]} by its path in the work areas')
        grant['argv'] = [program, *argv[1:]]
    grant['files'] = bound_files(grant, roots)
    if kind == 'push':
        # Shown to the owner with the command.
        config = repository_config(grant)
        grant['repository_config'] = Path(config).read_text(errors='replace')[:OUTPUT_LIMIT]
    grants = data.setdefault('grants', {})
    gid = f'G{len(grants) + 1}'
    grants[gid] = {'id': gid, **grant, 'digest': digest(grant), 'state': 'requested', 'requested_at': time.time()}
    meter.event(data, 'grant.requested', grant=gid, worker=worker['id'], operation=kind, digest=grants[gid]['digest'])
    return grants[gid]


def issue(data, gid, seconds):
    """Turn a request into a one-use grant. Only the owner command calls this."""
    grant = get(data, gid)
    if grant['state'] != 'requested':
        raise Denied(f'{gid} is {grant["state"]}')
    if not 0 < seconds <= MAX_SECONDS:
        raise ValueError(f'--expires must be 1 to {MAX_SECONDS} seconds')
    if digest(grant) != grant['digest']:
        raise Denied(f'{gid} changed since it was requested')
    if data['workers'][grant['attempt']]['status'] != 'open':
        raise Denied(f'{grant["attempt"]} is closed')
    now = time.time()
    grant.update(state='issued', issued_at=now, expires_at=now + seconds, execution_id=uuid.uuid4().hex,
                 issued_by='owner')
    meter.event(data, 'grant.issued', grant=gid, execution=grant['execution_id'], digest=grant['digest'],
                expires_at=grant['expires_at'])
    return grant


def refuse(data, gid):
    grant = get(data, gid)
    if grant['state'] not in ('requested', 'issued'):
        raise Denied(f'{gid} is {grant["state"]}')
    grant['state'] = 'denied'
    meter.event(data, 'grant.denied', grant=gid, reason='owner refused')
    return grant


def expire(data, now=None):
    for grant in data.get('grants', {}).values():
        if grant['state'] == 'issued' and (now or time.time()) >= grant['expires_at']:
            grant['state'] = 'expired'
            meter.event(data, 'grant.expired', grant=grant['id'], execution=grant['execution_id'])


def claim(data, project, worker, gid, roots):
    """Consume the grant before anything runs, so a crash or a second call cannot run it twice."""
    expire(data)
    grant = get(data, gid)
    reason = None
    if grant['state'] != 'issued':
        reason = f'{gid} is {grant["state"]}'
    elif data['run_state'] in ('closing', 'closed'):
        reason = f'{gid}: the project is closing'
    elif (grant['project'], grant['attempt'], grant['plan'], grant['action']) != (
            project.name, worker['id'], worker['plan'], worker.get('action')):
        reason = f'{gid} belongs to another attempt'
    elif grant['revision'] != revision(data, grant['plan']) or data['current_plan'] != grant['plan']:
        reason = f'{gid} was issued for an older plan revision'
    elif digest(grant) != grant['digest']:
        reason = f'{gid} does not match its approved digest'
    else:
        try:
            if bound_files(grant, roots) != grant['files']:
                reason = f'{gid}: a file changed after approval'
        except OSError:
            reason = f'{gid}: an approved file is missing'
    if reason:
        meter.event(data, 'grant.denied', grant=gid, worker=worker['id'], reason=reason)
        raise Denied(reason)
    grant.update(state='used', used_at=time.time())
    meter.event(data, 'grant.used', grant=gid, execution=grant['execution_id'], digest=grant['digest'])
    return dict(grant)


def execute(grant):
    """Run exactly the claimed operation outside the sandbox."""
    if grant['kind'] == 'write':
        return write(grant)
    env = {key: os.environ[key] for key in ('HOME', 'PATH', 'LANG', 'SSH_AUTH_SOCK', 'XDG_RUNTIME_DIR')
           if key in os.environ}
    if grant['kind'] != 'push':
        return run(grant['argv'], grant['cwd'], env)
    argv = list(grant['argv'])
    argv[1:1] = ['-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'protocol.ext.allow=never']
    with tempfile.TemporaryDirectory(prefix='agentop-push-') as private:
        try:
            env.update(private_repository(grant, Path(private)))
        except (OSError, ValueError) as exc:
            return {'exit': None, 'output': str(exc), 'output_sha256': None}
        return run(argv, grant['cwd'], env)


def read_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'{path} is not a regular file')
        return stream.read()


def private_repository(grant, private):
    """A git directory only Relay writes: the approved config and the repository's refs and objects.

    A Worker can still be writing in its repository, and git there would obey what it adds, such as `commondir`.
    """
    config = Path(repository_config(grant))
    folder = config.parent
    content = read_regular(config)
    if hashlib.sha256(content).hexdigest() != grant['files'][str(config)]:
        raise ValueError('The repository config changed after approval')
    (private / 'config').write_bytes(content)
    (private / 'refs').mkdir()
    for name in ('HEAD', 'packed-refs'):
        if (folder / name).exists():
            (private / name).write_bytes(read_regular(folder / name))
    for source, _, files in os.walk(folder / 'refs'):
        target = private / Path(source).relative_to(folder)
        target.mkdir(exist_ok=True)
        for name in files:
            (target / name).write_bytes(read_regular(Path(source) / name))
    return {'GIT_DIR': str(private), 'GIT_OBJECT_DIRECTORY': str(folder / 'objects'),
            'GIT_WORK_TREE': str(folder.parent)}


def run(argv, cwd, env):
    try:
        done = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=EXECUTION_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return {'exit': None, 'output': 'Timed out', 'output_sha256': None}
    except OSError as exc:
        return {'exit': None, 'output': str(exc), 'output_sha256': None}
    output = done.stdout + done.stderr
    return {'exit': done.returncode, 'output': output[-OUTPUT_LIMIT:].decode(errors='replace'),
            'output_sha256': hashlib.sha256(output).hexdigest()}


def write(grant):
    source = Path(grant['source'])
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        content = stream.read()
    if hashlib.sha256(content).hexdigest() != grant['files'][grant['source']]:
        return {'exit': 1, 'output': 'The source changed after approval', 'output_sha256': None}
    target = Path(grant['target'])
    if target.parent.resolve() != target.parent:
        return {'exit': 1, 'output': 'The target folder changed after approval', 'output_sha256': None}
    temporary = target.with_name(f'.{target.name}.{grant["execution_id"]}')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
        os.replace(temporary, target)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        return {'exit': 1, 'output': str(exc), 'output_sha256': None}
    return {'exit': 0, 'output': f'Wrote {target}', 'output_sha256': hashlib.sha256(content).hexdigest()}
