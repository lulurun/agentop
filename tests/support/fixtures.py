"""Test fixtures. Everything runs on a private tmux server and a private state directory."""

import json
import os
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from agentop import harnesses
from agentop.core import harness as core_harness
from agentop.core import tmux, transcripts
from agentop.harnesses.antigravity import AntigravityHarness
from agentop.harnesses.base import Harness
from agentop.harnesses.claude import ClaudeHarness
from agentop.harnesses.codex import CodexHarness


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
def private_transcript_archives(monkeypatch):
    """A PluginHost sets where archived transcripts are looked for, for the whole process."""
    monkeypatch.setattr(transcripts, "archive_roots", list)


@pytest.fixture(autouse=True)
def harnesses_follow_agents(monkeypatch):
    """Tests swap harnesses.AGENTS for fakes; the core looks tools up in core_harness, so it must see the same ones."""
    monkeypatch.setattr(core_harness, "get", harnesses.get_agent)
    monkeypatch.setattr(core_harness, "registered", lambda: list(harnesses.AGENTS))


@pytest.fixture(autouse=True)
def no_real_remote(monkeypatch):
    """No test asks this checkout's real remote what is newer: it is slow, and a fetch changes the checkout."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")


@pytest.fixture(autouse=True)
def no_real_model(monkeypatch):
    """No test sends a prompt to a real model: the Memory plugin summarizes with whatever tool is installed."""

    def refuse(self, *args, **kwargs):
        raise RuntimeError("tests never call a real model")

    monkeypatch.setattr(Harness, "ask", refuse)
    # Nor runs a tool's quota command, which would use the machine's own sign-in.
    try:
        from agentop.plugins.relay import quota_probe
    except ImportError:
        return

    def unreachable(*args, **kwargs):
        raise quota_probe.Unavailable("tests never read a real quota")

    monkeypatch.setattr(quota_probe, "_start", unreachable)


@pytest.fixture(autouse=True)
def private_harness_catalogue(tmp_path_factory, monkeypatch):
    """No test reads or writes the machine's own ~/.agentop/harness_catalogue.json, or waits on asking real tools.

    It starts with the shipped tools installed, as `agentop serve` would have found them, listing no models:
    the legacy `models` fall back to the builtin ones.
    """
    import json

    from agentop.harnesses import catalogue

    target = tmp_path_factory.mktemp("harnesses") / "harness_catalogue.json"
    target.write_text(json.dumps({"version": 1, "tools": {
        name: {"tool": name, "installed": True, "status": "ok", "models": []} for name in ("claude", "codex", "antigravity")}}))
    monkeypatch.setattr(catalogue, "path", lambda: target)
    return target


@pytest.fixture
def listed(private_harness_catalogue):
    """Each tool lists what its builtin roster holds: Sessions offers only listed models."""
    tools = {agent.name: {"status": "ok", "models": [{"id": m.id, "label": m.label, "tier": m.tier}
                                                     for m in agent.builtin_models]}
             for agent in (ClaudeHarness(), CodexHarness(), AntigravityHarness())}
    private_harness_catalogue.write_text(json.dumps({"version": 1, "tools": tools}))
    return private_harness_catalogue


def catalogue_from_path(agents=None):
    """Save the harness catalogue as a refresh would find these tools on PATH, without asking them for models."""
    import json

    from agentop.harnesses import catalogue

    agents = list(harnesses.AGENTS if agents is None else agents)
    found = catalogue.locate(agents)
    catalogue.path().write_text(json.dumps({"version": 1, "tools": {
        a.name: {"tool": a.name, "installed": a.name in found, "executable": found.get(a.name), "status": "ok", "models": []}
        for a in agents}}))


@pytest.fixture
def tmux_server(tmp_path, monkeypatch):
    """A private tmux server, with fakeagent on PATH, and agentop state in tmp_path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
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
    catalogue_from_path(agents)
    return {a.name: a for a in agents}


def signed_in(token, name="test"):
    """An in-memory client store in which `token` is a signed-in client's token."""
    from dataclasses import replace

    from agentop.service.v3.common import auth

    store = auth.ClientStore()
    client, _ = store.add(name, 3600, None)
    store._clients[client.id] = replace(client, token_hash=auth._hash(token))
    return store


@pytest.fixture
def real_ask(monkeypatch):
    """Undo the guard against real models: these tools are shell commands."""
    monkeypatch.undo()


@pytest.fixture
def own_processes(tmp_path, monkeypatch):
    """Show `find` this test's processes only: without a scope, a pane shares its cgroup with all that runs beside it."""
    from agentop.plugins.relay import remains

    real, root = remains._about, os.path.realpath(tmp_path)

    def about(pid):
        if not (found := real(pid)):
            return None
        up = found
        while up and up['pid'] != os.getpid():
            up = real(up['parent']) if up['parent'] > 1 else None
        if up:
            return found
        # What the tmux server started is no descendant, but works under the test's folder.
        try:
            return found if os.readlink(f'/proc/{pid}/cwd').startswith(f'{root}/') else None
        except OSError:
            return None

    monkeypatch.setattr(remains, '_about', about)
