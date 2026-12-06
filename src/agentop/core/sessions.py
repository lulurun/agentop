"""Sessions: start agent CLIs in tmux, find the running and the ended ones, and hear what they do (docs/0_02_core.md)."""

from __future__ import annotations

import builtins
import math
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from agentop.core import harness as harnesses, events, feed, history, live, projects, records, transcripts
from agentop.core import tmux as _tmux
from agentop.core.control import AgentInstance
from agentop.core.harness import Harness
from agentop.core.events import Event
from agentop.core.models import NotReady, PastSession, ProjectNotFound, Session, SessionNotFound, StateInfo
from agentop.core.tmux import Session as TmuxSession
from agentop.paths import state_dir
from agentop.results import OpsError, StartFailed, StartResult, StopResult

_list = builtins.list

# The service's feed, when this process is the service; other processes ask its socket.
_local_feed: feed.StatusFeed | None = None


def _running() -> _list[Session]:
    saved = records.load()["sessions"]
    rows = live.sessions({name for name, record in saved.items() if record.get("managed")})
    return [Session(saved.get(row["name"]) or {}, row) for row in rows if row.get("managed")]


class Sessions:
    """Every session agentop started: start one, and find the running and the ended ones."""

    @staticmethod
    def start(tool: str, work_dir: str, *, project: str = records.DEFAULT_PROJECT, name: str = "",
              display_name: str = "", description: str = "", model: str | None = None, resume: str | None = None,
              extra_dirs: tuple[str, ...] = (), params: dict | None = None, readonly: bool = False,
              counted: bool = True, on_progress: Callable[[str], None] | None = None) -> Session:
        """Record the session, launch the tool in a new tmux session, and return once its process is up. Raises StartFailed.

        Without `name`, a free tmux name is made from `display_name`. `resume` is the tool's conversation id to resume.
        The core stores `readonly` and `counted` but doesn't act on them: ops does.
        """
        tool_harness = Sessions.harness(tool)
        if project != records.DEFAULT_PROJECT and not projects.exists(project):
            raise ProjectNotFound(f"No project called {project}")
        name = name or tool_harness.new_session_name(display_name)
        if TmuxSession.has(name):
            raise StartFailed(f"A tmux session called {name} already exists")
        record = {"managed": True, "tool": tool, "work_dir": work_dir, "created_at": time.time(), "step": None,
                  "display_name": display_name or name, "description": description or None, "model": model,
                  "readonly": True if readonly else None, "counted": False if not counted else None}
        if resume:
            # In the first record, so a resumed locked conversation is never seen unlocked.
            record.update(records.input_policy(tool, resume, project))
        records.upsert_session(name, {"project": project, **record})
        params = dict(params or {})
        if model:
            params["model"] = model
        if extra_dirs:
            params["add_dir"] = extra_dirs[0]
        try:
            if resume:
                result: StartResult = tool_harness.resume_session(resume, work_dir, display_name, name=name,
                                                                 on_progress=on_progress, params=params)
            else:
                result = tool_harness.start_session(work_dir, display_name, params, name=name, on_progress=on_progress)
        except StartFailed as exc:
            records.upsert_session(name, {"status": "failed", "error": str(exc)})
            raise
        records.upsert_session(result.name, {
            "status": "running", "error": None, "agent_session_id": result.agent_session_id or resume,
            "agent_pid": result.pid, "agent_started": result.agent_started,
        })
        saved = records.load(closed=True)["sessions"][result.name]
        session = Session(saved, {"name": result.name, "tool": tool, "pid": result.pid, "cwd": work_dir,
                                  "tmux": {"session": result.name}, "managed": True})
        if events.first_start(session.id):
            events.emit("start", session.id, session=session)
        return session

    @staticmethod
    def send_to(session_id: str, prompt: str, *, sender: str | Session | None = None, when_idle: bool = False) -> Session:
        """Send a prompt to a running session; with `sender` (a session or a label), it says who it is from.

        Refuses a read-only session, which people only watch. Raises SessionNotFound or NotReady.
        """
        target = Sessions.get(session_id)
        if target.readonly:
            raise NotReady(f"{target.display_name} is read-only, so it can't be sent prompts")
        target.send(prompt, sender=sender.label if isinstance(sender, Session) else sender, when_idle=when_idle)
        return target

    @staticmethod
    def list(*, project: str | None = None, tool: str | None = None) -> _list[Session]:  # noqa: A003
        """The sessions running now."""
        return [s for s in _running() if (project is None or s.project == project) and (tool is None or s.tool == tool)]

    @staticmethod
    def get(id: str) -> Session:  # noqa: A002
        """A running session, by its id. Raises SessionNotFound."""
        found = next((s for s in _running() if s.id == id), None)
        if found is None:
            raise SessionNotFound(f"No running session called {id}")
        return found

    @staticmethod
    def list_past(*, project: str | None = None, tool: str | None = None) -> _list[PastSession]:
        """The sessions agentop started that have ended, newest first."""
        running = live.sessions({name for name, record in records.load()["sessions"].items() if record.get("managed")})
        items = history.past_sessions([{"id": r["name"], "session_id": r.get("session_id")} for r in running], math.inf)
        return [PastSession.of(i) for i in items
                if (project is None or i["project"] == project) and (tool is None or i["tool"] == tool)]

    @staticmethod
    def get_past(id: str) -> PastSession:  # noqa: A002
        found = next((p for p in Sessions.list_past() if p.id == id), None)
        if found is None:
            raise SessionNotFound(f"No ended session called {id}")
        return found

    @staticmethod
    def current() -> Session | None:
        """The session whose tmux pane this process runs in, if agentop started it and it still runs."""
        name = TmuxSession.current()
        if not name:
            return None
        record = records.load()["sessions"].get(name)
        if not (record and record.get("managed")):
            return None
        try:
            return Sessions.get(name)
        except SessionNotFound:
            return None

    @staticmethod
    def current_id() -> str | None:
        """current()'s id, without looking for its process."""
        name = TmuxSession.current()
        if not name:
            return None
        record = records.load()["sessions"].get(name)
        return name if record and record.get("managed") else None

    @staticmethod
    def update(id: str, **fields) -> None:  # noqa: A002
        """Change a session's display_name, description or project, running or ended."""
        unknown = set(fields) - {"display_name", "description", "project"}
        if unknown:
            raise ValueError(f"Not a field a caller changes: {', '.join(sorted(unknown))}")
        if records.load(closed=True)["sessions"].get(id) is None:
            raise SessionNotFound(f"No session called {id}")
        project = fields.pop("project", None)
        if fields:
            records.upsert_session(id, fields)
        if project:
            records.move_session(id, project)

    @staticmethod
    def rename(id: str, name: str) -> Session:  # noqa: A002
        """Give a running session another display name, unique in its project; its id and tmux session stay. Raises SessionNotFound, OpsError."""
        session = Sessions.get(id)
        name = name.strip()
        if not name:
            raise OpsError("A session's name can't be empty")
        if any(s.id != id and s.display_name.lower() == name.lower() for s in Sessions.list(project=session.project)):
            raise OpsError(f"A session called {name} is already in {session.project}. Pick another name")
        records.upsert_session(id, {"display_name": name})
        return Sessions.get(id)

    @staticmethod
    def stop(id: str, **kwargs) -> StopResult:  # noqa: A002
        """Stop a session; one whose agent has already exited has its tmux session ended. Raises SessionNotFound."""
        try:
            return Sessions.get(id).stop(**kwargs)
        except SessionNotFound:
            record = records.load(closed=True)["sessions"].get(id)
            if not (record and record.get("managed") and record.get("tool") and TmuxSession.has(id)):
                raise
            return AgentInstance(Sessions.harness(record["tool"]), id).stop()

    @staticmethod
    def state_info(id: str) -> StateInfo:  # noqa: A002
        """A session's state without looking for its process: NON_IDLE `unknown` when none is known."""
        if _local_feed is not None:
            return StateInfo.of(_local_feed.latest(id))
        return StateInfo.of(feed.fetch(state_dir(), id, timeout=0.5))

    @staticmethod
    def use_feed(status_feed: feed.StatusFeed | None) -> None:
        """Read states from this feed instead of the service's socket: the service's own."""
        global _local_feed
        _local_feed = status_feed

    @staticmethod
    def uses_feed(status_feed: feed.StatusFeed) -> bool:
        return _local_feed is status_feed

    @staticmethod
    def on(event: str, handler: Callable[[Event], None]) -> Callable[[], None]:
        """Hear every session's `event` (core.events.EVENTS). Returns the call that stops it.

        In the service, its SessionTracker also emits start and stop for sessions other processes start, and each row's
        update and remove, and a scan of all of them, after every refresh.
        """
        return events.on(event, handler)

    @staticmethod
    def drain_events(timeout: float = 5.0) -> None:
        """Wait until every event emitted so far has been handled."""
        events.drain(timeout)

    @staticmethod
    def harness(tool: str) -> Harness:
        found = harnesses.get(tool)
        if found is None:
            raise OpsError(f"Unknown tool: {tool}")
        return found

    @staticmethod
    def typing(id: str, *, wait: bool = True, owner_input: bool = False) -> AbstractContextManager:  # noqa: A002
        """Hold the session's typing lock, for code that types into it by hand."""
        from agentop.core.harness import typing as hold

        return hold(id, wait=wait, owner_input=owner_input)

    @staticmethod
    def attach_argv(id: str, *, read_only: bool) -> _list[str]:  # noqa: A002
        return _tmux.attach_argv(id, read_only)

    @staticmethod
    def in_tmux(id: str) -> bool:  # noqa: A002
        """Whether its tmux session is there now, before any record or scan has seen it."""
        return TmuxSession.has(id)

    @staticmethod
    def window_size(id: str) -> tuple[int, int] | None:  # noqa: A002
        return TmuxSession.window_size(id)

    @staticmethod
    def refresh_client(client_tty: str) -> None:
        """Redraw the attached tmux client on that tty, as a terminal that lost output asks."""
        _tmux.run("refresh-client", "-t", client_tty)

    @staticmethod
    def browser_client_file(pid: int) -> Path:
        """Where a browser terminal's tmux client, by its pid, says which session it types into, so typing locks see it."""
        return _tmux.browser_client_registration(pid)

    @staticmethod
    def tmux_version() -> str | None:
        return TmuxSession.version()

    @staticmethod
    def add_transcript_archive(roots: Callable[[], _list[Path]]) -> None:
        """Where a plugin keeps copies of transcripts, looked in when the tool's own are gone."""
        transcripts.archive_roots = roots
