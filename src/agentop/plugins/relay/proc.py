"""Bounded child processes: every wait ends, and only processes Relay can prove are its own are signalled."""

import os
import signal
import subprocess
import tempfile

GRACE_SECONDS = 5


def stop_group(process, grace=GRACE_SECONDS):
    """TERM, then KILL, the group led by an unreaped child of ours."""
    for number, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, None)):
        try:
            os.killpg(process.pid, number)
        except ProcessLookupError:
            break
        if wait:
            try:
                process.wait(wait)
            except subprocess.TimeoutExpired:
                pass
    process.wait()


def run(argv, *, timeout, stdout, stderr, cwd=None, env=None, grace=GRACE_SECONDS):
    """(exit code, timed out). The child leads its own group, which is stopped with it on timeout."""
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                               start_new_session=True)
    try:
        return process.wait(timeout), False
    except subprocess.TimeoutExpired:
        stop_group(process, grace)
        return None, True
    except BaseException:
        stop_group(process, 0)
        raise


def capture(argv, *, timeout, cwd=None, env=None):
    """(exit code or None on timeout, stdout, stderr). Files, so a surviving grandchild cannot hold the wait open."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        code, _ = run(argv, timeout=timeout, stdout=out, stderr=err, cwd=cwd, env=env)
        out.seek(0)
        err.seek(0)
        return code, out.read(), err.read()


def printable(text):
    return ''.join(c if c.isprintable() else ' ' for c in text)
