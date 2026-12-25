"""Whether a process is the one agentop started, and signals sent only to it. See docs/0_06_security.md."""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from enum import Enum

import psutil

# create_time is boot time plus clock ticks, and the boot time it adds drifts by a second or so when the clock is set.
START_TOLERANCE = 2.0


class Standing(str, Enum):
    VERIFIED = "verified"  # the process agentop started
    GONE = "gone"  # nothing runs at the PID, or it is a zombie
    REPLACED = "replaced"  # another process holds the PID: the one agentop started has ended
    UNVERIFIABLE = "unverifiable"  # cannot tell: no start time to compare, malformed record, or no access


@dataclass(frozen=True)
class Claim:
    """A process agentop says it started: its PID, its start time, and for records without one, its command line."""

    pid: object
    started: object = None
    argv_tail: tuple[str, ...] = ()


def started_of(pid: int) -> float | None:
    """The start time to save for a process just started, or None if it cannot be read."""
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _look(claim: Claim) -> tuple[Standing, psutil.Process | None]:
    pid = claim.pid
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return Standing.UNVERIFIABLE, None
    if claim.started is not None and not _number(claim.started):
        return Standing.UNVERIFIABLE, None
    try:
        process = psutil.Process(pid)
        started = process.create_time()
        if process.status() == psutil.STATUS_ZOMBIE:
            return Standing.GONE, None
        if claim.started is not None:
            same = abs(started - claim.started) <= START_TOLERANCE
            return (Standing.VERIFIED, process) if same else (Standing.REPLACED, None)
        if not claim.argv_tail:
            return Standing.UNVERIFIABLE, None
        argv = process.cmdline()
    except psutil.NoSuchProcess:
        return Standing.GONE, None
    except psutil.Error:
        return Standing.UNVERIFIABLE, None
    # Only for a record with no start time: the command line is then the one evidence that the process is ours.
    n = len(claim.argv_tail)
    if len(argv) >= n and tuple(argv[-n:]) == claim.argv_tail:
        return Standing.VERIFIED, process
    return Standing.UNVERIFIABLE, None


def standing(claim: Claim) -> Standing:
    return _look(claim)[0]


def _send(claim: Claim, sig: int) -> Standing:
    """Signal the process if it is verified at this moment. A pidfd, where there is one, keeps the PID from changing hands after the check."""
    fd = None
    if hasattr(os, "pidfd_open") and isinstance(claim.pid, int) and claim.pid > 1:
        try:
            fd = os.pidfd_open(claim.pid)
        except ProcessLookupError:
            return Standing.GONE
        except OSError:
            fd = None
    try:
        found, process = _look(claim)
        if found is not Standing.VERIFIED:
            return found
        try:
            if fd is not None:
                signal.pidfd_send_signal(fd, sig)
            else:
                # psutil rechecks the start time it read when it made `process`.
                process.send_signal(sig)
        except (ProcessLookupError, psutil.NoSuchProcess):
            return Standing.GONE
        except (PermissionError, psutil.AccessDenied):
            return Standing.UNVERIFIABLE
        return Standing.VERIFIED
    finally:
        if fd is not None:
            os.close(fd)


def terminate(claim: Claim, *, grace: float = 5.0, kill_wait: float = 2.0, poll: float = 0.05) -> Standing:
    """SIGTERM, then SIGKILL after `grace`, each sent only while the claim is verified.

    Returns GONE once it has ended (or was already gone), REPLACED if another process took its PID,
    UNVERIFIABLE if it was never shown to be ours, and VERIFIED if it is still running.
    """
    first = _send(claim, signal.SIGTERM)
    if first is not Standing.VERIFIED:
        return first
    waited = _wait_gone(claim, grace, poll)
    if waited is not Standing.VERIFIED:
        return waited
    killed = _send(claim, getattr(signal, "SIGKILL", signal.SIGTERM))
    if killed is not Standing.VERIFIED:
        return killed
    return _wait_gone(claim, kill_wait, poll)


def _wait_gone(claim: Claim, seconds: float, poll: float) -> Standing:
    deadline = time.monotonic() + seconds
    while True:
        found = standing(claim)
        if found is not Standing.VERIFIED or time.monotonic() >= deadline:
            return found
        time.sleep(poll)
