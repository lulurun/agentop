"""No piece of a secret on an agent's screen leaves the observer. Every secret and screen here is made up."""

import json
from types import SimpleNamespace

import pytest

from agentop.core import tmux
from agentop.core.status import health, hooks
from agentop.core.status.observe import HealthObserver, HealthTarget
from tests.support import secret_screens as screens

NOW = 1_800_000_000.0


@pytest.fixture
def look(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTOP_HOME", str(tmp_path))

    def look(tool, screen, before=None):
        def run(*args, **_):
            marks = [a for a in args if a.startswith("agentop-")]
            return SimpleNamespace(returncode=0, stderr="", stdout="".join(f"{screen}{mark}\n" for mark in marks))
        monkeypatch.setattr(tmux, "run", run)
        monkeypatch.setattr(tmux, "first_panes", lambda fields: {"s": f"0 {int(NOW)} %1 200x50"})
        return HealthObserver().look([HealthTarget("s", tool)], before, NOW + 1, {"s": 0})["s"]
    return look


@pytest.mark.parametrize("size", [100, 600])
@pytest.mark.parametrize("cut", screens.CUTS)
@pytest.mark.parametrize("form", screens.FORMS)
@pytest.mark.parametrize("width", screens.WIDTHS)
@pytest.mark.parametrize("tool", screens.TOOLS)
def test_an_approval_never_quotes_the_command(look, tool, width, form, cut, size):
    screen, value = screens.approval(tool, form, width, cut, size), screens.secret(form, size)
    assert screens.leaked(value, screen), "the fixture shows no secret"
    found = look(tool, screen)
    assert found.state == "waiting_permission" and found.evidence[0]["signal"] == "screen"
    assert not screens.leaked(value, found.to_dict())


@pytest.mark.parametrize("width", screens.WIDTHS)
@pytest.mark.parametrize("tool", screens.TOOLS)
def test_a_question_which_names_the_secret(look, tool, width):
    value = screens.secret("password", 100)
    found = look(tool, screens.question_with(tool, value, width))
    assert found.state == "waiting_permission"
    assert not screens.leaked(value, found.to_dict())


@pytest.mark.parametrize("width", screens.WIDTHS)
@pytest.mark.parametrize("place", screens.other_screens("", 80))
def test_other_places_a_command_or_an_agent_can_write_to(look, place, width):
    value = screens.secret("password", 30)
    tool, screen = screens.other_screens(value, width)[place]
    assert screens.leaked(value, screen)
    found = look(tool, screen)
    assert found.evidence and not screens.leaked(value, found.to_dict())


def test_a_hook_event_with_an_unknown_name(look, tmp_path):
    value = screens.secret("password", 30)
    path = hooks.event_path("s")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"event": "PreToolUse", "kind": "AskUserQuestion", "at": NOW}) + "\n"
                    + json.dumps({"event": f"Stop {value}", "at": NOW}) + "\n")
    assert not screens.leaked(value, look("claude", "\n").to_dict())
