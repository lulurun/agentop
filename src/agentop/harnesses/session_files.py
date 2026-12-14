"""What the agent tools keep for a session besides its transcript: the notes for its project, and its request usage."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from zstandard import ZstdError

from agentop.core import conversation, transcripts
from agentop.harnesses import get_agent
from agentop.harnesses.base import Harness

MAX_FILES = transcripts.MAX_FILES


def memory_folder(tool: str | None, session_id: str | None, cwd: str | None) -> Path | None:
    """The folder of notes the session's tool keeps for its project, or None."""
    agent = get_agent(tool) if tool else None
    if agent is None:
        return None
    if session_id and not transcripts.SESSION_ID.fullmatch(session_id):
        session_id = None
    return agent.memory_folder(session_id, cwd)


@lru_cache(maxsize=32)
def _request_usage(tool: str, path: Path, _size: int, _mtime_ns: int) -> list[dict] | None:
    return get_agent(tool).request_usage(path)


def request_usage(tool: str | None, session_id: str | None) -> tuple[str, list[dict]]:
    agent = get_agent(tool) if tool else None
    if agent is None or type(agent).request_usage is Harness.request_usage:
        return "unsupported_tool", []
    if not session_id:
        return "missing_conversation", []
    try:
        _, found, _ = transcripts.files(tool, session_id)
        main = [path for path in found[:MAX_FILES] if not agent.side_conversation(path) and agent.conversation_reader(path)]
        if len(main) != 1:
            return ("ambiguous_transcript" if main else "missing_transcript"), []
        path = main[0]
        stat = path.stat()
        rows = _request_usage(tool, path, stat.st_size, stat.st_mtime_ns)
    except (OSError, ValueError, ZstdError):
        return "unreadable_transcript", []
    return ("unsupported_tool", []) if rows is None else ("observed", rows)


# Raw provider records are needed by incremental consumers, independently of displayed messages.
transcript_files = transcripts.files
transcript_compressed = conversation.compressed
transcript_records = conversation.json_lines
transcript_timestamp = conversation.epoch
