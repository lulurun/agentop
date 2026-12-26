"""Relay's own Git commands: bounded in time, never prompting, and never removing a lock."""

import os
import time

from . import errors, proc

TIMEOUT = 120
LOCK_WAIT_SECONDS = 10


class GitError(errors.Conflict):
    pass


class Locked(GitError):
    pass


def environment():
    return {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, 'GIT_TERMINAL_PROMPT': '0'}


def git(repo, *args, timeout=None, check=True):
    """Stripped stdout; None when `check` is off and Git says no."""
    where = ['-C', str(repo)] if repo else []
    code, out, err = proc.capture(['git', *where, *args], timeout=timeout or TIMEOUT, env=environment())
    if code is None:
        raise GitError(f'git {args[0]} did not finish within {timeout or TIMEOUT}s and was stopped.')
    if code:
        if not check:
            return None
        raise GitError(f'git {args[0]} failed: {proc.printable(err.decode(errors="replace").strip())[-500:]}')
    return out.decode(errors='replace').strip()


def wait_for_locks(locks, wait=LOCK_WAIT_SECONDS):
    """Wait a bounded time for Git to clear its locks."""
    deadline = time.monotonic() + wait
    while held := [path for path in locks if os.path.lexists(path)]:
        if time.monotonic() >= deadline:
            raise Locked(f'Git locks stayed busy for {wait:g}s: {", ".join(map(str, held))}.')
        time.sleep(0.1)
