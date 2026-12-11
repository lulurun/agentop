import shutil
import time

import pytest

from agentop.core import tmux
from agentop.core.status import monitor as attention


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_watches_the_first_pane_of_the_first_window(tmux_server):
    name = "attn-test"
    tmux.run("new-session", "-d", "-s", name, "-x", "80", "-y", "24", "printf agent; sleep 30")
    # Another window and a split, both made active, are not what is watched.
    tmux.run("split-window", "-t", f"={name}:", "printf split; sleep 30")
    tmux.run("new-window", "-t", f"={name}:", "printf other; sleep 30")
    deadline = time.time() + 3
    while time.time() < deadline:
        panes = attention.list_panes() or {}
        if name in panes and "agent" in attention.capture(panes[name][2]):
            break
        time.sleep(0.05)
    activity, _size, pane_id = panes[name]
    assert activity > time.time() - 10
    assert "agent" in attention.capture(pane_id)
    assert "agent" in tmux.CapturePane.screen(name)
