import time

import pytest

from agentop.core import Projects  # noqa: E402
from agentop.core.tmux import CapturePane  # noqa: E402

pytest.importorskip("agentop.plugins.dialogue")


def test_the_host_hears_when_its_dialogue_ends(fake_agents):
    from agentop import ops
    from agentop.plugins.dialogue.host import tell

    Projects.create("debate_x_abc12345", owner="dialogue")
    name = ops.start("fakeagent", str(Projects.folder("debate_x_abc12345")), "Host", project="debate_x_abc12345").name
    tell("debate_x_abc12345", "The dialogue has ended")
    deadline = time.monotonic() + 5
    while "got: [agentop dialogue]" not in CapturePane.scrollback(name):
        assert time.monotonic() < deadline, CapturePane.scrollback(name)
        time.sleep(0.1)
    tell("nope", "no Host there: nothing happens")
