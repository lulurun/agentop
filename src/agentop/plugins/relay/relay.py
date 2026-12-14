"""Relay role sessions and persisted state."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

import psutil

from agentop import harnesses, jsonfile, ops, paths
from agentop.core import OpsError, Project, Projects
from agentop.core import records as registry
from agentop.core.tmux import Session
from agentop.harnesses import catalogue
from agentop.plugin import read_flags

from . import meter, proc, role_instructions, telemetry
from .names import OWNER

LOG = logging.getLogger(__name__)
STATE_SCHEMA = 2
ROLE_NAMES = {"paxton": "Paxton", "fox": "Fox"}
LOCK_WAIT_SECONDS = 60
_HELD_LOCK = ContextVar('relay_held_lock', default=None)


class Conflict(ValueError):
    pass


class UnsupportedState(Conflict):
    pass


def enabled() -> bool:
    flags = read_flags(paths.state_dir() / 'plugins.json') or {}
    flag = flags.get(OWNER)
    return isinstance(flag, dict) and flag.get('enabled') is True

def catalog(include_absent: bool) -> list[dict]:
    installed = [agent.name for agent in harnesses.installed()]
    quota = harnesses.quotas(installed)
    return [
        {"tool": agent.name, "installed": agent.name in installed,
         "models": [asdict(model) for model in agent.listed_models()] or
                   [{"id": None, "label": "Configured default", "tier": None}],
         "quota": quota.get(agent.name), "discovery": catalogue.describe(agent)}
        for agent in harnesses.AGENTS if include_absent or agent.name in installed
    ]


def pair(tool: str, model: str | None) -> dict:
    agent = harnesses.get_agent(tool)
    if agent is None:
        raise ValueError(f"Unknown agent CLI {tool!r}")
    if not harnesses.installed([agent]):
        raise ValueError(f"{tool} is not installed")
    return {"tool": tool, "model": agent.model_id(model, agent.listed_models()) if model is not None else None}


def lock_holder(path: Path) -> str:
    """Who holds an flock on `path`, as far as the kernel and the process table tell."""
    try:
        inode = str(path.stat().st_ino)
        for line in Path('/proc/locks').read_text().splitlines():
            fields = line.split()
            if fields[1] == 'FLOCK' and fields[5].rsplit(':', 1)[-1] == inode:
                pid = int(fields[4])
                if any(f.path == str(path) for f in psutil.Process(pid).open_files()):
                    found = proc.describe(pid)
                    age = f', running {int(time.time() - found["started"])}s' if found['started'] else ''
                    return f'held by pid {pid}{age}: {found["command"]}'
    except (OSError, ValueError, IndexError, psutil.Error):
        pass
    return 'holder not identified'


def _flock(lock, path: Path, wait: bool, bounded: bool) -> None:
    if not wait or not bounded:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Conflict(f'The Relay lock stayed busy for {LOCK_WAIT_SECONDS:g}s; {lock_holder(path)}. '
                               'The lock file is left in place. Retry once that process finishes.') from None
            time.sleep(0.01)


@contextmanager
def locked(project: str, *, wait: bool = True, bounded: bool = True):
    """Hold the project's state lock. Supervisors pass bounded=False: giving up would kill their turn."""
    meta = Projects.meta_dir(project)
    path = meta / "relay.lock"
    if not path.exists():
        # Check before creating a lock file in an unsupported project.
        try:
            _read_state(meta / "relay.json")
        except UnsupportedState:
            raise
        except (OSError, ValueError):
            pass
    with path.open("a") as lock:
        _flock(lock, path, wait, bounded)
        token = _HELD_LOCK.set((project, os.getpid()))
        try:
            yield
        finally:
            _HELD_LOCK.reset(token)


def fresh(roles=None):
    return {'schema_version': STATE_SCHEMA, 'roles': roles or {}, 'plans': {}, 'current_plan': None,
            'queued_plan': None, 'run_state': 'idle', 'workers': {}, 'questions': {},
            'messages': {}, 'events': [], 'fox_usage': {}}


def check_schema(data: dict) -> None:
    if not isinstance(data, dict):
        raise UnsupportedState('Relay state in .project/relay.json must be a JSON object')
    if data.get('schema_version') != STATE_SCHEMA:
        found = repr(data['schema_version']) if 'schema_version' in data else 'missing'
        raise UnsupportedState(
            f'Unsupported Relay state schema in .project/relay.json (found {found}, expected {STATE_SCHEMA}). '
            'The file was left unchanged.'
        )


_REVISIONS = {
    'questions': ('revision', 'recommendation_revision', 'answer_revision', 'score_revision'),
    'workers': ('recommendation_revision',),
    'messages': ('question_revision', 'recommendation_revision', 'answer_revision', 'cancellation_revision'),
}
_SUBMISSIONS = ('pending', 'prepared', 'attempted', 'not_submitted', 'submitted', 'acknowledged', 'uncertain')


def check_optional_fields(data):
    pin = data.get('next_direction_track')
    if pin is not None and (not isinstance(pin, str) or not re.fullmatch(r'track/[1-9][0-9]*', pin)):
        raise UnsupportedState('Invalid next_direction_track in Relay state. Inspect .project/relay.json')
    for section, fields in _REVISIONS.items():
        for record in data.get(section, {}).values():
            for field in fields:
                minimum = 0 if field == 'answer_revision' else 1
                if field in record and (type(record[field]) is not int or record[field] < minimum):
                    raise UnsupportedState(f'Invalid {field} on Relay record {record.get("id")}')
    for question in data.get('questions', {}).values():
        predicate = question.get('obsolete_if')
        if predicate is not None and (not isinstance(predicate, dict) or not isinstance(predicate.get('ids'), list)
                                      or not isinstance(predicate.get('plan'), str)):
            raise UnsupportedState(f'Invalid obsolete_if on Relay question {question.get("id")}')
        if not isinstance(question.get('snapshot', {}), dict):
            raise UnsupportedState(f'Invalid snapshot on Relay question {question.get("id")}')
    for plan in data.get('plans', {}).values():
        if 'revision' in plan and (type(plan['revision']) is not int or plan['revision'] < 1):
            raise UnsupportedState(f'Invalid revision on Relay plan {plan.get("id")}')
    for section in ('usage_v1', 'budget_revisions', 'budget_reservations', 'supervised', 'grants',
                    'worktrees', 'scripts'):
        if section in data and not isinstance(data[section], dict):
            raise UnsupportedState(f'Invalid {section} in Relay state')
    areas = data.get('work_areas', [])
    if not isinstance(areas, list) or any(not isinstance(a, dict) or a.get('mode') not in ('rw', 'ro')
                                          or not isinstance(a.get('path'), str) for a in areas):
        raise UnsupportedState('Invalid work_areas in Relay state')
    for key in ('epochs', 'threads', 'streams', 'rows', 'coverage'):
        if not isinstance(data.get('usage_v1', {}).get(key, {}), dict):
            raise UnsupportedState(f'Invalid usage_v1.{key} in Relay state')
    if any(not isinstance(r, list) or any(not isinstance(v, dict) or v.get('revision') != i
                                          for i, v in enumerate(r, 1))
           for r in data.get('budget_revisions', {}).values()):
        raise UnsupportedState('Invalid budget revision history in Relay state')
    for message in data.get('messages', {}).values():
        if ('submission' in message and message['submission'] not in _SUBMISSIONS
                or 'disposition' in message and message['disposition'] not in ('active', 'superseded')):
            raise UnsupportedState(f'Invalid delivery lifecycle on Relay effect {message.get("id")}')


def _read_state(path: Path, data=None, *, view=None, recover=False) -> dict:
    from . import journal

    if data is None:
        data = json.loads(path.read_text())
    if isinstance(data, dict) and data.get('schema_version') == journal.SCHEMA and 'storage_generation' in data:
        data = journal.read(path, data, view, recover=recover)
    check_schema(data)
    check_optional_fields(data)
    return data


def load(project: str, *, view=None) -> dict:
    from . import journal

    path = Projects.meta_dir(project) / 'relay.json'
    try:
        return _read_state(path, view=view, recover=_HELD_LOCK.get() == (project, os.getpid()))
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return fresh()


def state(project: str) -> dict:
    try:
        return load(project)
    except UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f"Cannot read {project} Relay state: {exc}") from exc


def save(project: str, data: dict) -> None:
    from . import journal

    path = Projects.meta_dir(project) / 'relay.json'
    check_schema(data)
    check_optional_fields(data)
    try:
        previous = json.loads(path.read_text())
        if not isinstance(previous, dict):
            check_schema(previous)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        previous = None
    if isinstance(previous, dict) and previous.get('schema_version') == journal.SCHEMA and 'storage_generation' in previous:
        if _HELD_LOCK.get() != (project, os.getpid()):
            raise Conflict('Relay schema-3 writes require the project lock')
        journal.save(path, previous, data)
        return
    if isinstance(data, journal.State):
        raise Conflict('Relay storage changed during this operation. Reload and retry.')
    if previous is not None:
        check_schema(previous)
        check_optional_fields(previous)
        if previous == data:
            return
    jsonfile.write_json_atomic(path, data)


def selected(project: Project, role: str) -> dict:
    return project.settings[role]


def require_role(project: Project, data: dict, here, role: str) -> None:
    session = data["roles"].get(role, {}).get("session")
    if here and here[:2] != (session, project.name):
        raise Conflict(f"Run this in {project.name}'s {ROLE_NAMES[role]} session")


def start_params(selection: dict) -> dict:
    return {"model": selection["model"]} if selection["model"] is not None else {}


def orientation(project: Project, role: str) -> str:
    name, folder = project.name, str(project.dir)
    files = f"{folder}/{role_instructions.FILES[role]} and {folder}/{role_instructions.GUIDE}"
    return (f"You are {ROLE_NAMES[role]} for the Relay project {name}. The project folder is {folder}.\n\n"
            f"Read {files} completely now, and again after /clear or context compaction, then do as the skill says.")


def ensure_role(project: Project, data: dict, role: str, *, defer_prompt: bool = False) -> dict:
    name = project.name
    previous = data["roles"].get(role, {})
    old_session = previous.get("session")
    live = Session.list_all()
    if live is None:
        raise OpsError("Could not check tmux sessions. Retry once tmux is available")
    records = registry.load()["sessions"]
    record = records.get(old_session, {})
    if old_session in live:
        if previous.get("startup_error") or record.get("status") != "running" or not previous.get("ready"):
            raise Conflict(f"Inspect {old_session}; startup is uncertain. Close its tmux session before retrying")
        if role == "fox":
            protect_input(name, old_session, "guarded")
        return previous

    selection = selected(project, role)
    pair(**selection)
    role_instructions.write(project)
    tool = selection["tool"]
    agent = harnesses.get_agent(tool)
    label = ROLE_NAMES[role]
    session = agent.new_session_name(label)
    resume = record.get("agent_session_id") if record.get("tool") == tool else None
    resume = resume or previous.get("resume_from")
    can_resume = bool(resume and agent.get_resume_cmd(resume))
    entry = {"session": session, "generation": session, "ready": False, "resume_from": resume,
             "oriented": not defer_prompt and can_resume and previous.get("oriented", False)}
    data["roles"][role] = entry
    telemetry.replace_role(data, old_session)
    meter.anchor(data, session, tool, role, data.get("current_plan"), thread=resume if can_resume else None)
    save(name, data)

    params = start_params(selection)
    if role == "fox":
        protect_input(name, session, "guarded")
    try:
        if can_resume:
            ops.resume_session(tool, resume, str(project.dir), label, name=session, project=name, params=params)
        else:
            ops.start(tool, str(project.dir), label, params, name=session, project=name)
        if not defer_prompt:
            ops.first_prompt(session, orientation(project, role), label)
    except (OpsError, OSError) as exc:
        entry["startup_error"] = str(exc)
        save(name, data)
        raise
    entry.update(ready=True, oriented=not defer_prompt)
    from .upgrade import mark_refreshed

    mark_refreshed(data, role, 'new session')
    save(name, data)
    return entry


def protect_input(project: str, session: str, policy: str) -> None:
    registry.upsert_session(session, {
        "project": project, "human_input": policy,
        "human_input_notice": "For new requests, please talk to Paxton.",
    })


def sync_input_policies(project: str, data: dict) -> None:
    records = registry.load()["sessions"]
    targets = {w["session"]: "locked" for w in data["workers"].values() if w["status"] == "open"}
    if fox := data["roles"].get("fox", {}).get("session"):
        targets[fox] = "guarded"
    for session, policy in targets.items():
        record = records.get(session, {})
        if record.get("project") == project and record.get("managed") and record.get("human_input") != policy:
            protect_input(project, session, policy)


def text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} needs nonempty text")
    return value.strip()


def _items(value, field: str) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} needs a nonempty list")
    return value


def create_project(name: str, selections: dict) -> dict:
    """Create or recover Paxton."""
    if name == Projects.DEFAULT or not Projects.is_valid_name(name):
        raise ValueError("Choose a non-default project name (1–96 lowercase letters, digits, '-' or '_')")
    settings = {role: pair(selections[role]["tool"], selections[role].get("model"))
                for role in ROLE_NAMES}
    project = Projects.find(name)
    if project is None:
        project = Projects.create(name, owner=OWNER, fresh=True, settings=settings)
    if project.owner != OWNER or {r: project.settings.get(r) for r in ROLE_NAMES} != settings:
        raise Conflict(f"{name} is already in use with different project settings")
    from .engine import pin_next_track

    with locked(name):
        data = state(name)
        if not (Projects.meta_dir(name) / 'relay.json').exists():
            pin_next_track(project, data)
            save(name, data)
        if data["run_state"] == "closed":
            raise Conflict(f"{name} is closed; use status to inspect its records")
        paxton = ensure_role(project, data, "paxton")
    return {"project": name, "folder": str(project.dir), "selections": settings, "paxton_session": paxton["session"]}


def list_projects(*, closed: bool = False) -> list[Project]:
    """List this plugin's projects by open or closed state without waking sessions."""
    projects = []
    for project in Projects.list(owner=OWNER):
        try:
            if (state(project.name)["run_state"] == "closed") == closed:
                projects.append(project)
        except UnsupportedState as exc:
            LOG.warning("Cannot list Relay %s: %s", project.name, exc)
    return projects


def reopen_project(name: str) -> dict:
    from .engine import supersede_message

    project = Projects.find(name)
    if project is None or project.owner != OWNER:
        raise Conflict("No such Relay project")
    with locked(name):
        data = state(name)
        if data['run_state'] != 'closed':
            raise Conflict(f'{name} is not closed')
        for role in ROLE_NAMES:
            pair(**project.settings[role])
        for mid, message in data.get('messages', {}).items():
            if message['state'] not in ('sent', 'dropped'):
                message.setdefault('id', mid)
                supersede_message(data, message, 'The project reopened')
        data['run_state'] = 'idle'
        save(name, data)
        paxton = ensure_role(project, data, 'paxton')
    return {'project': name, 'folder': str(project.dir), 'paxton_session': paxton['session']}


def collect_usage(project, data):
    telemetry.collect(project, data, registry.load(closed=True)['sessions'], Session.list_all())
