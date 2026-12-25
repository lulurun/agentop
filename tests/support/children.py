"""Real child processes for tests of signalling: only these are ever signalled."""

import subprocess
import sys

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
