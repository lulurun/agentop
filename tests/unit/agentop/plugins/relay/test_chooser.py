"""Relay's recommend: the chooser picks a tier's model on the tool with the most quota left."""

import pytest

from agentop.plugins.relay import chooser

INSTALLED = ["claude", "codex", "antigravity"]
ORDER = ["codex", "claude", "antigravity"]
pytestmark = pytest.mark.usefixtures("listed")


def quota(used):
    return [{"name": "5h", "used_percent": used, "resets_at": None}]


def test_the_chooser_takes_the_tier_on_the_tool_with_quota_left():
    full_codex = {"codex": quota(100.0), "claude": None, "antigravity": None}
    got = chooser.choose("complex", INSTALLED, full_codex, ORDER)
    assert (got["tool"], got["model"]) == ("claude", "claude-opus-5-5")
    assert "codex at 100%" in got["why"] and got["why"].endswith("so claude")
    # Near ties go to the owner's order.
    got = chooser.choose("light", INSTALLED, {"codex": quota(30.0), "claude": quota(25.0), "antigravity": None}, ORDER)
    assert (got["tool"], got["model"]) == ("codex", "gpt-6-luna")
    # A clear lead wins over the order.
    got = chooser.choose("standard", INSTALLED, {"codex": quota(70.0), "claude": quota(10.0)}, ORDER)
    assert got["tool"] == "claude"


def test_a_named_tool_or_model_wins_over_the_chooser():
    seen = {"codex": quota(100.0)}
    assert chooser.choose("complex", INSTALLED, seen, ORDER, "codex")["model"] == "gpt-6.2-sol"
    got = chooser.choose("light", INSTALLED, seen, ORDER, "claude", "claude-opus-5-5")
    assert (got["tool"], got["model"], got["why"]) == ("claude", "claude-opus-5-5", "named in the prompt")
