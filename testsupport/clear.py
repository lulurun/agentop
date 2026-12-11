import sys
import time
import uuid

import pytest

from agentop.core import tmux


def row(name, managed=True, **fields):
    return {"name": name, "tool": "claude", "pid": 1, "managed": managed, "tmux": {"session": name}, **fields}


TUI = r"""
import os, sys, termios, tty
tty.setraw(0)
os.write(1, b"\x1b[?2004h\x1b[2J\x1b[H> \r\n" + sys.argv[2].encode())
with open(sys.argv[1], "ab", buffering=0) as log:
    while data := os.read(0, 1024):
        log.write(data)
"""


@pytest.fixture
def raw_pane(tmp_path):
    started = []

    def start(extra=""):
        log = tmp_path / "input"
        script = tmp_path / "tui.py"
        script.write_text(TUI)
        name = f"raw-{uuid.uuid4().hex[:8]}"
        assert tmux.run("new-session", "-d", "-s", name, "--", sys.executable, str(script), str(log), extra).returncode == 0
        started.append(name)
        deadline = time.monotonic() + 5
        while tmux.PromptPane.active(name, lambda: True) is None or ">" not in tmux.CapturePane.screen(name):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        return name, int(tmux.Session.first_pane(name)), log

    yield start
    for name in started:
        tmux.Session.kill(name)
