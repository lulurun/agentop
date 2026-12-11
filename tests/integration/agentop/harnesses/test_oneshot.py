from __future__ import annotations

import time

import pytest

from agentop.harnesses.base import Harness
from tests.support.fixtures import real_ask

__all__ = ["real_ask"]


class Echo(Harness):
    """Answers with what it was given, through a real subprocess."""

    name = "echo"

    def ask_cmd(self, system):
        return ["sh", "-c", 'cat; echo " [$0]"', system]


class Sleepy(Harness):
    name = "sleepy"

    def ask_cmd(self, system):
        return ["sleep", "30"]


def test_ask_runs_the_command_with_the_prompt_on_stdin(real_ask, tmp_path):
    assert Echo().ask("hello", "sys", tmp_path / "cwd") == "hello [sys]"
    assert (tmp_path / "cwd").is_dir()


def test_ask_is_stopped_and_timed_out(real_ask, tmp_path):
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="stopped"):
        Sleepy().ask("x", "s", tmp_path, stop=lambda: True)
    with pytest.raises(RuntimeError, match="took over"):
        Sleepy().ask("x", "s", tmp_path, timeout=0.2)
    assert time.monotonic() - started < 5


def test_ask_reports_a_failing_command(real_ask, tmp_path):
    class Failing(Harness):
        name = "failing"

        def ask_cmd(self, system):
            return ["sh", "-c", "echo 'not signed in' >&2; exit 3"]

    with pytest.raises(RuntimeError, match=r"failed \(3\): not signed in"):
        Failing().ask("x", "s", tmp_path)
