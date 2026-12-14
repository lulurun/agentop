"""One registered Git worktree per Worker attempt chain, with the repository's metadata read-only to the Worker.

The Worker commits into a private Git directory which borrows the repository's objects; Relay imports its HEAD.
"""

import fcntl
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from agentop import paths

from . import confine, gitops, meter, relay
from .gitops import git

INSIDE_GIT = f'{confine.RUN_INSIDE}/git'
SHA = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')
REF = re.compile(r'refs/[A-Za-z0-9._/-]+')
ACTIVE = ('reserved', 'ready')


def resolve(project, data, repo, base=None):
    """Check a requested repository and base commit. Read-only, so it can run outside the state lock."""
    path = Path(repo)
    path = (path if path.is_absolute() else project.dir / path).resolve()
    own = project.dir.resolve()
    check_registered(project, data, path)
    git_dir = path / '.git'
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise relay.Conflict(f'{path} is not the top of a Git repository with its own .git folder')
    confine.check_common_dir(git_dir)
    # Checking out runs these programs on the host, outside any sandbox.
    keys = git(None, 'config', '--file', str(git_dir / 'config'), '--name-only', '--list').splitlines()
    programs = ('filter.', 'include.', 'includeif.', 'core.alternaterefscommand', 'gc.recentobjectshook')
    if risky := [k for k in keys if k.lower().startswith(programs)]:
        raise relay.Conflict(f'{path} has repository config which runs or includes programs ({risky[0]}); '
                             'Relay will not check it out on the host')
    sha = git(path, 'rev-parse', '--verify', '--quiet', '--end-of-options', f'{base or "HEAD"}^{{commit}}',
              check=False)
    if not sha:
        raise relay.Conflict(f'{base or "HEAD"} is not a commit in {path}')
    return {'repo': str(path), 'base': sha, 'request': [repo, base], 'inside_project': path.is_relative_to(own)}


def check_registered(project, data, path):
    own = project.dir.resolve()
    if not any(confine.within(path, root) for root in confine.writable_roots(project, data)):
        raise relay.Conflict(f'{path} is outside the registered work areas. The owner can attach it with '
                             'agentop relay owner attach')
    if confine.within(path, own / '.project') or confine.within(path, own / confine.TREES):
        raise relay.Conflict(f'{path} is not a repository a worktree can be made from')


def reserve(data, project, worker, resolved):
    """Record the worktree before anything touches the repository."""
    check_registered(project, data, Path(resolved['repo']))
    wid = worker['id']
    record = {'id': wid, 'worker': wid, 'plan': worker['plan'], 'action': worker['action'], 'repo': resolved['repo'],
              'base': resolved['base'], 'exported': resolved['base'], 'state': 'reserved', 'created_at': time.time(),
              'branch': f'relay/{project.name}/{worker["plan"]}-{worker["action"] or "consult"}-{wid}',
              'path': str(project.dir.resolve() / confine.TREES / wid)}
    data.setdefault('worktrees', {})[wid] = record
    meter.event(data, 'worktree.reserved', worktree=wid, worker=wid, repo=record['repo'], base=record['base'],
                branch=record['branch'], path=record['path'])
    return record


def private_folder(project_name, record):
    return paths.state_dir() / 'protected' / project_name / record['id']


@contextmanager
def guarded(project_name, record):
    """One host Git operation on this worktree at a time: the broker, supervisor and service all export."""
    folder = private_folder(project_name, record)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / 'worktree.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield folder


def admin_dir(record):
    """The repository's metadata folder for this worktree, as its untouched .git file names it."""
    content = (Path(record['path']) / '.git').read_text()
    found = Path(content.removeprefix('gitdir: ').strip())
    common = Path(record['repo']) / '.git' / 'worktrees'
    if found.parent.resolve() != common.resolve():
        raise gitops.GitError(f'{record["path"]} is not a worktree of {record["repo"]}; inspect it')
    return found


def create(project_name, record):
    """Make the worktree, or adopt the one an interrupted launch left. Nothing existing is removed."""
    repo, path, branch = Path(record['repo']), Path(record['path']), record['branch']
    with guarded(project_name, record):
        confine.check_common_dir(repo / '.git')
        if (path / '.git').is_file():
            admin = admin_dir(record)
            if (admin / 'locked').exists() or git(path, 'symbolic-ref', '--short', 'HEAD', check=False) != branch:
                raise gitops.GitError(f'{path} is half made or on another branch; inspect it before retrying')
            return
        if os.path.lexists(path):
            raise gitops.GitError(f'{path} exists and is not this Worker\'s worktree; inspect it')
        gitops.wait_for_locks([repo / '.git' / f'refs/heads/{branch}.lock', repo / '.git' / 'config.lock'], repo)
        path.parent.mkdir(exist_ok=True)
        exists = git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}', check=False)
        git(repo, 'worktree', 'add', '--quiet', *((str(path), branch) if exists else
                                                  ('-b', branch, str(path), record['base'])))


def tip(record):
    confine.check_common_dir(Path(record['repo']) / '.git')
    return git(record['repo'], 'rev-parse', '--verify', f'refs/heads/{record["branch"]}')


def private_git(project_name, record):
    """The Git directory the Worker commits into, built only from the repository's own data.

    A Worker could leave links in an existing one, so Relay never writes into it: when the branch moved outside
    the Worker it is set aside, kept, and built again.
    """
    repo = Path(record['repo'])
    with guarded(project_name, record) as folder:
        private = folder / 'git'
        current = tip(record)
        if private.exists():
            if current == record['exported']:
                return private
            private.rename(folder / f'git.kept-{time.time_ns()}')
        building = Path(tempfile.mkdtemp(prefix='git-', dir=folder))
        fmt = git(repo, 'rev-parse', '--show-object-format')
        git(None, 'init', '--quiet', '--bare', '--template=', f'--object-format={fmt}', str(building))
        for key, value in (('core.bare', 'false'), ('core.logAllRefUpdates', 'true'),
                           *((k, git(repo, 'config', '--get', k, check=False)) for k in ('user.name', 'user.email'))):
            if value:
                git(None, 'config', '--file', str(building / 'config'), key, value)
        (building / 'objects' / 'info').mkdir(exist_ok=True)
        (building / 'objects' / 'info' / 'alternates').write_text(f'{repo / ".git" / "objects"}\n')
        refs = git(repo, 'for-each-ref', '--format=%(objectname) %(refname)')
        refs = [line for line in refs.splitlines() if line.split(' ', 1)[1] != f'refs/heads/{record["branch"]}']
        (building / 'packed-refs').write_text(''.join(f'{line}\n' for line in [*refs, f'{current} refs/heads/{record["branch"]}']))
        (building / 'HEAD').write_text(f'ref: refs/heads/{record["branch"]}\n')
        exclude = repo / '.git' / 'info' / 'exclude'
        if exclude.is_file():
            (building / 'info').mkdir(exist_ok=True)
            shutil.copyfile(exclude, building / 'info' / 'exclude')
        shutil.copyfile(admin_dir(record) / 'index', building / 'index')
        building.rename(private)
        return private


def _read(path):
    """A small Worker-written file, without following a final link or blocking on a pipe."""
    from .grants import read_regular

    return read_regular(path)[:4 * 1024 * 1024].decode(errors='replace')


def private_head(private):
    head = _read(private / 'HEAD').strip()
    if head.startswith('ref: '):
        ref = head.removeprefix('ref: ')
        if not REF.fullmatch(ref) or '..' in ref:
            raise gitops.GitError('The Worker\'s HEAD names an unusable ref')
        if os.path.lexists(private / ref):
            head = _read(private / ref).strip()
        else:
            head = next((line.split(' ')[0] for line in _read(private / 'packed-refs').splitlines()
                         if line.endswith(f' {ref}')), '')
    if not SHA.fullmatch(head):
        raise gitops.GitError('The Worker\'s HEAD is not a commit')
    return head


def export(project_name, record):
    """Import the Worker's HEAD into the recorded branch. Returns the branch tip; files are never touched."""
    repo, path, branch = Path(record['repo']), Path(record['path']), record['branch']
    with guarded(project_name, record) as folder:
        private = folder / 'git'
        if not private.is_dir():
            return record['exported']
        head, current = private_head(private), tip(record)
        # Unchanged by the Worker since the last import: a branch moved outside it stays where it is.
        if head in (current, record['exported']):
            return head
        admin = admin_dir(record)
        gitops.wait_for_locks([repo / '.git' / f'refs/heads/{branch}.lock', repo / '.git' / 'packed-refs.lock',
                               admin / 'index.lock', admin / 'HEAD.lock'], repo)
        # Fetched through a repository only Relay writes, so nothing in the Worker's config applies.
        with tempfile.TemporaryDirectory(prefix='export-', dir=folder) as clean:
            clean = Path(clean)
            git(None, 'init', '--quiet', '--bare', '--template=',
                f'--object-format={git(repo, "rev-parse", "--show-object-format")}', str(clean))
            (clean / 'objects' / 'info').mkdir(exist_ok=True)
            (clean / 'objects' / 'info' / 'alternates').write_text(
                f'{private / "objects"}\n{repo / ".git" / "objects"}\n')
            (clean / 'packed-refs').write_text(f'{head} refs/heads/export\n')
            git(repo, '-c', 'fetch.fsckObjects=true', 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head',
                str(clean), 'refs/heads/export')
        if git(repo, 'merge-base', '--is-ancestor', current, head, check=False) is None:
            git(repo, 'update-ref', f'refs/relay/{record["id"]}/previous-{current[:12]}', current)
        git(repo, 'update-ref', f'refs/heads/{branch}', head, current)
        git(path, 'reset', '--quiet', '--mixed')
        return head


def publish(project, wid):
    """Export outside the state lock, then record what moved or why it could not."""
    data = relay.load(project.name)
    record = data.get('worktrees', {}).get(wid)
    if not record or record['state'] != 'ready':
        return None
    error = head = None
    try:
        head = export(project.name, record)
    except (gitops.GitError, OSError, ValueError) as exc:
        error = str(exc)
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        record = data['worktrees'][wid]
        if error:
            if record.get('export_error') != error:
                record['export_error'] = error
                meter.event(data, 'worktree.export-failed', worktree=wid, reason=error)
        else:
            record.pop('export_error', None)
            if head != record['exported']:
                record['exported'] = head
                meter.event(data, 'worktree.exported', worktree=wid, commit=head, branch=record['branch'])
        relay.save(project.name, data)
    return error


def pending_cleanup(data, stopped):
    """Worktrees whose Worker is closed and stopped, and which nobody has taken over."""
    return [wid for wid, record in data.get('worktrees', {}).items() if record['state'] in ACTIVE
            and (worker := data['workers'].get(record['worker'])) and worker['status'] != 'open' and stopped(data, worker)]


def inspect(record):
    """Why the worktree must be kept, or None after removing a clean one. Ignored files count as work."""
    path = Path(record['path'])
    if not os.path.lexists(path):
        return None
    confine.check_common_dir(Path(record['repo']) / '.git')
    admin_dir(record)
    found = git(path, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching', '--ignore-submodules=all')
    if found:
        lines = found.splitlines()
        return f'{len(lines)} uncommitted, untracked or ignored entries, such as {lines[0].strip()}'
    # Without --force Git itself refuses a worktree with changes.
    git(record['repo'], 'worktree', 'remove', str(path))
    return None


def cleanup(project, stopped):
    for wid in pending_cleanup(relay.load(project.name), stopped):
        record = relay.load(project.name)['worktrees'][wid]
        state, reason = 'removed', None
        if os.path.lexists(record['path']):
            reason = publish(project, wid) if record['state'] == 'ready' else None
            try:
                if not reason:
                    with guarded(project.name, record):
                        reason = inspect(relay.load(project.name)['worktrees'][wid])
            except (gitops.GitError, OSError, ValueError) as exc:
                reason = str(exc)
            state = 'retained' if reason else 'removed'
        with relay.locked(project.name, bounded=False):
            data = relay.load(project.name)
            record = data['worktrees'][wid]
            if record['state'] not in ACTIVE or data['workers'][record['worker']]['status'] == 'open':
                continue
            record.update(state=state, cleaned_at=time.time(), **({'retained_reason': reason} if reason else {}))
            meter.event(data, f'worktree.{state}', worktree=wid, path=record['path'], branch=record['branch'],
                        **({'reason': reason} if reason else {}))
            relay.save(project.name, data)
