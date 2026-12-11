import subprocess
import sys

import pytest

pytest.importorskip("agentop.plugins.dialogue")


def test_the_orchestrator_process_loads_without_the_service(tmux_server):
    result = subprocess.run(
        [sys.executable, "-m", "agentop.plugins.dialogue.runner", "no-such-dialogue"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "not found" in result.stderr
