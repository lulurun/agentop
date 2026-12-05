"""agentop.core's interface: start, stop, clear and send to agent CLIs in tmux, read them, and hear what they do (docs/0_02_core.md)."""

from __future__ import annotations

import builtins
import enum
import math
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from agentop.core import drivers, events, feed, history, live, records, transcripts
from agentop.core import tmux as _tmux
from agentop.core.control import AgentInstance, foreground
from agentop.core.conversation import Message
from agentop.core.drivers.base import Driver
from agentop.core.events import Event
from agentop.core.tmux import CapturePane, PasteError, Session
from agentop.paths import state_dir
from agentop.results import OpsError, StartFailed, StartResult, StopResult

__all__ = [
    "Agent", "ClearResult", "Event", "Message", "NotReady", "PastSession", "SessionNotFound", "StartFailed",
    "StartSpec", "State", "Status", "StopResult",
    "add_transcript_archive", "attach_argv", "clear", "current_id", "driver", "get", "history_get",
    "history_list", "list", "on", "send", "start", "status", "stop", "typing", "update",
]

_list = builtins.list


class SessionNotFound(OpsError):
    """No running session, or no ended one, has this id."""


class NotReady(OpsError):
    """The session can't take what was to be typed now; nothing was typed. The message says why."""


class State(str, enum.Enum):
    IDLE = "idle"
    NON_IDLE = "non_idle"


@dataclass(frozen=True)
class Status:
    state: State
    since: float
    source: str
    detail: str = ""

    @classmethod
    def of(cls, published: feed.SessionStatus | None) -> Status:
        if published is None:
            return cls(State.NON_IDLE, 0.0, "unavailable", "unknown")
        state = State.IDLE if published.state == State.IDLE.value else State.NON_IDLE
        return cls(state, published.since, published.source, published.detail or published.state)


@dataclass(frozen=True)
class StartSpec:
    tool: str
    work_dir: str
    name: str
    project: str = records.DEFAULT_PROJECT
    display_name: str = ""
    description: str = ""
    model: str | None = None
    resume: str | None = None
    extra_dirs: tuple[str, ...] = ()
    params: dict = field(default_factory=dict)
    readonly: bool = False
    counted: bool = True


@dataclass(frozen=True)
class ClearResult:
    old_conversation_id: str | None
    new_conversation_id: str | None


# The service's feed, when this process is the service; other processes ask its socket.
_local_feed: feed.StatusFeed | None = None


def use_feed(status_feed: feed.StatusFeed | None) -> None:
    """Read status from this feed instead of the service's socket: the service's own."""
    global _local_feed
    _local_feed = status_feed


def _status(session_id: str) -> Status:
    if _local_feed is not None:
        return Status.of(_local_feed.latest(session_id))
    return Status.of(feed.fetch(state_dir(), session_id, timeout=0.5))


def driver(tool: str) -> Driver:
    found = drivers.get(tool)
    if found is None:
        raise OpsError(f"Unknown tool: {tool}")
    return found


class Agent:
    """One running session. A handle: it holds no thread, and reads live state on each access."""

    def __init__(self, record: dict, row: dict):
        self.id: str = row["name"]
        self.tmux: str = (row.get("tmux") or {}).get("session") or self.id
        self.project: str = record.get("project") or records.DEFAULT_PROJECT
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
        return f"Agent({self.id!r}, {self.tool}, {self.project})"

    @property
    def driver(self) -> Driver:
        return driver(self.tool)

    @property
    def status(self) -> Status:
        return _status(self.id)

    @property
    def conversation_id(self) -> str | None:
        return self.driver.conversation_id(self.pid) or self.record.get("agent_session_id")

    def _alive(self) -> bool:
        try:
            process = psutil.Process(self.pid)
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE and foreground(process)
        except (psutil.Error, TypeError):
            return False

    # ------------------------------------------------------------------ send

    def send_message(self, text: str, *, when_idle: bool = False) -> None:
        """A prompt, pasted and submitted the way the tool takes one. Raises NotReady.

        A tool queues a prompt sent during a turn; `when_idle` refuses one unless its input line is empty and idle.
        """
        if not text.strip():
            raise NotReady("The prompt is empty")
        if when_idle and (problem := self.input_problem()):
            raise NotReady(f"{self.display_name} can't take a prompt now: {problem}")
        try:
            self.driver.deliver(self.tmux, text)
        except PasteError as exc:
            raise NotReady(f"The prompt didn't reach {self.display_name}: {exc}") from exc
        events.emit("send_message", self.id, agent=self, text=text, kind="message")

    def send_command(self, command: str) -> None:
        """A slash command, such as /model or /exit, typed and submitted."""
        Session.send_keys(self.tmux, command, "Enter")
        events.emit("send_message", self.id, agent=self, text=command, kind="command")

    def send_keys(self, *keys: str) -> None:
        Session.send_keys(self.tmux, *keys)
        events.emit("send_message", self.id, agent=self, text=" ".join(keys), kind="keys")

    def input_problem(self) -> str | None:
        """Why its input line can't take a prompt now, or None when it can."""
        return self.driver.input_problem(CapturePane.screen(self.tmux, True))

    # ------------------------------------------------------------------ read

    def screen(self, *, escapes: bool = False) -> str:
        return CapturePane.screen(self.tmux, escapes)

    def scrollback(self) -> str:
        return CapturePane.scrollback(self.tmux)

    def messages(self, *, since: int = 0) -> _list[Message] | None:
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
        return self.scrollback() or None

    # ------------------------------------------------------------------ wait

    def wait(self, state: State = State.IDLE, *, after: float | None = None, timeout: float | None = None,
             poll: float = 0.5) -> Status:
        """The first status in `state` that began at or after `after`. Raises TimeoutError, or SessionNotFound once it ends."""
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        while True:
            status = self.status
            if status.state == state and (after is None or status.since >= after):
                return status
            if not Session.has(self.tmux):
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
            self.driver.clear_context(self.tmux, self.pid, self._alive)
        except PasteError as exc:
            raise NotReady(f"{self.display_name} wasn't cleared: {exc}") from exc
        new = self.driver.conversation_id(self.pid)
        events.emit("clear", self.id, agent=self, old_conversation_id=old, new_conversation_id=new)
        return ClearResult(old, new)

    def stop(self, **kwargs) -> StopResult:
        """Ask the agent to quit, then end its tmux session. Takes AgentInstance.stop's pinned-pane arguments."""
        return AgentInstance(self.driver, self.tmux).stop(**kwargs)

    # ------------------------------------------------------------------ hooks, for this session

    def on_stop(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("stop", fn, self.id)

    def on_clear(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("clear", fn, self.id)

    def on_send_message(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("send_message", fn, self.id)

    def on_change(self, fn: Callable[[Event], None]) -> Callable[[], None]:
        return events.on("change", fn, self.id)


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

    def messages(self) -> _list[Message]:
        return transcripts.read_conversation(self.tool, self.conversation_id)

    def stats(self) -> dict:
        return transcripts.transcript_stats(self.tool, self.conversation_id)

    def transcript_files(self) -> _list[Path]:
        return transcripts.files(self.tool, self.conversation_id)[1]

    def resume(self, *, name: str, on_progress: Callable[[str], None] | None = None, **spec) -> Agent:
        """A new running session holding this conversation, in the same project and work dir."""
        fields = dict(tool=self.tool, work_dir=self.work_dir, name=name, project=self.project,
                      display_name=self.display_name, description=self.description, resume=self.conversation_id)
        return start(StartSpec(**{**fields, **spec}), on_progress=on_progress)

    def delete(self) -> None:
        """The conversation from the tool's own store, and every record of it."""
        try:
            driver(self.tool).delete_session(self.conversation_id)
        except (OSError, NotImplementedError) as exc:
            raise OpsError(str(exc)) from exc
        records.remove_agent_session(self.tool, self.conversation_id)


# ---------------------------------------------------------------------- module functions


def _running(rows: _list[dict] | None = None) -> _list[Agent]:
    saved = records.load()["sessions"]
    if rows is None:
        rows = live.sessions({name for name, record in saved.items() if record.get("managed")})
    return [Agent(saved.get(row["name"]) or {}, row) for row in rows if row.get("managed")]


def list(*, project: str | None = None, tool: str | None = None) -> _list[Agent]:  # noqa: A001
    """The sessions running now."""
    return [a for a in _running() if (project is None or a.project == project) and (tool is None or a.tool == tool)]


def get(id: str) -> Agent:  # noqa: A002
    """A running session, by its id. Raises SessionNotFound."""
    found = next((a for a in _running() if a.id == id), None)
    if found is None:
        raise SessionNotFound(f"No running session called {id}")
    return found


def history_list(*, project: str | None = None, tool: str | None = None) -> _list[PastSession]:
    """The sessions agentop started that have ended, newest first."""
    running = live.sessions({name for name, record in records.load()["sessions"].items() if record.get("managed")})
    items = history.past_sessions([{"id": r["name"], "session_id": r.get("session_id")} for r in running], math.inf)
    return [PastSession.of(i) for i in items if (project is None or i["project"] == project) and (tool is None or i["tool"] == tool)]


def history_get(id: str) -> PastSession:  # noqa: A002
    found = next((p for p in history_list() if p.id == id), None)
    if found is None:
        raise SessionNotFound(f"No ended session called {id}")
    return found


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


def start(spec: StartSpec, *, on_progress: Callable[[str], None] | None = None) -> Agent:
    """Write the session's record, launch the tool in a new tmux session, and return once its process is up. Raises StartFailed."""
    tool = driver(spec.tool)
    if Session.has(spec.name):
        raise StartFailed(f"A tmux session called {spec.name} already exists")
    record = {"managed": True, "tool": spec.tool, "work_dir": spec.work_dir, "created_at": time.time(), "step": None,
              "display_name": spec.display_name or spec.name, "description": spec.description or None,
              "model": spec.model, "readonly": True if spec.readonly else None, "counted": False if not spec.counted else None}
    records.upsert_session(spec.name, {"project": spec.project, **record})
    params = dict(spec.params)
    if spec.model:
        params["model"] = spec.model
    if spec.extra_dirs:
        params["add_dir"] = spec.extra_dirs[0]
    try:
        if spec.resume:
            result: StartResult = tool.resume_session(spec.resume, spec.work_dir, spec.display_name, name=spec.name,
                                                      on_progress=on_progress, params=params)
        else:
            result = tool.start_session(spec.work_dir, spec.display_name, params, name=spec.name, on_progress=on_progress)
    except StartFailed as exc:
        records.upsert_session(spec.name, {"status": "failed", "error": str(exc)})
        raise
    records.upsert_session(result.name, {
        "status": "running", "error": None, "agent_session_id": result.agent_session_id or spec.resume,
        "agent_pid": result.pid, "agent_started": result.agent_started,
    })
    saved = records.load(closed=True)["sessions"][result.name]
    agent = Agent(saved, {"name": result.name, "tool": spec.tool, "pid": result.pid, "cwd": spec.work_dir,
                          "tmux": {"session": result.name}, "managed": True})
    events.emit("start", agent.id, agent=agent)
    return agent


def stop(id: str, **kwargs) -> StopResult:  # noqa: A002
    """Stop a session; one whose agent has already exited has its tmux session ended. Raises SessionNotFound."""
    try:
        return get(id).stop(**kwargs)
    except SessionNotFound:
        record = records.load(closed=True)["sessions"].get(id)
        if not (record and record.get("managed") and record.get("tool") and Session.has(id)):
            raise
        return AgentInstance(driver(record["tool"]), id).stop()


def status(id: str) -> Status:  # noqa: A002
    """A session's status, without looking for its process: NON_IDLE `unknown` when none is known."""
    return _status(id)


def clear(id: str) -> ClearResult:  # noqa: A002
    return get(id).clear()


def send(id: str, text: str) -> None:  # noqa: A002
    get(id).send_message(text)


def on(event: str, handler: Callable[[Event], None]) -> Callable[[], None]:
    """Hear every session's `event`: start, stop, clear, send_message or change."""
    return events.on(event, handler)


def typing(id: str, *, wait: bool = True, owner_input: bool = False) -> AbstractContextManager:  # noqa: A002
    """Hold the session's typing lock, for code that types into it by hand."""
    from agentop.core.drivers.base import typing as hold

    return hold(id, wait=wait, owner_input=owner_input)


def current_id() -> str | None:
    """The session whose tmux pane this process runs in, if agentop started it."""
    name = Session.current()
    if not name:
        return None
    record = records.load()["sessions"].get(name)
    return name if record and record.get("managed") else None


def attach_argv(id: str, *, read_only: bool) -> _list[str]:  # noqa: A002
    return _tmux.argv("-u", "attach-session", *(["-f", "read-only,ignore-size"] if read_only else []),
                      "-t", _tmux.session_target(id))


def add_transcript_archive(roots: Callable[[], _list[Path]]) -> None:
    """Where a plugin keeps copies of transcripts, looked in when the tool's own are gone."""
    transcripts.archive_roots = roots
