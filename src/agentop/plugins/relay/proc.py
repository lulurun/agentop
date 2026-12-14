"""Bounded child processes: every wait ends, and only processes Relay can prove are its own are signalled."""

import os
import signal
import subprocess
import tempfile

import psutil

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


def terminate_descendants(pid):
    """TERM what runs under `pid`, sparing the sandbox itself, whose exit would kill everything at once."""
    try:
        children = psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return
    for child in children:
        try:
            if child.name() != 'bwrap':
                child.terminate()
        except psutil.Error:
            continue


def describe(pid):
    """What is knowable of a process: its pid, age and command."""
    try:
        process = psutil.Process(pid)
        command = ' '.join(process.cmdline()) or process.name()
        return {'pid': pid, 'started': process.create_time(), 'command': printable(command)[:160]}
    except psutil.Error:
        return {'pid': pid, 'started': None, 'command': None}


def printable(text):
    return ''.join(c if c.isprintable() else ' ' for c in text)
