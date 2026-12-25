"""Sessions: start agent CLIs in tmux, find the running and the ended ones, and hear what they do (docs/0_02_core.md)."""

from __future__ import annotations

import builtins
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from agentop.core import events, past_session, records, session, transcripts
from agentop.core import harness as harnesses
from agentop.core import tmux as _tmux
from agentop.core.events import Event
from agentop.core.models import NotReady, OpsError, SessionNotFound, StopResult
from agentop.core.past_session import PastSession
from agentop.core.session import Session
from agentop.core.status import feed
from agentop.core.tmux import Session as TmuxSession

_list = builtins.list


class Sessions:
    """Every session agentop started: start one, and find the running and the ended ones."""

    start = staticmethod(session.start)

    @staticmethod
    def settle_start(session_id: str) -> dict | None:
        """Settle a start whose starter has gone and return its record; None while a start still runs it, or with no record."""
        record = records.load(closed=True)["sessions"].get(session_id)
        if record is None:
            return None
        fields = session.settle_interrupted(session_id, record)
        if fields is None:
            return None if record.get("status") == "starting" else record
        records.upsert_session(session_id, fields)
        return {**record, **fields}

    @staticmethod
    def adopt(session_id: str) -> Session | None:
        """The running session whose start was not confirmed, once its agent is seen; its record then says running."""
        return session.adopt(session_id)

    @staticmethod
    def withdraw_start(session_id: str) -> bool:
        """Take back a launch no shell has taken yet. True when one was pending, so it can never run."""
        return session.launcher.Offer(session_id).withdraw()

    @staticmethod
    def pane_busy(session_id: str) -> bool:
        """Whether the shell in the session's first pane runs anything: an agent, or a startup file still going."""
        return session.agent_running(session_id)

    @staticmethod
    def panes() -> dict[str, dict[str, int]] | None:
        """{session: {pane ID: PID}} of every tmux pane there is, a person's own included; None if tmux did not answer."""
        return _tmux.panes()

    @staticmethod
    def agent_identity(session_id: str, pid: int) -> str | float | None:
        """The recorded identity (procid) of the agent `pid` of a session, running or ended."""
        record = records.load(closed=True)["sessions"].get(session_id) or {}
        return record.get("agent_identity") if record.get("agent_pid") == pid else None

    @staticmethod
    def stop_asked(session_id: str) -> float | None:
        """When agentop was asked to stop this session, which tells a session someone closed from an agent that died."""
        return (records.load(closed=True)["sessions"].get(session_id) or {}).get("stop_asked")

    @staticmethod
    def start_pending(session_id: str) -> bool:
        """Whether a launch is still offered to, or was taken by, the session's shell without being settled."""
        return session.launcher.Offer(session_id).dir.exists()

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
        return session.running(project=project, tool=tool)

    @staticmethod
    def get(id: str) -> Session:  # noqa: A002
        """A running session, by its id. Raises SessionNotFound."""
        found = next((s for s in session.running() if s.id == id), None)
        if found is None:
            raise SessionNotFound(f"No running session called {id}")
        return found

    @staticmethod
    def list_past(*, project: str | None = None, tool: str | None = None, limit: int | None = None) -> _list[PastSession]:
        """The sessions agentop started that have ended, newest first, or the newest `limit` of them."""
        return past_session.ended(project=project, tool=tool, limit=limit)

    @staticmethod
    def past_page(project: str, *, limit: int, cursor: str | None = None, query: str = "") -> tuple[_list[PastSession], str | None]:
        """A project's ended sessions after `cursor` that match `query`, `limit` of them, and the next page's cursor."""
        return past_session.page(project, limit=limit, cursor=cursor, query=query)

    @staticmethod
    def find_past(wanted: Callable[[str, str, str], bool]) -> _list[PastSession]:
        """The ended sessions `wanted(id, project, display_name)` picks, without reading the others' transcripts."""
        return past_session.find(wanted)

    @staticmethod
    def past_names(ids: _list[str]) -> _list[dict]:
        """The name and folder of ended sessions, without looking for any transcript."""
        return past_session.names(ids)

    @staticmethod
    def get_past(id: str) -> PastSession:  # noqa: A002
        found = next(iter(Sessions.find_past(lambda its_id, _project, _name: its_id == id)), None)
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

    update = staticmethod(session.update)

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
            return session.stop_agent(id)

    state_info = staticmethod(session.state_info)

    @staticmethod
    def use_feed(status_feed: feed.StatusFeed | None) -> None:
        """Read states from this feed instead of the service's socket: the service's own."""
        feed.use_local(status_feed)

    @staticmethod
    def uses_feed(status_feed: feed.StatusFeed) -> bool:
        return feed.is_local(status_feed)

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

    harness = staticmethod(harnesses.require)

    @staticmethod
    def typing(id: str, *, wait: bool = True, owner_input: bool = False) -> AbstractContextManager:  # noqa: A002
        """Hold the session's typing lock, for code that types into it by hand."""
        return harnesses.typing(id, wait=wait, owner_input=owner_input)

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
    def tmux_server_pid() -> int | None:
        return TmuxSession.server_pid()

    @staticmethod
    def add_transcript_archive(roots: Callable[[], _list[Path]]) -> None:
        """Where a plugin keeps copies of transcripts, looked in when the tool's own are gone."""
        transcripts.archive_roots = roots
