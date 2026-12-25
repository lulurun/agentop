import os
import shlex
import subprocess
from pathlib import Path

import pytest

from agentop.core.tmux import Session


@pytest.mark.parametrize(("tool", "hook_count"), [("claude", 9), ("codex", 7)])
def test_hooks_are_loaded_by_the_pane_shell(tool, hook_count, monkeypatch, tmp_path):
    from agentop.core import launch as launcher
    from agentop.core.status import hooks as signals
    from agentop.harnesses.base import Harness

    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))
    agent = Harness()
    agent.name = tool
    monkeypatch.setattr(Session, "new", lambda *_: True)
    monkeypatch.setattr(Session, "set_option", lambda *_: True)
    monkeypatch.setattr(Session, "first_pane", lambda *_: "1")
    monkeypatch.setattr(launcher, "_find_agent_pid", lambda *_: os.getpid())
    invoked = []

    def run_in_pane(name, command, enter):
        assert enter == "Enter"
        assert len(command.encode()) < 1024
        invoked.append(Path(shlex.split(command)[4]))
        assert invoked[0].stat().st_mode & 0o077 == 0
        assert invoked[0].parent.stat().st_mode & 0o077 == 0
        result = subprocess.run(["/bin/sh", "-c", command], check=True, capture_output=True, text=True)
        assert result.stdout.splitlines()[:2] == ["--model", "model name"]
        assert result.stdout.count(str(signals.event_path(name))) == hook_count

    monkeypatch.setattr(Session, "send_keys", run_in_pane)
    launcher.launch(agent, """printf '%s\\n' --model 'model name'""", str(tmp_path), name="test-launch")
    assert not invoked[0].parent.exists()
