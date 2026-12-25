"""Real login shells on a private tmux server, with startup files a test can hold up at a gate."""

import os
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from agentop.core import tmux
from agentop.core.tmux import CapturePane
from tests.support.fixtures import FakeAgent

SHELLS = [s for s in ("bash", "zsh", "fish", "sh") if shutil.which(s)]


def _executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class Agent(FakeAgent):
    """fakeagent, with limits a test sets."""

    def __init__(self, shell_timeout=2.0, start_timeout=3.0, launch="fakeagent", name="fakeagent"):
        super().__init__()
        self.shell_timeout, self.start_timeout, self._launch, self.name = shell_timeout, start_timeout, launch, name

    @property
    def launch_cmd(self):
        return self._launch

    def matches(self, proc_name, cmdline):
        return "fakeagent" in proc_name or "fakeagent" in cmdline.split()[:2] or any(
            Path(t).name == "fakeagent" for t in cmdline.split()[:2])


@pytest.fixture(params=SHELLS)
def shell(request, tmux_server, tmp_path, monkeypatch):
    """A tmux server whose sessions run this login shell; its startup files call pyenv-rehash, which waits at a gate."""
    name = request.param
    path = shutil.which(name)
    home = tmp_path
    bin_dir = tmp_path / "bin"
    gate = tmp_path / "gate"
    _executable(bin_dir / "pyenv-rehash", f"#!/bin/sh\nwhile [ ! -e {gate} ]; do sleep 0.02; done\n")
    extra = tmp_path / "extra.sh"
    extra.write_text("")
    posix = f"pyenv-rehash\n. {extra}\n"
    (home / ".zshrc").write_text(posix)
    (home / ".bashrc").write_text(posix)
    (home / ".bash_profile").write_text(". ~/.bashrc\n")
    (home / ".profile").write_text(posix)
    fish_dir = home / ".config" / "fish"
    fish_dir.mkdir(parents=True)
    (fish_dir / "config.fish").write_text(f"pyenv-rehash\nsource {extra}\n")
    monkeypatch.setenv("SHELL", path)
    # sh reads ~/.profile only as a login shell, and ENV as an interactive one.
    monkeypatch.setenv("ENV", str(home / ".profile"))
    tmux.run("set-option", "-g", "default-shell", path)
    tmux.run("set-environment", "-g", "ENV", str(home / ".profile"))
    tmux.run("set-environment", "-g", "HOME", str(home))
    tmux.run("set-environment", "-g", "PATH", os.environ["PATH"])

    def open_gate(after=0.0):
        if after <= 0:
            gate.touch()
            return None
        timer = threading.Timer(after, gate.touch)
        timer.start()
        return timer

    def startup(text):
        extra.write_text(textwrap.dedent(text))

    return SimpleNamespace(name=name, gate=gate, open_gate=open_gate, startup=startup, home=home)


def agents_in(session: str) -> list[int]:
    """fakeagent processes under the session's pane."""
    pane = tmux.first_panes("#{pane_pid}", session) or {}
    try:
        children = psutil.Process(int(pane[session])).children(recursive=True)
    except (KeyError, ValueError, psutil.Error):
        return []
    found = []
    for child in children:
        try:
            if any(Path(part).name == "fakeagent" for part in child.cmdline()[:2]):
                found.append(child.pid)
        except psutil.Error:
            pass
    return found


def settle(session: str, mark: str, timeout: float = 10.0) -> str:
    """Type a marker after whatever is queued in the pane and wait for the shell to run it: all before it has run."""
    tmux.run("send-keys", "-t", tmux.agent_pane(session), f" printf '%s%s\\n' {mark} DONE", "Enter")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        screen = CapturePane.screen(session)
        if f"{mark}DONE" in screen:
            return screen
        time.sleep(0.05)
    raise AssertionError(f"the shell never ran the marker:\n{CapturePane.screen(session)}")


def starter(code: str) -> subprocess.Popen:
    """A separate process that starts a session, so a test can kill it as a service restart would."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).parents[2] / "src"),
                                                                     str(Path(__file__).parents[2]),
                                                                     os.environ.get("PYTHONPATH")]))}
    return subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
