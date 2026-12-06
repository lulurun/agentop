"""Record only lifecycle metadata; never return a hook decision."""
import json
import re
import sys
import time

try:
    data = json.load(sys.stdin)
    event = data.get("hook_event_name", "")
    kind = data.get("notification_type") or data.get("tool_name") or ""
    tool = sys.argv[2]
    fields = {"at": time.time(), "event": event, "kind": kind, "tool": tool}
    conversation = data.get("session_id") or data.get("thread_id")
    if isinstance(conversation, str) and re.fullmatch(r"[\w-]{1,128}", conversation):
        fields["conversation"] = conversation
    if event == "SessionStart" and data.get("source") in ("startup", "resume", "clear", "compact"):
        fields["source"] = data["source"]
    record = json.dumps(fields) + "\n"
    with open(sys.argv[1], "a") as stream:
        stream.write(record)
except Exception:
    pass
