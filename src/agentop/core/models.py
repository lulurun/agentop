"""The core's objects: Session, PastSession and Project, their info and states, and the errors they raise (docs/0_02_core.md)."""

from __future__ import annotations

import enum
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

from agentop.core import events, feed, records, transcripts
from agentop.core.control import AgentInstance, foreground
from agentop.core.conversation import Message
from agentop.core.harness import Harness
from agentop.core.events import Event
from agentop.core.tmux import CapturePane, PasteError, Session as TmuxSession
from agentop.results import OpsError, StopResult

DEFAULT_PROJECT = records.DEFAULT_PROJECT


class SessionNotFound(OpsError):
    """No running session, or no ended one, has this id."""


class ProjectNotFound(OpsError):
    """No open project has this name."""


class NotReady(OpsError):
    """The session can't take what was to be typed now; nothing was typed. The message says why."""


class SessionState(str, enum.Enum):
    IDLE = "IDLE"
    NON_IDLE = "NON_IDLE"


class ProjectState(str, enum.Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class StateInfo:
    """A session's state, when it began, and where it was seen; `detail` is for people, not decisions."""

    state: SessionState
    since: float
    source: str
    detail: str = ""

    @classmethod
    def of(cls, published: feed.SessionStatus | None) -> StateInfo:
        if published is None:
            return cls(SessionState.NON_IDLE, 0.0, "unavailable", "unknown")
        state = SessionState.IDLE if published.state == "idle" else SessionState.NON_IDLE
        return cls(state, published.since, published.source, published.detail or published.state)


@dataclass(frozen=True)
class SessionInfo:
    """What stays the same while a session runs."""

    id: str
    project: str
    display_name: str
    description: str
    tool: str
    model: str | None
    work_dir: str
    tmux: str
    pid: int | None
    created_at: float | None
    started_at: float | None
    readonly: bool
    counted: bool
    conversation_id: str | None


@dataclass(frozen=True)
class ProjectInfo:
    """What a project is: its name, owner, folder and texts."""

    name: str
    owner: str
    dir: Path
    created_at: float | None
    welcome: str
    instructions: str
    settings: dict


@dataclass(frozen=True)
class ClearResult:
    old_conversation_id: str | None
    new_conversation_id: str | None


def _sessions():
    from agentop.core.sessions import Sessions

    return Sessions


class Session:
    """One running session: an agent CLI's chat process in a tmux session. A handle: it holds no thread, and reads live state on each access."""

    def __init__(self, record: dict, row: dict):
        self.id: str = row["name"]
        self.tmux: str = (row.get("tmux") or {}).get("session") or self.id
        self.project: str = record.get("project") or DEFAULT_PROJECT
        self.tool: str = row["tool"]
        self.work_dir: str = record.get("work_dir") or row.get("cwd") or ""
        self.display_name: str = record.get("display_name") or self.id
        self.description: str = record.get("description") or ""
        self.readonly: bool = bool(record.get("readonly"))
        self.counted: bool = record.get("counted", True) is not False
        self.pid: int | None = row.get("pid")
        self.started_at: float | None = record.get("agent_started")
        self.record = record
        self.row = row

    def __repr__(self) -> str:
        return f"Session({self.id!r}, {self.tool}, {self.project})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Session) and (self.id, self.pid) == (other.id, other.pid)

    def __hash__(self) -> int:
        return hash((self.id, self.pid))

    @property
    def label(self) -> str:
        """How a message from this session names it: project/display name."""
        return f"{self.project}/{self.display_name}"

    @property
    def harness(self) -> Harness:
        return _sessions().harness(self.tool)

    @property
    def info(self) -> SessionInfo:
        return SessionInfo(self.id, self.project, self.display_name, self.description, self.tool,
                           self.record.get("model"), self.work_dir, self.tmux, self.pid, self.record.get("created_at"),
                           self.started_at, self.readonly, self.counted, self.record.get("agent_session_id"))

    @property
    def state(self) -> SessionState:
        return self.state_info.state

    @property
    def state_info(self) -> StateInfo:
        return _sessions().state_info(self.id)

    @property
    def conversation_id(self) -> str | None:
        return self.harness.conversation_id(self.pid) or self.record.get("agent_session_id")

    def _alive(self) -> bool:
        try:
            process = psutil.Process(self.pid)
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE and foreground(process)
        except (psutil.Error, TypeError):
            return False

    # ------------------------------------------------------------------ send

    def send(self, prompt: str, *, sender: str | None = None, when_idle: bool = False) -> None:
        """Type a prompt into this session and submit it, the way its tool takes a paste. Raises NotReady.

        With `sender`, the prompt says who it is from. A tool queues a prompt sent during a turn;
        `when_idle` refuses one unless its input line is empty and idle.
        """
        if not prompt.strip():
            raise NotReady("The prompt is empty")
        if sender:
            prompt = f"[agentop send from {sender}]\n{prompt.strip()}"
        if when_idle and (problem := self.input_problem()):
            raise NotReady(f"{self.display_name} can't take a prompt now: {problem}")
        try:
            self.harness.deliver(self.tmux, prompt)
        except PasteError as exc:
            raise NotReady(f"The prompt didn't reach {self.display_name}: {exc}") from exc
        events.emit("send_message", self.id, session=self, text=prompt, kind="message")

    def send_command(self, command: str) -> None:
        """A slash command, such as /model or /exit, typed and submitted."""
        TmuxSession.send_keys(self.tmux, command, "Enter")
        events.emit("send_message", self.id, session=self, text=command, kind="command")

    def send_keys(self, *keys: str) -> None:
        TmuxSession.send_keys(self.tmux, *keys)
        events.emit("send_message", self.id, session=self, text=" ".join(keys), kind="keys")

    def input_problem(self) -> str | None:
        """Why its input line can't take a prompt now, or None when it can."""
        return self.harness.input_problem(CapturePane.screen(self.tmux, True))

    # ------------------------------------------------------------------ read

    def read(self, *, scrollback: bool = False, escapes: bool = False) -> str:
        """What the agent shows: its screen, or with `scrollback` the history above it too."""
        return CapturePane.scrollback(self.tmux) if scrollback else CapturePane.screen(self.tmux, escapes)

    def messages(self, *, since: int = 0) -> list[Message] | None:
        """The conversation so far, from the tool's transcript; None when it keeps none agentop can read."""
        conversation = self.conversation_id
        if not conversation:
            return None
        found = transcripts.read_conversation(self.tool, conversation)
        return found[since:] if found else None

    def last_reply(self) -> str | None:
        """The last reply, from the transcript, else the screen."""
        for message in reversed(self.messages() or []):
            if message.role == "assistant" and message.text.strip():
                return message.text
        return self.read(scrollback=True) or None

    # ------------------------------------------------------------------ wait

    def wait(self, state: SessionState = SessionState.IDLE, *, after: float | None = None,
             timeout: float | None = None, poll: float = 0.5,
             stop: Callable[[], bool] | None = None) -> StateInfo | None:
        """The first state that is `state` and began at or after `after`; None once `stop()` is true.

        Raises TimeoutError, or SessionNotFound once the session ends.
        """
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        while True:
            if stop is not None and stop():
                return None
            info = self.state_info
            if info.state == state and (after is None or info.since >= after):
                return info
            if not TmuxSession.has(self.tmux):
                raise SessionNotFound(f"{self.display_name} has ended")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.display_name} was not {state.value} within {timeout:g}s")
            time.sleep(poll)

    # ------------------------------------------------------------------ lifecycle

    def clear(self) -> ClearResult:
        """A new conversation in the same process, by the tool's clear command. Raises NotReady."""
        if not self._alive():
            exited = self.pid is None or not psutil.pid_exists(self.pid)
            raise NotReady(f"{self.display_name}'s agent has exited" if exited
                           else f"{self.display_name}'s agent isn't running in the foreground, so it can't be cleared")
        old = self.conversation_id
        try:
            self.harness.clear_context(self.tmux, self.pid, self._alive)
        except PasteError as exc:
            raise NotReady(f"{self.display_name} wasn't cleared: {exc}") from exc
        new = self.harness.conversation_id(self.pid)
        events.emit("clear", self.id, session=self, old_conversation_id=old, new_conversation_id=new)
        return ClearResult(old, new)

    def stop(self, **kwargs) -> StopResult:
        """Ask the agent to quit, then end its tmux session. Takes AgentInstance.stop's pinned-pane arguments."""
        return AgentInstance(self.harness, self.tmux).stop(**kwargs)

    # ------------------------------------------------------------------ hooks, for this session

    def on_stop(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("stop", fn, self.id)

    def on_clear(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("clear", fn, self.id)

    def on_send(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("send_message", fn, self.id)

    def on_change(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("change", fn, self.id)


@dataclass(frozen=True)
class PastSession:
    """A session agentop started that has ended: read it, resume it, or delete it."""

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
        return _sessions().start(self.tool, self.work_dir, **{**fields, **start}, on_progress=on_progress)

    def delete(self) -> None:
        """The conversation from the tool's own store, and every record of it."""
        try:
            _sessions().harness(self.tool).delete_session(self.conversation_id)
        except (OSError, NotImplementedError) as exc:
            raise OpsError(str(exc)) from exc
        records.remove_agent_session(self.tool, self.conversation_id)


class Project:
    """A project: a name, its folder ~/.agentop/projects/<name>/, agentop's record of it, and the sessions that belong to it."""

    def __init__(self, name: str, record: dict, state: ProjectState = ProjectState.OPEN):
        self.name = name
        self.record = record
        self.state = state

    def __repr__(self) -> str:
        return f"Project({self.name!r}, {self.state.value})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Project) and (self.name, self.state) == (other.name, other.state)

    def __hash__(self) -> int:
        return hash(self.name)

    @property
    def info(self) -> ProjectInfo:
        return ProjectInfo(self.name, self.owner, self.dir, self.created_at, self.welcome, self.instructions, self.settings)

    @property
    def owner(self) -> str:
        return self.record.get("owner") or ""

    @property
    def created_at(self) -> float | None:
        return self.record.get("created_at")

    @property
    def welcome(self) -> str:
        return self.record.get("welcome") or ""

    @property
    def instructions(self) -> str:
        return self.record.get("instructions") or ""

    @property
    def settings(self) -> dict:
        return self.record.get("settings") or {}

    @property
    def dir(self) -> Path:
        from agentop.core import projects

        return projects.folder(self.name)

    def data_dir(self, plugin_id: str) -> Path:
        """Where a plugin keeps its own files for this project. Made on first use."""
        from agentop.core import projects

        path = projects.meta_dir(self.name) / plugin_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ------------------------------------------------------------------ sessions

    @property
    def sessions(self) -> list[Session]:
        return _sessions().list(project=self.name)

    @property
    def past_sessions(self) -> list[PastSession]:
        return _sessions().list_past(project=self.name)

    def get_session(self, name_or_id: str) -> Session:
        """A running session of this project, by its display name or id, ignoring case. Raises SessionNotFound, or OpsError when several match."""
        wanted = name_or_id.lower()
        running = self.sessions
        found = [s for s in running if s.display_name.lower() == wanted] or [s for s in running if s.id.lower() == wanted]
        if len(found) > 1:
            names = [s.id for s in found]
            raise OpsError(f"Several sessions in {self.name} are called '{name_or_id}': {', '.join(names)}", matches=names)
        if not found:
            raise SessionNotFound(f"No running session called '{name_or_id}' in {self.name}")
        return found[0]

    def get_past_session(self, id: str) -> PastSession:  # noqa: A002
        """An ended session of this project, by the id it had while it ran. Raises SessionNotFound."""
        found = next((p for p in self.past_sessions if p.id == id), None)
        if found is None:
            raise SessionNotFound(f"No ended session called '{id}' in {self.name}")
        return found

    def start_session(self, tool: str, work_dir: str | None = None, **start) -> Session:
        """Sessions.start in this project, working in the project's folder unless told otherwise."""
        return _sessions().start(tool, work_dir or str(self.dir), project=self.name, **start)

    def move_session(self, session_id: str, to: Project) -> None:
        _sessions().update(session_id, project=to.name)

    def on_session_start(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        """Hear this project's sessions start. Returns the call that stops it."""
        return events.on("start", lambda event: event.payload["session"].project == self.name and fn(event))

    def on_session_stop(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        def heard(event):
            if (records.load(closed=True)["sessions"].get(event.session_id) or {}).get("project") == self.name:
                fn(event)

        return events.on("stop", heard)

    # ------------------------------------------------------------------ record

    def save(self, *, welcome: str | None = None, instructions: str | None = None, settings: dict | None = None) -> None:
        """Change the project's texts or settings."""
        from agentop.core import projects

        self.record = projects.save(self.name, welcome=welcome, instructions=instructions, settings=settings)

    def close(self) -> None:
        """Drop the project's record, keeping its folder. Refuses while its sessions run."""
        from agentop.core import projects

        running = self.sessions
        if running:
            raise OpsError(f"{self.name} still has running sessions: {', '.join(s.id for s in running)}")
        projects.close(self.name)
        self.state = ProjectState.CLOSED

    def layout(self) -> dict | None:
        from agentop.core import projects

        return projects.read_layout(self.name)

    def set_layout(self, layout: dict) -> None:
        from agentop.core import projects

        projects.write_layout(self.name, layout)
