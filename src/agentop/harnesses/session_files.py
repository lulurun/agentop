"""What the agent tools keep for a session besides its transcript: the notes for its project, and its request usage."""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

from zstandard import ZstdError

from agentop.core import conversation, transcripts
from agentop.harnesses import get_agent
from agentop.harnesses.base import Harness
from agentop.harnesses.transcript_index import FolderCache, RolloutTree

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


class TranscriptFinder:
    """`transcript_files` for many sessions, over folder listings kept between calls. For one thread at a time."""

    UNUSED_ROUNDS = 1000

    def __init__(self):
        self.folders = FolderCache()
        self._indexes: dict[tuple, tuple[int, object]] = {}

    def begin(self) -> None:
        """Start a round: a folder is checked for changes once in each."""
        self.folders.begin()
        oldest = self.folders.round - self.UNUSED_ROUNDS
        self._indexes = {key: entry for key, entry in self._indexes.items() if entry[0] >= oldest}

    def index(self, tool: str, root: Path | None = None):
        """The tool's index under `root` (default its own transcripts root), or None where it has none."""
        agent = get_agent(tool)
        home = agent.transcripts_root() if agent else None
        if home is None:
            return None
        key = (tool, home, root or home)
        _, index = self._indexes.get(key, (0, None))
        index = index or agent.transcript_index(self.folders, root or home)
        if index is not None:
            self._indexes[key] = (self.folders.round, index)
        return index

    def rollouts(self, root: Path) -> RolloutTree:
        """The files of Codex's rollout folders, whichever thread they are for."""
        tree = getattr(self.index("codex"), "tree", None)
        if tree is not None and tree.root == root:
            return tree
        _, tree = self._indexes.get(("rollouts", root), (0, None))
        tree = tree or RolloutTree(self.folders, root)
        self._indexes["rollouts", root] = (self.folders.round, tree)
        return tree

    def find(self, tool: str, session_ids: Iterable[str]) -> dict[str, list[Path]]:
        """Each session's files, its archived copy's when the tool's own are gone. Sessions without any are left out."""
        wanted = [s for s in session_ids if isinstance(s, str) and transcripts.SESSION_ID.fullmatch(s)]
        index = self.index(tool)
        if index is None:
            return {s: found for s in wanted if (found := transcripts.files(tool, s)[1])}
        located = index.find(wanted)
        for archive in transcripts.archive_roots():
            missing = [s for s in wanted if s not in located]
            if not missing:
                break
            located.update(self.index(tool, archive / tool).find(missing))
        return located


# Raw provider records are needed by incremental consumers, independently of displayed messages.
transcript_files = transcripts.files
transcript_compressed = conversation.compressed
transcript_records = conversation.json_lines
transcript_timestamp = conversation.epoch
