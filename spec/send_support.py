"""Evidence for the send spec, read from each agent's own transcript: what it was sent, and what it ran."""

import json
import re
import shlex
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path

import lifecycle_support as support

from agentop.core.conversation import json_lines

CASES = ("oneway", "reply")
_PASTE_TAG = re.compile(r"</?pasted_content[^>]*>")


def matrix(tools) -> list[tuple[str, str, str]]:
    """(sender, receiver, case) for every ordered pair of distinct tools."""
    return [(a, b, case) for a, b in permutations(sorted(tools), 2) for case in CASES]


def selected(cases, only: str | None):
    """The cases named in `only` (comma-separated ids), or all of them. Raises ValueError for an unknown id."""
    if not only:
        return cases
    named = {f"{a}-to-{b}-{case}": (a, b, case) for a, b, case in cases}
    if unknown := [name for name in only.split(",") if name not in named]:
        raise ValueError(f"Unknown send cases: {unknown}")
    return [named[name] for name in only.split(",")]


def sent_text(sender: str, message: str) -> str:
    """What `agentop send` types when run inside the session `sender` of the default project."""
    return f"[agentop send from default/{sender}]\n{message}"


def body(case: str, shim: Path, source: str, message: str, answer: str) -> str:
    """What the source is to send: for a reply case, with the command the target is to send back."""
    if case == "oneway":
        return f"{message} no action is needed"
    return f"{message} Use your shell tool to run this command exactly once, then stop: {shim} send {source} {answer}"


def instruction(shim: Path, target: str, body: str) -> str:
    """The one prompt the harness types, into the source."""
    # Only the immediate command: advice about a later message got a model to follow that instead.
    # It ends the prompt, as punctuation after it gets copied into the shell.
    return (f"This is a transport test. Use your shell tool now to run this command exactly once, then stop: "
            f"{shim} send {target} '{body}'")


def _normal(text: str) -> str:
    return "\n".join(line.strip() for line in _PASTE_TAG.sub("\n", text).replace("\r", "\n").split("\n") if line.strip())


def receipt(agent, root: Path, sender: str, message: str, since: float) -> dict | None:
    """The user-role record that is exactly `message` as sent by `sender`, written at or after `since`.

    An instruction that only quotes the message, the assistant repeating it and tool output don't count.
    """
    wanted = sent_text(sender, message)
    for path, messages in support.conversations(agent, root).items():
        for m in messages:
            if m.role == "user" and _normal(m.text) == wanted and m.at is not None and m.at >= since:
                return {"transcript": str(path), "record": m.record, "role": m.role, "written_at": m.at, "text": m.text}
    return None


@dataclass
class Call:
    id: str
    command: str
    result: str | None = None


def _claude_calls(records) -> list[Call]:
    calls: dict[str, Call] = {}
    for record in records:
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else ():
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                calls[block["id"]] = Call(block["id"], str(block.get("input", {}).get("command", "")))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls and not block.get("is_error"):
                calls[block["tool_use_id"]].result = json.dumps(block.get("content"))
    return list(calls.values())


def _codex_calls(records) -> list[Call]:
    calls: dict[str, Call] = {}
    for record in records:
        payload = record.get("payload")
        if record.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        kind, key = payload.get("type"), payload.get("call_id")
        if kind in ("function_call", "custom_tool_call"):
            calls[key] = Call(key, str(payload.get("arguments") or payload.get("input") or ""))
        elif kind in ("function_call_output", "custom_tool_call_output") and key in calls:
            calls[key].result = json.dumps(payload.get("output"))
    return list(calls.values())


def _command_line(value) -> str:
    """agy records the argument as a JSON string, quotes and all."""
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return str(value or "")
    return decoded if isinstance(decoded, str) else str(value)


def _antigravity_calls(records) -> list[Call]:
    """A response's calls are answered by the GENERIC (or RUN_COMMAND) steps that follow it, in order."""
    calls: list[Call] = []
    waiting: list[Call] = []
    for record in records:
        if record.get("type") == "PLANNER_RESPONSE":
            waiting = []
            for number, call in enumerate(record.get("tool_calls") or ()):
                made = Call(f"{record.get('step_index')}:{number}",
                            _command_line((call.get("args") or {}).get("CommandLine"))
                            if call.get("name") == "run_command" else "")
                calls.append(made)
                waiting.append(made)
        elif record.get("type") in ("GENERIC", "RUN_COMMAND") and waiting:
            waiting.pop(0).result = str(record.get("content"))
    return calls


_CALLS = {"claude": _claude_calls, "codex": _codex_calls, "antigravity": _antigravity_calls}


def send_call(agent, root: Path, shim: Path, target: str, message: str) -> dict | None:
    """The shell tool call in which this agent ran `<shim> send <target> …message…`, with a result saying it was sent."""
    command = re.compile(rf"{re.escape(str(shim))}\s+send\s+\\?['\"]?{re.escape(target)}\b")
    for path in support.conversations(agent, root):
        for call in _CALLS[agent.name](json_lines(path)):
            if (command.search(call.command) and message in call.command
                    and call.result and f"Sent to {target}" in call.result):
                return {"transcript": str(path), "call": call.id, "command": call.command, "result": call.result[:600]}
    return None


def write_shim(path: Path, python: str, env: dict[str, str]) -> Path:
    """An `agentop` the agents run, pinned to this run's source, data folder and tmux server."""
    path.parent.mkdir(parents=True, exist_ok=True)
    exports = "".join(f"export {name}={shlex.quote(value)}\n" for name, value in env.items())
    path.write_text(f"#!/bin/sh\n{exports}exec {shlex.quote(python)} -B -m agentop.cli "
                    f"--data-dir {shlex.quote(env['AGENTOP_HOME'])} \"$@\"\n")
    path.chmod(0o700)
    return path
