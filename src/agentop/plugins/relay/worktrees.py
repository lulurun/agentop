"""One registered Git worktree per Worker attempt chain: the Worker's session starts in it and commits there."""

import os
import time
from pathlib import Path

from . import errors, gitops, meter, store
from .gitops import git

TREES = 'relay-worktrees'
ACTIVE = ('reserved', 'ready')


def resolve(project, data, repo, base=None):
    """Check a requested repository and base commit. Read-only, so it can run outside the state lock."""
    path = Path(repo)
    path = (path if path.is_absolute() else project.dir / path).resolve()
    check_location(project, path)
    git_dir = path / '.git'
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise errors.Conflict(f'{path} is not the top of a Git repository with its own .git folder')
    sha = git(path, 'rev-parse', '--verify', '--quiet', '--end-of-options', f'{base or "HEAD"}^{{commit}}',
              check=False)
    if not sha:
        raise errors.Conflict(f'{base or "HEAD"} is not a commit in {path}')
    return {'repo': str(path), 'base': sha, 'request': [repo, base],
            'inside_project': path.is_relative_to(project.dir.resolve())}


def check_location(project, path):
    """Relay's own records and other Workers' checkouts are not repositories to branch from."""
    own = project.dir.resolve()
    if path.is_relative_to(own / '.project') or path.is_relative_to(own / TREES):
        raise errors.Conflict(f'{path} is not a repository a worktree can be made from')


def reserve(data, project, worker, resolved):
    """Record the worktree before anything touches the repository."""
    check_location(project, Path(resolved['repo']))
    wid = worker['id']
    record = {'id': wid, 'worker': wid, 'plan': worker['plan'], 'action': worker['action'], 'repo': resolved['repo'],
              'base': resolved['base'], 'state': 'reserved', 'created_at': time.time(),
              'branch': f'relay/{project.name}/{worker["plan"]}-{worker["action"] or "consult"}-{wid}',
              'path': str(project.dir.resolve() / TREES / wid)}
    data.setdefault('worktrees', {})[wid] = record
    meter.event(data, 'worktree.reserved', worktree=wid, worker=wid, repo=record['repo'], base=record['base'],
                branch=record['branch'], path=record['path'])
    return record


def admin_dir(record):
    """The repository's metadata folder for this worktree, as its .git file names it."""
    content = (Path(record['path']) / '.git').read_text()
    found = Path(content.removeprefix('gitdir: ').strip())
    common = Path(record['repo']) / '.git' / 'worktrees'
    if found.parent.resolve() != common.resolve():
        raise gitops.GitError(f'{record["path"]} is not a worktree of {record["repo"]}; inspect it')
    return found


def create(record):
    """Make the worktree, or adopt the one an interrupted launch left. Nothing existing is removed."""
    repo, path, branch = Path(record['repo']), Path(record['path']), record['branch']
    if (path / '.git').is_file():
        admin_dir(record)
        if git(path, 'symbolic-ref', '--short', 'HEAD', check=False) != branch:
            raise gitops.GitError(f'{path} is on another branch; inspect it before retrying')
        return
    if os.path.lexists(path):
        raise gitops.GitError(f'{path} exists and is not this Worker\'s worktree; inspect it')
    gitops.wait_for_locks([repo / '.git' / f'refs/heads/{branch}.lock', repo / '.git' / 'config.lock'])
    path.parent.mkdir(exist_ok=True)
    exists = git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}', check=False)
    git(repo, 'worktree', 'add', '--quiet', *((str(path), branch) if exists else
                                              ('-b', branch, str(path), record['base'])))


def tip(record):
    return git(record['repo'], 'rev-parse', '--verify', f'refs/heads/{record["branch"]}')


def pending_cleanup(data, stopped):
    """Worktrees whose Worker is closed and stopped, and which nobody has taken over."""
    return [wid for wid, record in data.get('worktrees', {}).items() if record['state'] in ACTIVE
            and (worker := data['workers'].get(record['worker'])) and worker['status'] != 'open' and stopped(data, worker)]


def inspect(record):
    """Why the worktree must be kept, or None after removing a clean one. Ignored files count as work."""
    path = Path(record['path'])
    if not os.path.lexists(path):
        return None
    admin_dir(record)
    found = git(path, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching', '--ignore-submodules=all')
    if found:
        lines = found.splitlines()
        return f'{len(lines)} uncommitted, untracked or ignored entries, such as {lines[0].strip()}'
    # Without --force Git itself refuses a worktree with changes.
    git(record['repo'], 'worktree', 'remove', str(path))
    return None


def cleanup(project, data, stopped):
    """Remove the trees of ended Workers in `data`; each is read again before and after its Git work."""
    for wid in pending_cleanup(data, stopped):
        record = store.load(project.name)['worktrees'][wid]
        state, reason, head = 'removed', None, None
        try:
            head = tip(record)
        except (gitops.GitError, OSError):
            pass
        if os.path.lexists(record['path']):
            try:
                reason = inspect(record)
            except (gitops.GitError, OSError, ValueError) as exc:
                reason = str(exc)
            state = 'retained' if reason else 'removed'
        with store.locked(project.name, bounded=False):
            data = store.load(project.name)
            record = data['worktrees'][wid]
            if record['state'] not in ACTIVE or data['workers'][record['worker']]['status'] == 'open':
                continue
            record.update(state=state, cleaned_at=time.time(), **({'retained_reason': reason} if reason else {}),
                          **({'final_commit': head} if head else {}))
            meter.event(data, f'worktree.{state}', worktree=wid, path=record['path'], branch=record['branch'],
                        commit=head, **({'reason': reason} if reason else {}))
            store.save(project.name, data)
