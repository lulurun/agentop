"""Whether a process is the one agentop started, and signals sent only to it. See docs/0_12_02_dialogue.md 5.1."""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from enum import Enum

import psutil

# create_time is the start ticks plus the current boot time, which moves when the clock is set: a wall-clock
# start time is only a hint. Where /proc has them, the boot ID and start ticks are the identity.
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


def _proc_token(pid: int) -> str | None:
    """`proc:<boot id>:<start ticks>` from /proc, which no clock change moves; None where there is no /proc, or it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        # The name in parentheses may hold spaces and parentheses: the fields follow its last one.
        ticks = stat.rsplit(")", 1)[1].split()[19]
        return f"proc:{boot}:{int(ticks)}" if boot else None
    except (OSError, IndexError, ValueError):
        return None


def started_of(pid: int) -> str | float | None:
    """The start identity to save for a process just started: a /proc token, else its start time; None if unreadable."""
    token = _proc_token(pid)
    if token:
        return token
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _tail(argv: list[str], tail: tuple[str, ...]) -> bool:
    return bool(tail) and len(argv) >= len(tail) and tuple(argv[-len(tail):]) == tail


def _look(claim: Claim) -> tuple[Standing, psutil.Process | None]:
    pid, saved = claim.pid, claim.started
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return Standing.UNVERIFIABLE, None
    token = isinstance(saved, str) and saved.startswith("proc:")
    if saved is not None and not token and not _number(saved):
        return Standing.UNVERIFIABLE, None
    try:
        process = psutil.Process(pid)
        started = process.create_time()
        if process.status() == psutil.STATUS_ZOMBIE:
            return Standing.GONE, None
        if token:
            now = _proc_token(pid)
            if now is None:
                return Standing.UNVERIFIABLE, None
            return (Standing.VERIFIED, process) if now == saved else (Standing.REPLACED, None)
        if _number(saved) and abs(started - saved) <= START_TOLERANCE:
            return Standing.VERIFIED, process
        # No start time, or a wall-clock one that a clock change may have moved: the command line decides.
        argv = process.cmdline() if claim.argv_tail else []
        # A process on its way out reads an empty command line before it is a zombie.
        if claim.argv_tail and not argv and process.status() == psutil.STATUS_ZOMBIE:
            return Standing.GONE, None
    except psutil.NoSuchProcess:
        return Standing.GONE, None
    except psutil.Error:
        return Standing.UNVERIFIABLE, None
    if _tail(argv, claim.argv_tail):
        return Standing.VERIFIED, process
    # A start time that differs while another command line runs there: ours has ended. Without a start time, we cannot tell.
    return (Standing.REPLACED, None) if _number(saved) and argv else (Standing.UNVERIFIABLE, None)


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
        # Unverifiable here is a process just signalled, no longer readable as it exits: wait it out, never signal it.
        if found not in (Standing.VERIFIED, Standing.UNVERIFIABLE) or time.monotonic() >= deadline:
            return found
        time.sleep(poll)
