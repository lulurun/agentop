"""A session agentop started that has ended: read it, resume it, or delete it."""

from __future__ import annotations

import base64
import hashlib
import json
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


def ended(*, project: str | None = None, tool: str | None = None, limit: int | None = None) -> list[PastSession]:
    """The sessions agentop started that have ended, newest first, or the newest `limit` of them."""
    if project is None and tool is None:
        return _ended(limit=limit)
    return _ended(lambda _id, its_project, _name, its_tool:
                  (project is None or its_project == project) and (tool is None or its_tool == tool), limit=limit)


def page(project: str, *, limit: int, cursor: str | None = None, query: str = "") -> tuple[list[PastSession], str | None]:
    """A project's ended sessions, newest first: `limit` of them after `cursor`, matching `query`, and the cursor of the next page.

    Raises OpsError for a cursor that isn't this project's and query's.
    """
    after = _after(cursor, project, query)
    found = _ended(lambda _id, its_project, _name, _tool: its_project == project, limit=limit + 1, query=query, after=after)
    more = len(found) > limit
    found = found[:limit]
    return found, (_cursor(project, query, found[-1]) if more and found else None)


def _scope(project: str, query: str) -> str:
    return hashlib.sha256(json.dumps([project, query]).encode()).hexdigest()[:16]


def _cursor(project: str, query: str, last: PastSession) -> str:
    raw = json.dumps([1, _scope(project, query), last.last_active, last.id], separators=(",", ":"), ensure_ascii=False)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _after(cursor: str | None, project: str, query: str) -> tuple[float, str] | None:
    if cursor is None:
        return None
    try:
        if len(cursor) > 1024:
            raise ValueError
        version, scope, at, id_ = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if version != 1 or not isinstance(scope, str) or not isinstance(id_, str):
            raise ValueError
        if not isinstance(at, int | float) or isinstance(at, bool) or not math.isfinite(at := float(at)):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise OpsError("Not a cursor this service gave") from None
    if scope != _scope(project, query):
        raise OpsError("That cursor belongs to another project or search")
    return at, id_


def names(ids: list[str]) -> list[dict]:
    """The id, name and folder of each ended session among `ids`, from its record alone."""
    running = {s.id for s in session.running()}
    return history.past_names([i for i in ids if i not in running])


def find(wanted: Callable[[str, str, str], bool]) -> list[PastSession]:
    """The ended sessions `wanted(id, project, display_name)` picks. Only their transcripts are looked for."""
    return _ended(lambda id, project, name, _tool: wanted(id, project, name))  # noqa: A006


def _ended(wanted: Callable[[str, str, str, str], bool] | None = None, *, limit: int | None = None,
           query: str = "", after: tuple[float, str] | None = None) -> list[PastSession]:
    running = [{"id": s.id, "session_id": s.row.get("session_id")} for s in session.running()]
    return [PastSession.of(i) for i in history.past_sessions(running, math.inf, wanted=wanted, limit=limit,
                                                             query=query, after=after)]
