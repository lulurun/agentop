"""Which processes a case started, and ending the ones it left behind."""

import os
import signal
import time

import psutil

from tools.isolation import CASE_ENV


def marked(case: str) -> list[psutil.Process]:
    """Processes that inherited this case's environment, wherever they were reparented."""
    mine = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    found = []
    for process in psutil.process_iter():
        try:
            if process.pid not in mine and process.environ().get(CASE_ENV) == case and process.status() != psutil.STATUS_ZOMBIE:
                found.append(process)
        except psutil.Error:
            continue
    return found


def reap(case: str, seconds: float = 5.0) -> list[int]:
    """Terminate this case's leftover processes. Returns those that survived even SIGKILL."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for process in marked(case):
            try:
                process.send_signal(sig)
            except psutil.Error:
                pass
        deadline = time.monotonic() + seconds
        while marked(case) and time.monotonic() < deadline:
            time.sleep(0.1)
    return [p.pid for p in marked(case)]
