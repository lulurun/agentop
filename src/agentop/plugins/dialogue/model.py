"""Dialogue model: persisted metadata and runtime dialogue object."""

from __future__ import annotations

import fcntl
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentop import paths
from agentop.core import Projects, Sessions
from agentop.core import records as registry
from agentop.harnesses import get_agent

from .actor import Actor
from .scenarios.reader import load as load_scenario
from .status import DialogueStatus

LOG = logging.getLogger(__name__)

TURNS_FILE = "turns.jsonl"
# A dialogue in one of these has ended: its relay is over and its sessions are closed or closing.
FINISHED = frozenset(
    {
        DialogueStatus.STOPPED,
        DialogueStatus.COMPLETED,
        DialogueStatus.ERROR,
        DialogueStatus.AGENT_REPEATEDLY_MISSING_DELIMITER,
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


OWNER = "dialogue"


def dialogues_dir() -> Path:
    """Where dialogues are: each is a project of the plugin's, ~/.agentop/projects/<scenario>_<brief>_<id>/."""
    return paths.projects_dir()


def _legacy_dir() -> Path:
    return paths.plugins_dir() / "dialogue" / "dialogues"


def _migrate() -> None:
    """Move dialogues from the plugin's own folder, from before projects, into projects of their own."""
    legacy = _legacy_dir()
    if not legacy.is_dir():
        return
    for old in sorted(legacy.iterdir()):
        name = old.name
        if not (old / "meta.json").is_file() or not Projects.is_valid_name(name) or Projects.folder(name).exists():
            LOG.warning("Dialogue %s left in %s: it can't be a project's folder", name, legacy)
            continue
        Projects.folder(name).parent.mkdir(parents=True, exist_ok=True)
        old.rename(Projects.folder(name))
        Projects.adopt(name, owner=OWNER)
        try:
            data = json.loads((Projects.folder(name) / "meta.json").read_text())
        except (OSError, ValueError):
            data = {}
        for session in (data.get("session_a"), data.get("session_b")):
            if session:
                registry.move_session(session, name)
    if not any(legacy.iterdir()):
        legacy.rmdir()


def dialogue_names() -> list[str]:
    """Every dialogue's folder name, newest first."""
    _migrate()
    found = [p for p in Projects.list(owner=OWNER) if (p.dir / "meta.json").is_file()]
    return [p.name for p in sorted(found, key=lambda p: (p.dir / "meta.json").stat().st_mtime, reverse=True)]


def is_dialogue(name: str) -> bool:
    found = Projects.find(name)
    return bool(found and found.owner == OWNER and (Projects.folder(name) / "meta.json").is_file())


def project_sessions(project: str) -> set[str]:
    """The tmux sessions agentop's records put in the project, whether their agent runs, has exited or never came up."""
    return {name for name, record in registry.load(closed=True)["sessions"].items() if record["project"] == project}


def end_note(meta: "DialogueMeta") -> str:
    reason = f" ({meta.error})" if meta.error else ""
    return (
        f"The dialogue has ended: {meta.status}{reason}. Its messages are in turns.jsonl and what the agents wrote "
        "is in progress.md and deliverables/. Read them, write what it came to in summary.md, and tell the owner."
    )


@dataclass
class DialogueMeta:
    id: str
    session_a: str
    session_b: str
    agent_a: str
    agent_b: str
    max_turns: int
    start_time: str
    status: str
    pid: int | None = None
    pid_started: str | float | None = None
    error: str | None = None
    scenario_name: str = ""
    brief_name: str = ""
    end_time: str | None = None

    def _dir(self) -> Path:
        if self.scenario_name and self.brief_name:
            return dialogues_dir() / f"{self.scenario_name}_{self.brief_name}_{self.id}"
        return dialogues_dir() / self.id

    def _meta_path(self) -> Path:
        return self._dir() / "meta.json"

    def log_path(self) -> Path:
        return self._dir() / "dialogue.log"

    def progress_path(self) -> Path:
        return self._dir() / "progress.md"

    def turns_path(self) -> Path:
        return self._dir() / TURNS_FILE

    def record_turn(self, turn: int, side: str, name: str, status: str, body: str) -> None:
        """Append one message an agent sent to turns.jsonl, the dialogue's transcript."""
        line = {"turn": turn, "side": side, "name": name, "status": status, "body": body, "at": _now()}
        with open(self.turns_path(), "a") as f:
            f.write(json.dumps(line) + "\n")

    def save(self) -> None:
        self._dir().mkdir(parents=True, exist_ok=True)
        self._meta_path().write_text(
            json.dumps(
                {
                    "id": self.id,
                    "session_a": self.session_a,
                    "session_b": self.session_b,
                    "agent_a": self.agent_a,
                    "agent_b": self.agent_b,
                    "max_turns": self.max_turns,
                    "start_time": self.start_time,
                    "status": self.status,
                    "pid": self.pid,
                    "pid_started": self.pid_started,
                    "error": self.error,
                    "scenario_name": self.scenario_name,
                    "brief_name": self.brief_name,
                    "end_time": self.end_time,
                },
                indent=2,
            )
        )

    @contextmanager
    def _locked(self):
        """Writers of meta.json take turns, and each starts from what is on disk."""
        try:
            with open(self._meta_path()) as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                yield
        except FileNotFoundError:
            yield

    def _refresh(self) -> bool:
        current = DialogueMeta.load(self._dir().name)
        if current is None:
            return False
        self.__dict__.update(current.__dict__)
        return True

    def update(self, fields: dict) -> None:
        self.update_when(lambda current: True, fields)

    def update_when(self, allowed, fields: dict) -> bool:
        """Save fields onto the dialogue as it is on disk now, if `allowed(it)`. Others' writes since this was loaded are kept."""
        with self._locked():
            # Removed meanwhile: not brought back by a late write.
            if not self._refresh() or not allowed(self):
                return False
            for k, v in fields.items():
                setattr(self, k, v)
            if self.status in FINISHED and not self.end_time:
                self.end_time = _now()
            LOG.info("%s %s", self.id, self.status)
            self.save()
            return True

    @classmethod
    def create(
        cls,
        dialogue_id: str,
        session_a: str,
        session_b: str,
        agent_a: str,
        agent_b: str,
        max_turns: int,
        scenario_name: str = "",
        brief_name: str = "",
    ) -> DialogueMeta:
        meta = cls(
            id=dialogue_id,
            session_a=session_a,
            session_b=session_b,
            agent_a=agent_a,
            agent_b=agent_b,
            max_turns=max_turns,
            start_time=_now(),
            status=DialogueStatus.STARTING,
            scenario_name=scenario_name,
            brief_name=brief_name,
        )
        meta.save()
        return meta

    @classmethod
    def load(cls, dialogue_id: str) -> DialogueMeta | None:
        if is_dialogue(dialogue_id):
            name = dialogue_id
        else:
            # The end of a name is enough on the command line, when only one dialogue has it.
            matches = [n for n in dialogue_names() if n.endswith(dialogue_id)]
            if len(matches) != 1:
                return None
            name = matches[0]
        p = dialogues_dir() / name / "meta.json"
        try:
            data = json.loads(p.read_text())
            return cls(
                id=data["id"],
                session_a=data["session_a"],
                session_b=data["session_b"],
                agent_a=data["agent_a"],
                agent_b=data["agent_b"],
                max_turns=data["max_turns"],
                start_time=data["start_time"],
                status=data["status"],
                pid=data.get("pid"),
                pid_started=data.get("pid_started"),
                error=data.get("error"),
                scenario_name=data.get("scenario_name", ""),
                brief_name=data.get("brief_name", ""),
                end_time=data.get("end_time"),
            )
        except (json.JSONDecodeError, KeyError, TypeError):
            return None


class Party:
    """One of the dialogue's two agents: its session, and the Actor that takes its turns."""

    def __init__(self, agent, session: str, name: str):
        self.session = session
        self.actor = Actor(session, name, agent.idle_seconds, send_text=agent.deliver)

    def attach(self, stop_event) -> Party:
        self.actor.attach(stop_event)
        return self

    def stop(self) -> None:
        Sessions.stop(self.session)


class Dialogue:
    def __init__(
        self,
        meta: DialogueMeta,
        topic: str,
        instance_a: Party,
        instance_b: Party,
        role_a: str,
        role_b: str,
        opening: str | None = None,
    ):
        self.meta = meta
        self.topic = topic
        self.instance_a = instance_a
        self.instance_b = instance_b
        self.role_a = role_a
        self.role_b = role_b
        self.opening = opening

    @property
    def id(self) -> str:
        return self.meta.id

    @property
    def status(self) -> str:
        return self.meta.status

    @property
    def max_turns(self) -> int:
        return self.meta.max_turns

    @property
    def pid(self) -> int | None:
        return self.meta.pid

    def update(self, fields: dict) -> None:
        self.meta.update(fields)

    def log_path(self) -> Path:
        return self.meta.log_path()

    def progress_path(self) -> Path:
        return self.meta.progress_path()

    @classmethod
    def from_meta(cls, meta: DialogueMeta) -> Dialogue:
        folder = meta._dir()
        topic = (folder / "brief.md").read_text().strip()
        scenario = load_scenario(folder / "scenario.toml")

        agent_a = get_agent(meta.agent_a)
        agent_b = get_agent(meta.agent_b)
        instance_a = Party(agent_a, meta.session_a, scenario.name_a)
        instance_b = Party(agent_b, meta.session_b, scenario.name_b)

        return cls(
            meta=meta,
            topic=topic,
            instance_a=instance_a,
            instance_b=instance_b,
            role_a=scenario.role_a,
            role_b=scenario.role_b,
            opening=scenario.opening,
        )
