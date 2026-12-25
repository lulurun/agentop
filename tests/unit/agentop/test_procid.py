import os
import signal
import time

import psutil
import pytest

from agentop import procid
from agentop.procid import Claim, Standing
from tests.support.children import IGNORE_TERM, elsewhere, running


REAL_PROCESS = psutil.Process


def claim_of(proc, **fields):
    return Claim(proc.pid, procid.started_of(proc.pid), **fields)


def test_a_process_with_its_start_time_is_verified(child):
    proc = child()
    assert procid.standing(claim_of(proc)) is Standing.VERIFIED


def test_a_pid_with_another_start_time_is_replaced(child):
    proc = child()
    assert procid.standing(Claim(proc.pid, elsewhere(procid.started_of(proc.pid)))) is Standing.REPLACED


def test_a_pid_nothing_runs_at_is_gone(child):
    proc = child()
    claim = claim_of(proc)
    proc.kill()
    proc.wait()
    assert procid.standing(claim) is Standing.GONE


def test_an_exited_child_not_yet_reaped_is_gone(child):
    proc = child()
    claim = claim_of(proc)
    proc.kill()
    for _ in range(200):
        if psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE:
            break
        time.sleep(0.01)
    assert procid.standing(claim) is Standing.GONE


@pytest.mark.parametrize("pid", [None, "123", True, 0, 1, -5, 1.5, [2]])
def test_a_malformed_pid_is_unverifiable(pid):
    assert procid.standing(Claim(pid, 1.0)) is Standing.UNVERIFIABLE


@pytest.mark.parametrize("started", ["yesterday", True, 0, -1.0, [1.0]])
def test_a_malformed_start_time_is_unverifiable(child, started):
    assert procid.standing(Claim(child().pid, started)) is Standing.UNVERIFIABLE


def test_a_record_with_no_start_time_nor_command_line_is_unverifiable(child):
    assert procid.standing(Claim(child().pid)) is Standing.UNVERIFIABLE


def test_without_a_start_time_the_command_line_can_verify(child):
    proc = child("import time; time.sleep(120)", "-m", "some.runner", "folder")
    assert procid.standing(Claim(proc.pid, None, ("-m", "some.runner", "folder"))) is Standing.VERIFIED


@pytest.mark.parametrize("tail", [("-m", "some.runner", "other"), ("some.runner", "folder", "x"), ("folder",)[1:] + ("nothing",)])
def test_without_a_start_time_another_command_line_is_not_verified(child, tail):
    proc = child("import time; time.sleep(120)", "-m", "some.runner", "folder")
    assert procid.standing(Claim(proc.pid, None, tail)) is Standing.UNVERIFIABLE


def test_a_name_inside_another_argument_does_not_match(child):
    proc = child("import time; time.sleep(120)", "-m some.runner folder")
    assert procid.standing(Claim(proc.pid, None, ("-m", "some.runner", "folder"))) is Standing.UNVERIFIABLE


def test_no_access_is_unverifiable(child, monkeypatch):
    proc = child()
    claim = claim_of(proc)

    def denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(procid.psutil, "Process", denied)
    assert procid.standing(claim) is Standing.UNVERIFIABLE
    assert procid.terminate(claim, grace=0.1) is Standing.UNVERIFIABLE
    assert running(proc)


def test_a_verified_child_is_stopped_by_sigterm(child):
    proc = child()
    assert procid.terminate(claim_of(proc)) is Standing.GONE
    assert proc.wait(5) == -signal.SIGTERM


def test_a_child_ignoring_sigterm_is_killed_after_the_grace(child):
    proc = child(IGNORE_TERM)
    assert procid.terminate(claim_of(proc), grace=0.3) is Standing.GONE
    assert proc.wait(5) == -signal.SIGKILL


def test_an_exited_process_is_not_signalled(child, monkeypatch):
    proc = child()
    claim = claim_of(proc)
    proc.kill()
    proc.wait()
    sent = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *a: sent.append(a), raising=False)
    assert procid.terminate(claim) is Standing.GONE
    assert sent == []


def test_a_replaced_pid_is_never_signalled(child):
    proc = child()
    assert procid.terminate(Claim(proc.pid, elsewhere(procid.started_of(proc.pid)))) is Standing.REPLACED
    assert running(proc)


def test_unverifiable_is_never_signalled(child):
    proc = child()
    assert procid.terminate(Claim(proc.pid)) is Standing.UNVERIFIABLE
    assert running(proc)


class Reborn:
    """psutil.Process whose start time is another's once `swapped` is set: a wall-clock start time moved."""

    swapped = False

    def __init__(self, pid):
        self._real = REAL_PROCESS(pid)

    def create_time(self):
        return self._real.create_time() + (3600 if Reborn.swapped else 0)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def token_swap(monkeypatch):
    """Flip `swapped` and the process at the PID reads as another's by its /proc start token."""
    state = {"swapped": False}
    real = procid._proc_token
    monkeypatch.setattr(procid, "_proc_token", lambda pid: (real(pid) or "") + ("x" if state["swapped"] else "") or None)
    return state


needs_proc = pytest.mark.skipif(procid._proc_token(os.getpid()) is None, reason="no /proc")


@needs_proc
def test_a_pid_replaced_during_the_grace_is_not_escalated_to(child, token_swap, monkeypatch):
    proc = child(IGNORE_TERM)
    claim = claim_of(proc)
    waited = procid._wait_gone

    def wait_then_swap(claim, seconds, poll):
        found = waited(claim, seconds, poll)
        token_swap["swapped"] = True  # the process ours was ended after the last look, and a newcomer took its PID
        return found

    monkeypatch.setattr(procid, "_wait_gone", wait_then_swap)
    assert procid.terminate(claim, grace=0.2) is Standing.REPLACED
    assert running(proc), "the newcomer was killed"


@needs_proc
def test_a_pid_replaced_while_waiting_ends_the_wait(child, token_swap, monkeypatch):
    proc = child(IGNORE_TERM)
    claim = claim_of(proc)
    sent = []
    monkeypatch.setattr(procid, "_send", lambda c, sig: sent.append(sig) or Standing.VERIFIED if not sent else Standing.REPLACED)
    monkeypatch.setattr(time, "sleep", lambda s: token_swap.update(swapped=True))
    assert procid.terminate(claim, grace=5) is Standing.REPLACED
    assert sent == [signal.SIGTERM]


@needs_proc
def test_a_replacement_at_the_moment_of_the_check_is_not_signalled(child, token_swap):
    proc = child(IGNORE_TERM)
    claim = claim_of(proc)
    token_swap["swapped"] = True
    assert procid.terminate(claim, grace=0.2) is Standing.REPLACED
    assert running(proc)


@needs_proc
def test_a_clock_step_does_not_move_the_start_token(child, monkeypatch):
    proc = child()
    claim = claim_of(proc)
    assert isinstance(claim.started, str) and claim.started.startswith("proc:")
    monkeypatch.setattr(psutil.Process, "create_time", lambda self: REAL_CREATE(self) + 60)
    assert procid.standing(claim) is Standing.VERIFIED


REAL_CREATE = psutil.Process.create_time
TAIL = ("-m", "some.runner", "folder")


def test_a_wall_clock_start_that_a_clock_step_moved_still_verifies_by_the_command_line(child, monkeypatch):
    proc = child("import time; time.sleep(120)", *TAIL)
    claim = Claim(proc.pid, REAL_CREATE(psutil.Process(proc.pid)), TAIL)
    monkeypatch.setattr(psutil.Process, "create_time", lambda self: REAL_CREATE(self) + 60)
    assert procid.standing(claim) is Standing.VERIFIED
    assert procid.terminate(claim, grace=2) is Standing.GONE


def test_a_wall_clock_start_that_differs_beside_another_command_line_is_replaced(child):
    proc = child()
    created = REAL_CREATE(psutil.Process(proc.pid))
    assert procid.standing(Claim(proc.pid, created - 3600, TAIL)) is Standing.REPLACED
    assert procid.terminate(Claim(proc.pid, created - 3600, TAIL)) is Standing.REPLACED
    assert running(proc)


def test_a_wall_clock_start_that_differs_with_no_command_line_to_check_is_unverifiable(child):
    proc = child()
    assert procid.standing(Claim(proc.pid, REAL_CREATE(psutil.Process(proc.pid)) - 3600)) is Standing.UNVERIFIABLE


def test_a_wall_clock_start_that_matches_is_verified(child):
    proc = child()
    assert procid.standing(Claim(proc.pid, REAL_CREATE(psutil.Process(proc.pid)))) is Standing.VERIFIED


@needs_proc
def test_a_start_token_that_differs_is_replaced_even_beside_the_runners_command_line(child):
    proc = child("import time; time.sleep(120)", *TAIL)
    other = elsewhere(procid.started_of(proc.pid))
    assert procid.standing(Claim(proc.pid, other, TAIL)) is Standing.REPLACED


def test_the_fallback_without_pidfd_still_checks(child, monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    proc = child()
    assert procid.terminate(Claim(proc.pid, elsewhere(procid.started_of(proc.pid)))) is Standing.REPLACED
    assert running(proc)
    assert procid.terminate(claim_of(proc)) is Standing.GONE
