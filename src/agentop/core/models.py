"""The core's plain data: states, the info of a session and of a project, results, and the errors the core raises (docs/0_02_core.md).

Nothing here acts on a session or a project: the objects that do are in session.py, past_session.py and project.py.
This module imports nothing from the core, so every other module can import it.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from pathlib import Path

# The longest prompt agentop types into a session, and the control characters that mustn't reach a terminal.
PROMPT_MAX_CHARS = 100_000
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")


class OpsError(Exception):
    """An operation that couldn't be done. The message is for the user. `matches` lists the sessions a name was ambiguous between."""

    def __init__(self, message: str, matches: list[str] | None = None):
        super().__init__(message)
        self.matches = matches or []


class StartFailed(OpsError):
    """A start that failed. `name` is the tmux session kept so its screen shows the error, or None if none was made."""

    def __init__(self, message: str, name: str | None = None):
        super().__init__(message)
        self.name = name


@dataclass(frozen=True)
class StartResult:
    name: str  # the tmux session, which is also the session's name
    pid: int
    agent_started: float | None = None  # with pid, tells this process from a later one given the same pid
    agent_session_id: str | None = None  # the tool's own session ID, when known at launch


@dataclass(frozen=True)
class StopResult:
    sent_exit: bool
    exited: bool
    forced: bool  # the agent was still running when its tmux session was killed
    tmux_killed: bool


@dataclass(frozen=True)
class Sent:
    name: str
    tmux: str


class SessionNotFound(OpsError):
    """No running session, or no ended one, has this id."""


class ProjectNotFound(OpsError):
    """No open project has this name."""


class NotReady(OpsError):
    """The session can't take what was to be typed now; nothing was typed. The message says why."""


class PromptNotSubmitted(NotReady):
    """Prompt submission was rejected before interacting with the input line."""


class ProjectError(ValueError):
    """A project can't be made, changed or closed as asked. The message says why."""


class SessionState(str, enum.Enum):
    IDLE = "IDLE"
    NON_IDLE = "NON_IDLE"


class ProjectState(str, enum.Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class SessionStatus:
    """A session's status as the feed publishes it: `state` is idle or non_idle."""

    session_id: str
    state: str
    since: float
    source: str
    event: str = ""
    # What the state is made of, for people: idle, done, working, input or unknown.
    detail: str = ""

    @classmethod
    def of(cls, session_id: str, detail: str, since: float, source: str, event: str = "") -> SessionStatus:
        """A status from its detail, the two states following from it."""
        return cls(session_id, "idle" if detail in ("idle", "done") else "non_idle", since, source, event, detail)


@dataclass(frozen=True)
class StateInfo:
    """A session's state, when it began, and where it was seen; `detail` is for people, not decisions."""

    state: SessionState
    since: float
    source: str
    detail: str = ""

    @classmethod
    def of(cls, published: SessionStatus | None) -> StateInfo:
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
    """What a project is: its name, owner and folder."""

    name: str
    owner: str
    dir: Path
    created_at: float | None
    settings: dict


@dataclass(frozen=True)
class ClearResult:
    old_conversation_id: str | None
    new_conversation_id: str | None
