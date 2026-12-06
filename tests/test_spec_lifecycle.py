"""The lifecycle spec's harness. No real CLI runs here, and nothing here counts as a live pass."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = Path(__file__).resolve().parents[1] / "spec"
sys.path.insert(0, str(SPEC))
import lifecycle_support as support
import test_lifecycle

from agentop.harnesses import get_agent


def catalogue(folder, tools):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "harness_catalogue.json").write_text(json.dumps({"tools": tools}))
    return folder / "harness_catalogue.json"


def collected(monkeypatch, outer):
    monkeypatch.setenv(support.OUTER_ENV, str(outer))
    found = []
    test_lifecycle.pytest_generate_tests(SimpleNamespace(parametrize=lambda names, params: found.extend(params)))
    return [(p.id, p.values) for p in found]


def test_every_installed_entry_is_a_case_and_the_rest_are_not(tmp_path, monkeypatch):
    catalogue(tmp_path, {"codex": {"installed": True}, "claude": {"installed": True},
                         "newcli": {"installed": True}, "antigravity": {"installed": False}})
    assert [i for i, _ in collected(monkeypatch, tmp_path)] == ["claude", "codex", "newcli"]


@pytest.mark.parametrize(("content", "message"), [
    (None, "Can't read"),
    ("{", "Invalid"),
    ('{"tools": []}', "Invalid"),
    ('{"tools": {"claude": {"installed": false}}}', "nothing was run"),
])
def test_an_unusable_catalogue_is_a_failing_case(tmp_path, monkeypatch, content, message):
    if content is not None:
        (tmp_path / "harness_catalogue.json").write_text(content)
    [(case, (tool, problem))] = collected(monkeypatch, tmp_path)
    assert (case, tool) == ("no-catalogue", None) and message in problem


def claude_log(root, session, *messages):
    path = root / "project" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(
        json.dumps({"type": role, "uuid": f"{session}-{i}", "message": {"role": role, "content": [{"type": "text", "text": text}]}})
        + "\n" for i, (role, text) in enumerate(messages)))
    return path


def test_an_echoed_prompt_is_not_a_reply(tmp_path):
    agent = get_agent("claude")
    claude_log(tmp_path, "a", ("user", "say PONG-1"))
    assert support.replied(agent, tmp_path, "PONG-1") is None
    path = claude_log(tmp_path, "a", ("user", "say PONG-1"), ("assistant", "PONG-1"))
    assert support.replied(agent, tmp_path, "PONG-1") == path


def test_a_fresh_conversation_needs_a_new_transcript_and_a_kept_old_one(tmp_path):
    agent = get_agent("claude")
    old = claude_log(tmp_path, "a", ("assistant", "PONG-1"))
    new = claude_log(tmp_path, "b", ("assistant", "PONG-2"))
    support.assert_fresh(agent, tmp_path, old, new, "PONG-1")
    with pytest.raises(AssertionError, match="same conversation"):
        support.assert_fresh(agent, tmp_path, old, old, "PONG-1")
    carried = claude_log(tmp_path, "c", ("assistant", "PONG-1"), ("assistant", "PONG-2"))
    with pytest.raises(AssertionError, match="still holds"):
        support.assert_fresh(agent, tmp_path, old, carried, "PONG-1")
    old.unlink()
    with pytest.raises(AssertionError, match="was lost"):
        support.assert_fresh(agent, tmp_path, old, new, "PONG-1")


def test_waits_are_bounded_and_configurable(monkeypatch):
    started = time.monotonic()
    with pytest.raises(AssertionError, match="Timed out after 0.2s waiting for nothing"):
        support.wait("nothing", lambda: False, 0.2, poll=0.05)
    assert time.monotonic() - started < 2
    assert (support.timeout("startup"), support.timeout("response"), support.timeout("control")) == (60, 120, 30)
    monkeypatch.setenv("AGENTOP_SPEC_STARTUP_TIMEOUT", "5")
    assert support.timeout("startup") == 5
    monkeypatch.setenv("AGENTOP_SPEC_STARTUP_TIMEOUT", "inf")
    with pytest.raises(ValueError):
        support.timeout("startup")


def test_cleanup_runs_every_step_and_reaps_only_the_cases_processes():
    ran = []

    def broken():
        raise RuntimeError("no")

    assert support.run_all(broken, lambda: ran.append(1)) == ["broken: RuntimeError: no"] and ran == [1]
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    ours = subprocess.Popen(sleeper, env={**os.environ, support.CASE_ENV: "case-a"}, start_new_session=True)
    other = subprocess.Popen(sleeper, env={**os.environ, support.CASE_ENV: "case-b"})
    try:
        support.wait("the process", lambda: support.marked("case-a"), 5, poll=0.05)
        assert support.reap("case-a") == []
        assert ours.wait(5) is not None and other.poll() is None
    finally:
        for process in (ours, other):
            process.kill()
            process.wait()


def test_isolation_copies_the_least_auth_into_the_case_and_removes_it(tmp_path, monkeypatch):
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENTOP_GEMINI_DIR"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}, "mcpOAuth": {"x": 1}}))
    (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "a", "refresh_token": "r"}}))
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}

    made = {}
    for tool in ("claude", "codex"):
        made[tool] = support.Isolation(tool, tmp_path / tool, tmp_path / tool / "cwd", source_home=home)
        made[tool].prepare()
    copied = json.loads((made["claude"].claude / ".credentials.json").read_text())
    assert copied == {"claudeAiOauth": {"accessToken": "a"}}
    assert json.loads((made["claude"].claude / ".claude.json").read_text())["remoteControlAtStartup"] is False
    assert json.loads((made["codex"].codex / "auth.json").read_text())["tokens"]["refresh_token"] == ""
    assert (made["codex"].codex / "auth.json").stat().st_mode & 0o777 == 0o600

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer")
    added, removed = made["claude"].environment("case")
    assert "CLAUDE_CODE_SESSION_ID" in removed and "HOME" not in added
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENTOP_GEMINI_DIR", "XDG_RUNTIME_DIR", "CLAUDE_CODE_TMPDIR"):
        assert Path(added[name]).is_relative_to(tmp_path / "claude")

    for isolation in made.values():
        isolation.remove_secrets()
    assert not list(tmp_path.glob("c*/**/auth.json")) and not list(tmp_path.glob("c*/**/.credentials.json"))
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


def test_a_missing_sign_in_is_said(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    isolation = support.Isolation("codex", tmp_path / "c", tmp_path / "w", source_home=tmp_path)
    with pytest.raises(AssertionError, match="No usable sign-in"):
        isolation.prepare()


def test_evidence_is_redacted():
    text = support.redact("me@example.com sk-abcdefghijk https://claude.ai/code/session_x ya29.abc PONG-one1234")
    assert text == "[redacted] [redacted] [redacted] [redacted] PONG-one1234"
