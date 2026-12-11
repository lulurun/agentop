import json
import os
import subprocess
import sys

import pytest

from agentop import paths
from tests.support.dialogue import seed_dialogue

pytest.importorskip("agentop.plugins.dialogue")


def agentop(*args):
    return subprocess.run(
        [sys.executable, "-m", "agentop.cli", *args], capture_output=True, text=True, env=os.environ.copy(), timeout=30
    )


def test_the_command_lists_saved_dialogues(tmux_server):
    directory = seed_dialogue()
    result = agentop("dialogue", "list")
    assert result.returncode == 0, result.stderr
    assert directory.name in result.stdout


def test_the_command_says_when_the_plugin_is_off(tmux_server):
    flags = paths.state_dir() / "plugins.json"
    flags.parent.mkdir(parents=True, exist_ok=True)
    flags.write_text(json.dumps({"dialogue": {"enabled": False}}))
    result = agentop("dialogue", "list")
    assert result.returncode != 0
    assert "Dialogues plugin is disabled" in result.stderr
