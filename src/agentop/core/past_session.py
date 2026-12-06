"""A session agentop started that has ended: read it, resume it, or delete it."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agentop.core import harness as harnesses
from agentop.core import history, records, session, transcripts
from agentop.core.conversation import Message
from agentop.core.session import Session
from agentop.core.models import OpsError


@dataclass(frozen=True)
class PastSession:
    id: str
    project: str
    tool: str
    conversation_id: str
    work_dir: str
    display_name: str
    description: str
    title: str | None
    started_at: float | None
    ended_at: float | None
    last_active: float | None

    @classmethod
    def of(cls, item: dict) -> PastSession:
        return cls(item["id"], item["project"], item["tool"], item["session_id"], item["cwd"], item["name"],
                   item["description"], item["title"], item["created_at"], item["ended_at"], item.get("last_active"))

    def messages(self) -> list[Message]:
        return transcripts.read_conversation(self.tool, self.conversation_id)

    def stats(self) -> dict:
        return transcripts.transcript_stats(self.tool, self.conversation_id)

    def transcript_files(self) -> list[Path]:
        return transcripts.files(self.tool, self.conversation_id)[1]

    def resume(self, *, name: str = "", on_progress: Callable[[str], None] | None = None, **start) -> Session:
        """A new running session holding this conversation, in the same project and work dir."""
        fields = dict(project=self.project, name=name, display_name=self.display_name,
                      description=self.description, resume=self.conversation_id)
        return session.start(self.tool, self.work_dir, **{**fields, **start}, on_progress=on_progress)

    def delete(self) -> None:
        """The conversation from the tool's own store, and every record of it."""
        try:
            harnesses.require(self.tool).delete_session(self.conversation_id)
        except (OSError, NotImplementedError) as exc:
            raise OpsError(str(exc)) from exc
        records.remove_agent_session(self.tool, self.conversation_id)


def ended(*, project: str | None = None, tool: str | None = None) -> list[PastSession]:
    """The sessions agentop started that have ended, newest first."""
    running = [{"id": s.id, "session_id": s.row.get("session_id")} for s in session.running()]
    items = history.past_sessions(running, math.inf)
    return [PastSession.of(i) for i in items
            if (project is None or i["project"] == project) and (tool is None or i["tool"] == tool)]
