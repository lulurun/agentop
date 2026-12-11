import pytest

from agentop import harnesses
from agentop.core.tmux import PasteError, Session


def test_no_enter_is_sent_after_a_failed_paste(monkeypatch):
    keys = []

    def fail(name, text):
        raise PasteError("paste-buffer failed")

    monkeypatch.setattr(Session, "paste_text", staticmethod(fail))
    monkeypatch.setattr(Session, "paste_text_bracketed", staticmethod(fail))
    monkeypatch.setattr(Session, "enter", staticmethod(lambda name: keys.append(name)))
    monkeypatch.setattr(Session, "leave_mode", staticmethod(lambda name: None))
    monkeypatch.setattr("agentop.harnesses.codex.time.sleep", lambda s: None)
    for agent in harnesses.AGENTS:
        with pytest.raises(PasteError):
            agent.deliver("t", "hello")
    assert keys == []


def test_deliver_takes_the_pane_out_of_copy_mode_first(monkeypatch):
    calls = []
    monkeypatch.setattr(Session, "leave_mode", staticmethod(lambda name: calls.append("leave")))
    monkeypatch.setattr(Session, "paste_text_bracketed", staticmethod(lambda name, text: calls.append("paste")))
    monkeypatch.setattr(Session, "enter", staticmethod(lambda name: calls.append("enter")))
    harnesses.get_agent("claude").deliver("t", "hello")
    assert calls == ["leave", "paste", "enter"]
