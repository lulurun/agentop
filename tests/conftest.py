"""Test fixtures. Everything runs on a private tmux server and a private state directory."""

import os
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from agentop import harnesses
from agentop.core import harness as core_harness, tmux
from agentop.harnesses.base import Harness


class FakeAgent(Harness):
    """An agent whose binary is a small script, so tests never start a real one."""

    name = "fakeagent"
    start_timeout = 5.0

    @property
    def launch_cmd(self):
        return "fakeagent"

    def matches(self, proc_name, cmdline):
        # macOS reports a shebang script under its interpreter's process name.
        tokens = cmdline.split()
        script = (len(tokens) >= 2 and Path(tokens[0]).name in {"sh", "dash", "bash"}
                  and Path(tokens[1]).name == self.name)
        return super().matches(proc_name, cmdline) or script

    def get_resume_cmd(self, session_id):
        return f"fakeagent --resume {session_id}"


class BrokenAgent(FakeAgent):
    """Its binary does not exist."""

    name = "brokenagent"

    @property
    def launch_cmd(self):
        return "no-such-agent-binary --flag"


class SlowAgent(FakeAgent):
    """Its binary runs but never looks like the agent, so the start times out."""

    name = "slowagent"
    start_timeout = 1.0

    @property
    def launch_cmd(self):
        return "sleep 30"


@pytest.fixture(autouse=True)
def private_agentop_home(tmp_path_factory, monkeypatch):
    """No test reads or writes the machine's own ~/.agentop: a loaded plugin would act on real projects and sessions."""
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path_factory.mktemp("agentop-home")))


@pytest.fixture(autouse=True)
def harnesses_follow_agents(monkeypatch):
    """Tests swap harnesses.AGENTS for fakes; the core looks tools up in core_harness, so it must see the same ones."""
    monkeypatch.setattr(core_harness, "get", harnesses.get_agent)
    monkeypatch.setattr(core_harness, "registered", lambda: list(harnesses.AGENTS))


@pytest.fixture(autouse=True)
def no_real_model(monkeypatch):
    """No test sends a prompt to a real model: the Memory plugin summarizes with whatever tool is installed."""

    def refuse(self, *args, **kwargs):
        raise RuntimeError("tests never call a real model")

    monkeypatch.setattr(Harness, "ask", refuse)


@pytest.fixture(autouse=True)
def private_cli_catalogue(tmp_path_factory, monkeypatch):
    """No test reads or writes the machine's own ~/.agentop/cli_models.json, or waits on asking real tools.

    It starts saved and empty: tools list nothing, so the legacy `models` fall back to the builtin ones.
    """
    from agentop import cli_models

    target = tmp_path_factory.mktemp("cli-models") / "cli_models.json"
    target.write_text('{"version": 1, "tools": {}}')
    monkeypatch.setattr(cli_models, "path", lambda: target)
    return target


@pytest.fixture
def tmux_server(tmp_path, monkeypatch):
    """A private tmux server, with fakeagent on PATH, and agentop state in tmp_path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fakeagent"
    script.write_text('#!/bin/sh\necho "fake agent ready"\nwhile read line; do echo "got: $line"; [ "$line" = /exit ] && exit 0; done\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    socket = f"agentop-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv(tmux.SOCKET_ENV, socket)
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("HOME", str(tmp_path))

    # The keeper stops the server from exiting when a test has no sessions left.
    tmux.run("-f", "/dev/null", "new-session", "-d", "-s", "keeper", "-x", "80", "-y", "24")
    tmux.run("set-option", "-g", "default-shell", "/bin/sh")

    yield socket

    kill_tmux_server(socket)


def kill_tmux_server(socket):
    """End a private tmux server and remove its socket file, which kill-server leaves behind."""
    subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True, check=False)
    folder = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}"
    (folder / socket).unlink(missing_ok=True)


@pytest.fixture
def fake_agents(tmux_server, monkeypatch):
    agents = [FakeAgent(), BrokenAgent(), SlowAgent()]
    monkeypatch.setattr(harnesses, "AGENTS", agents)
    return {a.name: a for a in agents}


def signed_in(token, name="test"):
    """An in-memory client store in which `token` is a signed-in client's token."""
    from dataclasses import replace

    from agentop.service.v3.common import auth

    store = auth.ClientStore()
    client, _ = store.add(name, 3600, None)
    store._clients[client.id] = replace(client, token_hash=auth._hash(token))
    return store
