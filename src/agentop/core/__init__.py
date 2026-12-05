"""Sessions: agents run in tmux, their status, and the record of each one agentop started. See docs/0_02_core.md."""

import importlib

# agentop.core.api's __all__. Loaded on first use, so importing one of the core's modules doesn't load them all;
# a from-import of a submodule not loaded yet asks __getattr__ first, so it must not load api for those.
_API = frozenset({
    "Agent", "ClearResult", "Event", "Message", "NotReady", "PastSession", "SessionNotFound", "StartFailed",
    "StartSpec", "State", "Status", "StopResult",
    "add_transcript_archive", "attach_argv", "clear", "current_id", "driver", "get", "history_get",
    "history_list", "list", "on", "send", "start", "status", "stop", "typing", "update",
})


def __getattr__(name: str):
    if name not in _API:
        raise AttributeError(f"module 'agentop.core' has no attribute {name!r}")
    return getattr(importlib.import_module("agentop.core.api"), name)
