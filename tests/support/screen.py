import time

from agentop.core.tmux import CapturePane


def wait_for_screen(name, text, timeout=5.0):
    deadline = time.monotonic() + timeout
    while text not in CapturePane.scrollback(name):
        assert time.monotonic() < deadline, CapturePane.scrollback(name)
        time.sleep(0.1)
