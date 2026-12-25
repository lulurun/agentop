"""Real child processes for tests of signalling: only these are ever signalled."""

import subprocess
import sys
import time

import psutil
import pytest

SLEEP = "import time; time.sleep(120)"
IGNORE_TERM = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(120)"


@pytest.fixture
def child():
    """spawn(code, *args) starts a python child, returning once it is ready; all are killed after the test."""
    started = []

    def spawn(code=SLEEP, *args):
        proc = subprocess.Popen([sys.executable, "-c", code, *args], stdout=subprocess.PIPE, text=True)
        started.append(proc)
        if args:
            # Right after the exec the command line can read empty for a moment.
            for _ in range(200):
                if psutil.Process(proc.pid).cmdline()[-len(args):] == list(args):
                    break
                time.sleep(0.01)
        if "ready" in code:
            assert proc.stdout.readline().strip() == "ready"
        return proc

    yield spawn
    for proc in started:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def running(proc) -> bool:
    """Still running after a moment: a signal sent just before is not yet acted on at once."""
    try:
        proc.wait(0.3)
    except subprocess.TimeoutExpired:
        return True
    return False


def elsewhere(started):
    """A start identity that is not the one given."""
    if isinstance(started, str):
        head, _, ticks = started.rpartition(":")
        return f"{head}:{int(ticks) + 1000}"
    return started - 3600
