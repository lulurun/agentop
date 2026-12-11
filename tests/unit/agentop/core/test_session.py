import json
import threading
import time
import uuid

import pytest

from agentop.core import NotReady
from agentop.core import Session as CoreSession
from agentop.core.status import hooks


class TurnSession(CoreSession):
    """A session whose typing is only noted. Its hook's events are written by the test."""

    def __init__(self, problem=None):
        super().__init__({}, {"name": f"turn-{uuid.uuid4().hex[:6]}", "tool": "claude", "pid": 1})
        self.did, self.problem = [], problem

    def event(self, name, at=None):
        path = hooks.event_path(self.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps({"at": at or time.time(), "event": name, "tool": "claude"}) + "\n")

    def clear(self):
        if self.problem:
            raise NotReady(self.problem)
        self.did.append("clear")

    def send(self, prompt, **kwargs):
        self.did.append(prompt)

    def read(self, **kwargs):
        return "still"

    def input_problem(self):
        return None


def test_a_clear_after_the_turn_waits_for_its_end_then_prompts():
    session = TurnSession()
    since = time.time()
    session.event("UserPromptSubmit", since - 5)
    ending = threading.Timer(0.7, session.event, ["Stop"])
    ending.start()
    assert session.clear_after_turn("go on", since=since, timeout=5) is True
    assert not ending.is_alive() and session.did == ["clear", "go on"]


def test_a_session_that_got_another_prompt_is_left_alone():
    session = TurnSession()
    since = time.time() - 5
    session.event("UserPromptSubmit")
    session.event("Stop")
    assert session.clear_after_turn("go on", since=since, timeout=1) is False
    assert session.did == []


def test_a_turn_that_runs_on_gets_the_prompt_without_the_clear():
    session = TurnSession()
    session.event("UserPromptSubmit", time.time() - 5)
    assert session.clear_after_turn("go on", since=time.time(), timeout=0) is False
    assert session.did == ["go on"]


def test_nothing_is_typed_over_a_draft_or_a_question():
    drafting = TurnSession(problem="unsent text")
    drafting.event("Stop", time.time() - 5)
    with pytest.raises(NotReady, match="unsent text"):
        drafting.clear_after_turn("go on", since=time.time(), timeout=0)
    asking = TurnSession()
    asking.event("PermissionRequest")
    with pytest.raises(NotReady, match="hasn't ended"):
        asking.clear_after_turn("go on", since=time.time(), timeout=0)
    assert drafting.did == asking.did == []
