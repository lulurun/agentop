import pytest

from agentop.core import Project
from agentop.core.conversation import Message
from agentop.plugins.input import reception


def test_short_prompts_commands_and_empty_text_skip_the_model():
    assert reception.quick_pass("please continue") == "short"
    assert reception.quick_pass("/clear") == "a command"
    assert reception.quick_pass("  ") == "empty"
    assert reception.quick_pass("Please build a reception gate for the input bar, with a switch") is None
    assert reception.quick_pass("ok\nand also this") is None


def test_the_excerpt_keeps_the_first_prompt_and_the_latest_messages():
    messages = [Message("r", "user", "the first goal")]
    messages += [Message("r", "user" if i % 2 else "assistant", f"message {i} " + "x" * 3000) for i in range(40)]
    messages.append(Message("r", "tool", "tool output is left out"))
    text, prompts = reception.conversation_excerpt(messages)
    assert text.startswith("[owner] the first goal")
    assert "earlier messages left out" in text
    assert "message 39" in text and "tool output" not in text
    assert prompts == 21
    assert len(text) < reception.HEAD_CHARS + reception.TAIL_CHARS + 200


def test_the_answer_must_carry_a_verdict():
    assert reception.parse('Sure: {"current_work": "a release", "verdict": "Clear", "reason": "new topic"}') == {
        "verdict": "clear", "reason": "new topic", "work": "a release", "message": ""
    }
    with pytest.raises(ValueError):
        reception.parse('{"verdict": "maybe"}')
    with pytest.raises(ValueError):
        reception.parse("no json")


def test_on_by_default_for_all_sessions(monkeypatch):
    monkeypatch.setattr(reception.Projects, "find", staticmethod(lambda name: Project(name, {"owner": "relay" if name == "p" else "dialogue"})))
    paxton = {"id": "c", "project": "p", "display_name": "Paxton"}
    assert reception.enabled(None, paxton)
    assert reception.enabled(None, {"id": "d", "project": "p", "display_name": "dev"})
    assert reception.enabled(None, {"id": "c", "project": "talk", "display_name": "Host"})
    saved = reception.set_enabled(None, paxton, False)
    assert saved == {"reception": {"p/Paxton": False}}
    assert not reception.enabled(saved, paxton)
    assert reception.set_enabled(saved, paxton, True) == {"reception": {}}


def test_a_check_needs_enough_context_before_asking(monkeypatch, tmp_path):
    asked = []
    row = {"id": "s", "tool": "claude", "session_id": "x", "display_name": "dev"}
    long = "Please write the deployment guide for the new service, with the rollback steps"
    monkeypatch.setattr(reception.transcripts, "read_conversation", lambda tool, sid: [Message("r", "user", "hi")])
    result = reception.check(row, long, tmp_path, ask=lambda p, s: asked.append(p) or "")
    assert (result["verdict"], result["reason"], asked) == ("pass", "little context yet", [])

    said = [Message("r", "user", f"fix the login bug, step {i}") for i in range(4)]
    monkeypatch.setattr(reception.transcripts, "read_conversation", lambda tool, sid: said)
    result = reception.check(row, long, tmp_path, ask=lambda p, s: asked.append(p) or '{"verdict": "clear", "reason": "new work"}')
    assert (result["verdict"], result["reason"]) == ("clear", "new work")
    assert "<new_message>" in asked[0] and "fix the login bug" in asked[0]
    failed = reception.check(row, long, tmp_path, ask=lambda p, s: "no idea")
    assert failed["verdict"] == "pass" and failed["reason"].startswith("the check failed")
