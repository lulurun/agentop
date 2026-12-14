"""Host-side Git: bounded, without the repository's hooks or monitors, and never removing a lock."""

import os
import time
from pathlib import Path

import psutil

from . import proc, relay

TIMEOUT = 120
LOCK_WAIT_SECONDS = 10
SAFE = ('-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'submodule.recurse=false',
        '-c', 'protocol.ext.allow=never')


class GitError(relay.Conflict):
    pass


class Locked(GitError):
    pass


def environment():
    return {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, 'GIT_TERMINAL_PROMPT': '0'}


def git(repo, *args, timeout=None, check=True):
    """Stripped stdout; None when `check` is off and Git says no."""
    where = ['-C', str(repo)] if repo else []
    code, out, err = proc.capture(['git', *SAFE, *where, *args], timeout=timeout or TIMEOUT, env=environment())
    if code is None:
        raise GitError(f'git {args[0]} did not finish within {timeout or TIMEOUT}s and was stopped. {lock_report(repo)}')
    if code:
        if not check:
            return None
        raise GitError(f'git {args[0]} failed: {proc.printable(err.decode(errors="replace").strip())[-500:]}')
    return out.decode(errors='replace').strip()


def holders(path, repo=None):
    """Processes with `path` open, else Git processes working inside the repository."""
    found, nearby = [], []
    for process in psutil.process_iter(['name']):
        try:
            if any(f.path == str(path) for f in process.open_files()):
                found.append(proc.describe(process.pid))
            elif repo and process.info['name'] == 'git' and Path(process.cwd()).is_relative_to(repo):
                nearby.append(proc.describe(process.pid))
        except (psutil.Error, OSError):
            continue
    return found, nearby


def describe_lock(path, repo=None):
    try:
        age = int(time.time() - os.lstat(path).st_mtime)
    except OSError:
        return f'{path} is gone'
    found, nearby = holders(path, repo)

    def show(entry):
        running = f', running {int(time.time() - entry["started"])}s' if entry['started'] else ''
        return f'pid {entry["pid"]}{running}: {entry["command"]}'

    if found:
        who = 'held by ' + '; '.join(map(show, found))
    elif nearby:
        who = 'holder not identified; Git processes in this repository: ' + '; '.join(map(show, nearby))
    else:
        who = 'no process found holding it'
    return (f'{path} is {age}s old, {who}. It is left in place: remove it only after checking that no Git process '
            'uses this repository.')


def lock_report(repo):
    if not repo:
        return ''
    git_dir = Path(repo) / '.git'
    return ' '.join(describe_lock(git_dir / name, repo) for name in ('index.lock', 'HEAD.lock')
                    if (git_dir / name).exists())


def wait_for_locks(locks, repo, wait=None):
    """Wait a bounded time for lock files to clear; report the holder otherwise."""
    deadline = time.monotonic() + (LOCK_WAIT_SECONDS if wait is None else wait)
    while held := [path for path in locks if os.path.lexists(path)]:
        if time.monotonic() >= deadline:
            raise Locked(' '.join(describe_lock(path, repo) for path in held))
        time.sleep(0.1)
