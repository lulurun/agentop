"""The send spec's matrix and evidence. No real CLI runs here, and nothing here counts as a live pass."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = Path(__file__).resolve().parents[1] / "spec"
sys.path.insert(0, str(SPEC))
import lifecycle_support as support
import send_support
import test_send_matrix

from agentop.harnesses import get_agent

TOOLS = ("claude", "codex", "antigravity")


def collected(monkeypatch, outer, tools):
    (outer / "harness_catalogue.json").write_text(json.dumps({"tools": {t: {"installed": True} for t in tools}}))
    monkeypatch.setenv(support.OUTER_ENV, str(outer))
    found = []
    test_send_matrix.pytest_generate_tests(SimpleNamespace(parametrize=lambda names, params: found.extend(params)))
    return [p.id for p in found]


def test_three_installed_tools_are_twelve_cases_over_every_directed_pair(tmp_path, monkeypatch):
    monkeypatch.delenv(test_send_matrix.ONLY_ENV, raising=False)
    ids = collected(monkeypatch, tmp_path, TOOLS)
    assert len(ids) == len(set(ids)) == 12
    assert set(ids) == {f"{a}-to-{b}-{case}" for a in TOOLS for b in TOOLS if a != b for case in ("oneway", "reply")}
    assert collected(monkeypatch, tmp_path, ["claude"]) == ["no-matrix"]
    monkeypatch.setenv(test_send_matrix.ONLY_ENV, "codex-to-claude-reply")
    assert collected(monkeypatch, tmp_path, TOOLS) == ["codex-to-claude-reply"]
    monkeypatch.setenv(test_send_matrix.ONLY_ENV, "claude-to-claude-reply")
    with pytest.raises(ValueError, match="Unknown send cases"):
        collected(monkeypatch, tmp_path, TOOLS)


def claude_log(root, *records):
    path = root / "project" / "a.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def claude_message(role, content, at="2026-01-01T00:00:10Z"):
    return {"type": role, "uuid": "u", "timestamp": at, "message": {"role": role, "content": content}}


def test_only_a_fresh_user_record_that_is_exactly_the_sent_text_is_a_receipt(tmp_path):
    agent, since = get_agent("claude"), 1767225605.0  # 2026-01-01T00:00:05Z
    sent = send_support.sent_text("src", "RPL-1")
    claude_log(
        tmp_path,
        claude_message("user", "Run: agentop send src RPL-1"),
        claude_message("user", f"please type this\n{sent}"),
        claude_message("user", "RPL-1"),
        claude_message("assistant", [{"type": "text", "text": sent}]),
        claude_message("user", [{"type": "tool_result", "tool_use_id": "t", "content": sent}]),
        claude_message("user", sent, at="2026-01-01T00:00:01Z"),
    )
    assert send_support.receipt(agent, tmp_path, "src", "RPL-1", since) is None
    claude_log(tmp_path, claude_message("user", f"<pasted_content id=\"1\">\n{sent}\n</pasted_content id=\"1\">"))
    assert send_support.receipt(agent, tmp_path, "src", "RPL-1", since)["role"] == "user"
    assert send_support.receipt(agent, tmp_path, "other", "RPL-1", since) is None


def records_for(tool, command, output):
    """One shell call and its result, in the shape each tool's transcript has."""
    if tool == "claude":
        return "project/a.jsonl", [
            claude_message("assistant", [{"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": command}}]),
            claude_message("user", [{"type": "tool_result", "tool_use_id": "t", "content": output}]),
        ]
    if tool == "codex":
        script = f"const r = await tools.exec_command({{cmd:{json.dumps(command)}}});"
        return "rollout-a.jsonl", [
            {"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c", "input": script}},
            {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c",
                                                  "output": [{"type": "input_text", "text": output}]}},
        ]
    return "conv/.system_generated/logs/transcript.jsonl", [
        {"step_index": 1, "type": "PLANNER_RESPONSE",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(command)}}]},
        {"step_index": 2, "type": "GENERIC", "content": output},
    ]


@pytest.mark.parametrize("tool", TOOLS)
def test_a_send_counts_only_as_an_executed_command_that_reported_success(tmp_path, tool):
    shim = tmp_path / "bin" / "agentop"
    command = f"{shim} send dst-1 'MSG-1 no action is needed'"

    def found(command, output):
        name, records = records_for(tool, command, output)
        path = tmp_path / "log" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return send_support.send_call(get_agent(tool), tmp_path / "log", shim, "dst-1", "MSG-1 no action is needed")

    assert found(command, "Sent to dst-1-abc.")
    assert found(command, "usage: agentop: error: unrecognized arguments: .") is None
    assert found(f"echo \"{shim.name} send dst-1 'MSG-1 no action is needed'\"", "Sent to dst-1-abc.") is None
    assert found(f"{shim} send dst-2 'MSG-1 no action is needed'", "Sent to dst-1-abc.") is None


def test_a_prompt_that_only_quotes_the_command_is_not_a_call(tmp_path):
    claude_log(tmp_path, claude_message("user", "run /x/agentop send dst-1 'MSG-1'"),
               claude_message("assistant", [{"type": "text", "text": "Sent to dst-1: /x/agentop send dst-1 'MSG-1'"}]))
    assert send_support.send_call(get_agent("claude"), tmp_path, Path("/x/agentop"), "dst-1", "MSG-1") is None


@pytest.mark.parametrize("case", send_support.CASES)
def test_the_source_is_given_only_the_immediate_command(case):
    shim = Path("/x/agentop")
    body = send_support.body(case, shim, "src-1", "MSG-1", "RPL-1")
    prompt = send_support.instruction(shim, "dst-1", body)
    command = f"{shim} send dst-1 '{body}'"
    assert prompt.endswith(command)
    before = prompt.removesuffix(command)
    assert "later" not in before and "OK" not in before and "run nothing" not in before
    assert body.endswith(f"{shim} send src-1 RPL-1") == (case == "reply")
    assert prompt.count("RPL-1") == (case == "reply")


def test_the_shim_pins_the_data_folder_and_tmux_server(tmp_path):
    echo = tmp_path / "python"
    echo.write_text('#!/bin/sh\necho "$AGENTOP_HOME|$AGENTOP_TMUX_SOCKET|$*"\n')
    echo.chmod(0o700)
    shim = send_support.write_shim(tmp_path / "bin" / "agentop", str(echo),
                                   {"AGENTOP_HOME": str(tmp_path / "a b"), "AGENTOP_TMUX_SOCKET": "spec"})
    done = subprocess.run([str(shim), "send", "x"], capture_output=True, text=True, check=True,
                          env={**os.environ, "AGENTOP_HOME": "/elsewhere", "AGENTOP_TMUX_SOCKET": "other"})
    assert done.stdout.strip() == f"{tmp_path / 'a b'}|spec|-B -m agentop.cli --data-dir {tmp_path / 'a b'} send x"


def test_the_final_idle_check_does_not_need_the_scrolled_away_banner():
    idle = SimpleNamespace(input_problem=lambda screen: None)
    assert not support.ready_check(idle, "claude", lambda escapes=False: "❯", settle=0)()
    assert support.ready_check(idle, "claude", lambda escapes=False: "❯", settle=0, banner=False)()
