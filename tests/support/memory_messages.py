import json

import pytest

from agentop.plugins.memory.messages import Messages


def lines(*records):
    return "".join(json.dumps(r) + "\n" for r in records)


def claude(kind, uuid, content, **extra):
    return {
        "type": kind,
        "uuid": uuid,
        "sessionId": "s1",
        "cwd": "/work/proj",
        "timestamp": "2026-11-01T10:00:00Z",
        "message": {"role": kind, "content": content},
        **extra,
    }


CLAUDE = lines(
    {"type": "mode", "mode": "normal"},
    claude("user", "u0", "<local-command-caveat>Caveat: ...</local-command-caveat>", isMeta=True),
    claude("user", "u1", "Who sent me the atama link?<system-reminder>injected</system-reminder>"),
    claude("assistant", "a1", [{"type": "thinking", "thinking": "hmm"}]),
    claude("assistant", "a2", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]),
    claude("user", "u2", [{"type": "tool_result", "tool_use_id": "t1", "content": "tool output"}]),
    claude("assistant", "a3", [{"type": "text", "text": "Yamada sent https://example.com/atama"}]),
    claude("user", "u3", "<command-name>/handoff</command-name>\n<command-message>handoff</command-message>\n<command-args>deploy eiger</command-args>"),
    claude("user", "u4", "a side question", isSidechain=True),
)


CODEX = lines(
    {"type": "session_meta", "timestamp": "2026-11-02T00:00:00Z", "payload": {"id": "c1", "cwd": "/work/hotaka"}},
    {"type": "turn_context", "payload": {"turn_id": "t1", "cwd": "/work/hotaka"}},
    {"type": "response_item", "timestamp": "2026-11-02T00:00:01Z", "payload": {
        "type": "message", "id": "m0", "role": "user",
        "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>..."}]}},
    {"type": "response_item", "payload": {
        "type": "message", "id": "m1", "role": "user",
        "content": [
            {"type": "input_text", "text": "<environment_context>\n<cwd>/work</cwd>\n</environment_context>"},
            {"type": "input_text", "text": "please restart influxdb"},
        ]}},
    {"type": "response_item", "payload": {"type": "message", "id": "m2", "role": "developer", "content": [{"type": "input_text", "text": "rules"}]}},
    {"type": "response_item", "payload": {"type": "reasoning", "id": "r1"}},
    {"type": "response_item", "payload": {"type": "message", "id": "m3", "role": "assistant", "content": [{"type": "output_text", "text": "Restarted."}]}},
)


ANTIGRAVITY = lines(
    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-06-06T13:05:02Z",
     "content": "<USER_REQUEST>\nhow do I add an ssh key?\n</USER_REQUEST>\n<ADDITIONAL_METADATA>time</ADDITIONAL_METADATA>"},
    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Run ssh-keygen.", "tool_calls": []},
    {"step_index": 2, "source": "MODEL", "type": "RUN_COMMAND", "content": "command output"},
)


@pytest.fixture
def archive(tmp_path):
    root = tmp_path / "archive"
    (root / "claude" / "-work-proj" / "s1" / "subagents").mkdir(parents=True)
    (root / "claude" / "-work-proj" / "s1.jsonl").write_text(CLAUDE)
    (root / "claude" / "-work-proj" / "s1" / "subagents" / "agent-a.jsonl").write_text(lines(claude("user", "x1", "subagent prompt")))
    (root / "codex" / "sessions" / "2026" / "11").mkdir(parents=True)
    (root / "codex" / "sessions" / "2026" / "11" / "rollout-1.jsonl").write_text(CODEX)
    brain = root / "antigravity" / "g1" / ".system_generated" / "logs"
    brain.mkdir(parents=True)
    (brain / "transcript.jsonl").write_text(ANTIGRAVITY)
    return root


@pytest.fixture
def table(archive, tmp_path):
    return Messages(tmp_path / "messages.sqlite", archive)
