"""A project: a name, its folder ~/.agentop/projects/<name>/, agentop's record of it, and the sessions that belong to it."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agentop.core import events, past_session, project_records, records, session
from agentop.core.events import Event
from agentop.core.models import ProjectInfo, ProjectState, SessionNotFound
from agentop.core.past_session import PastSession
from agentop.core.session import Session
from agentop.results import OpsError


class Project:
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
        return project_records.folder(self.name)

    @property
    def meta_dir(self) -> Path:
        return project_records.meta_dir(self.name)

    def to_dict(self) -> dict:
        """The record as the API shows it: its fields, with `name` and `folder`."""
        return {**self.record, "name": self.name, "folder": str(self.dir)}

    def data_dir(self, plugin_id: str) -> Path:
        """Where a plugin keeps its own files for this project. Made on first use."""
        path = project_records.meta_dir(self.name) / plugin_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ------------------------------------------------------------------ sessions

    @property
    def sessions(self) -> list[Session]:
        return session.running(project=self.name)

    @property
    def past_sessions(self) -> list[PastSession]:
        return past_session.ended(project=self.name)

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
        """Start a session in this project, working in the project's folder unless told otherwise."""
        return session.start(tool, work_dir or str(self.dir), project=self.name, **start)

    def move_session(self, session_id: str, to: Project) -> None:
        session.update(session_id, project=to.name)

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
        self.record = project_records.save(self.name, welcome=welcome, instructions=instructions, settings=settings)

    def fill_in(self, *, welcome: str, instructions: str) -> None:
        """Give the project these texts where it has none, as one adopted before it had them."""
        self.record = project_records.fill_in(self.name, welcome, instructions)

    def close(self, *, while_running: bool = False) -> None:
        """Drop the project's record, keeping its folder. Refuses while its sessions run, unless `while_running`."""
        running = [] if while_running else self.sessions
        if running:
            raise OpsError(f"{self.name} still has running sessions: {', '.join(s.id for s in running)}")
        project_records.close(self.name)
        self.state = ProjectState.CLOSED

    def layout(self) -> dict | None:
        return project_records.read_layout(self.name)

    def set_layout(self, layout: dict) -> None:
        project_records.write_layout(self.name, layout)
