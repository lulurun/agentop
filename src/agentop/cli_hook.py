"""The hook Claude Code and Codex run on each lifecycle event: adds one line about it to the session's events file.

    python -IS cli_hook.py EVENTS_FILE TOOL < event.json

It stands alone: standard library only, nothing from agentop, as the CLI waits for it on every tool call. It records no
prompt or tool input, prints nothing and always exits 0, so it never decides anything for the CLI. core/status/hooks.py
passes it to the CLI and reads the file back. A running session keeps the path it started with.
"""
import json
import re
import sys
import time


def record(data: dict, tool: str) -> dict:
    event = data.get("hook_event_name", "")
    fields = {"at": time.time(), "event": event, "kind": data.get("notification_type") or data.get("tool_name") or "", "tool": tool}
    conversation = data.get("session_id") or data.get("thread_id")
    if isinstance(conversation, str) and re.fullmatch(r"[\w-]{1,128}", conversation):
        fields["conversation"] = conversation
    if event == "SessionStart" and data.get("source") in ("startup", "resume", "clear", "compact"):
        fields["source"] = data["source"]
    return fields


if __name__ == "__main__":
    try:
        events_file, tool = sys.argv[1:3]
        line = json.dumps(record(json.load(sys.stdin), tool)) + "\n"
        with open(events_file, "a") as stream:
            stream.write(line)
    except Exception:
        pass
