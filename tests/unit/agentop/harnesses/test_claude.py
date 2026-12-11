"""Claude's live session meta: from its sessions/<pid>.json and one read of the transcript."""

from __future__ import annotations

import json
import time

import pytest

from agentop import harnesses
from agentop.core.tmux import CapturePane, Session
from agentop.harnesses.claude import ClaudeHarness


def write_session(home, pid, **meta):
    folder = home / ".claude" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pid}.json").write_text(json.dumps(meta))


def write_transcript(home, cwd, session_id, records):
    folder = home / ".claude" / "projects" / cwd.replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


def usage(msg_id, tokens):
    return {"type": "assistant", "message": {"id": msg_id, "usage": {"input_tokens": tokens, "output_tokens": 1}}}


def test_meta_has_the_id_the_latest_title_and_usage_counted_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_session(tmp_path, 42, sessionId="s1", bridgeSessionId="session_abcdefgh", status="idle")
    write_transcript(
        tmp_path,
        "/w/proj",
        "s1",
        [
            {"type": "ai-title", "aiTitle": "First"},
            usage("m1", 10),
            usage("m1", 10),  # the same message in a second record
            usage("m2", 5),
            {"type": "ai-title", "aiTitle": "Second"},
        ],
    )
    meta = ClaudeHarness().get_session_meta(42, "/w/proj")
    assert meta["session_id"] == "s1"
    assert meta["ai_title"] == "Second"
    assert meta["token_usage"]["input_tokens"] == 15
    assert meta["token_usage"]["output_tokens"] == 2
    assert meta["bridge_url"] == "https://claude.ai/code/session_abcdefgh"
    assert meta["claude_status"] == "idle"


def test_no_session_file_means_no_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ClaudeHarness().get_session_meta(42, "/w/proj") == {}


def test_a_missing_transcript_still_gives_the_session_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    write_session(tmp_path, 42, sessionId="s1")
    assert ClaudeHarness().get_session_meta(42, "/w/proj") == {"session_id": "s1"}


def test_claude_uncoloured_placeholder_is_an_empty_input_line():
    agent = harnesses.get_agent("claude")
    below = "\n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    assert agent.input_problem('❯\xa0\x1b[7mT\x1b[0mry "create a util logging.py that…"' + below) is None
    assert agent.input_problem('❯\xa0Try "refactor <filepath>"' + below) is None
    assert agent.input_problem('❯\xa0Try "this" please\x1b[7m \x1b[0m' + below) is not None
    # In colour the placeholder is dim, so the same words unstyled were typed.
    assert agent.input_problem('\x1b[38;5;244m────\x1b[39m\n❯\xa0Try "this"' + below) is not None


def test_claude_is_started_with_a_session_id_agentop_picks():
    from agentop.harnesses.claude import ClaudeHarness

    agent = ClaudeHarness()
    session_id = agent.new_session_id()
    assert len(session_id) == 36 and agent.new_session_id() != session_id
    assert agent.start_cmd(session_id) == f"{agent.launch_cmd} --session-id {session_id}"


def test_claude_remote_control_can_be_disabled():
    from agentop.harnesses.claude import ClaudeHarness

    agent = ClaudeHarness()
    start = agent._build_cmd(agent.start_cmd("session-1"), {"remote_control": False})
    resume = agent._build_cmd(agent.get_resume_cmd("session-1"), {"remote_control": False})

    assert "--remote-control" not in start
    assert "--remote-control" not in resume
    assert "--dangerously-skip-permissions" in start
    assert "--dangerously-skip-permissions" in resume


def test_claude_gets_a_bracketed_paste_so_line_breaks_stay_in_the_prompt(monkeypatch):
    # A plain tmux paste turns each line break into Enter, and Claude sends a short paste's lines as separate prompts.
    calls = []
    monkeypatch.setattr(Session, "paste_text", staticmethod(lambda name, text: calls.append(("plain", text))))
    monkeypatch.setattr(Session, "paste_text_bracketed", staticmethod(lambda name, text: calls.append(("bracketed", text))))
    monkeypatch.setattr(Session, "enter", staticmethod(lambda name: calls.append(("enter", name))))
    harnesses.get_agent("claude").send_text("t", "line one\nline two")
    assert calls == [("bracketed", "line one\nline two"), ("enter", "t")]


def test_claude_print_mode_is_not_a_session():
    claude = ClaudeHarness()
    assert claude.matches("claude", "claude --dangerously-skip-permissions")
    assert not claude.matches("claude", "claude --print --model haiku")
    assert not claude.matches("claude", "/usr/bin/claude -p hello")


def test_claude_answer_is_the_result_line():
    claude = ClaudeHarness()
    out = 'hook says hi\n{"type": "result", "is_error": false, "result": " the answer "}\n'
    assert claude.ask_answer(out) == "the answer"
    with pytest.raises(RuntimeError, match="signed out"):
        claude.ask_answer('{"type": "result", "is_error": true, "result": "signed out"}')
    with pytest.raises(RuntimeError):
        claude.ask_answer("")


TRUST_NO = "Quick safety check\n❯ No, exit\n  Yes, I trust this folder\nEnter to confirm · Esc to cancel"


TRUST_YES = "Quick safety check\n  No, exit\n❯ Yes, I trust this folder\nEnter to confirm · Esc to cancel"


def _run_trust_hook(monkeypatch, screens):
    """Play screens to the Claude hook, each Down moving to the next; return the keys it sent."""
    from agentop.harnesses.claude import ClaudeHarness

    sent = []
    state = {"i": 0}

    def screen(_name):
        return screens[min(state["i"], len(screens) - 1)]

    def send_keys(_name, *keys):
        sent.extend(keys)
        state["i"] += 1

    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(CapturePane, "screen", staticmethod(screen))
    monkeypatch.setattr(Session, "send_keys", staticmethod(send_keys))
    ClaudeHarness().post_start_hook("s")
    return sent


def test_trust_is_accepted_only_once_yes_is_selected(monkeypatch):
    assert _run_trust_hook(monkeypatch, [TRUST_NO, TRUST_YES]) == ["Down", "Enter"]


def test_a_half_drawn_trust_dialog_gets_no_keys(monkeypatch):
    half = "Quick safety check: Is this a project you created or one you trust?"
    assert _run_trust_hook(monkeypatch, [half]) == []


def test_a_dropped_down_is_sent_again_and_enter_never_lands_on_no(monkeypatch):
    sent = _run_trust_hook(monkeypatch, [TRUST_NO, TRUST_NO, TRUST_YES])
    assert sent[-1] == "Enter" and sent.count("Enter") == 1 and sent.count("Down") == 2


def test_claudes_memory_folder_before_the_first_log_is_in_the_one_named_after_cwd(tmp_path):
    from agentop.harnesses.claude import ClaudeHarness

    claude = ClaudeHarness(home=tmp_path)
    project = tmp_path / ".claude" / "projects" / "-home-me-my-app-v1-2"
    project.mkdir(parents=True)
    assert claude.memory_folder(None, "/home/me/my_app.v1.2") is None
    (project / "memory").mkdir()
    assert claude.memory_folder("unknown", "/home/me/my_app.v1.2") == project / "memory"
