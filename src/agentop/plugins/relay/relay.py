"""Relay role sessions and persisted state."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

from agentop import harnesses, jsonfile, ops, paths
from agentop.core import OpsError, Project, Projects, StartFailed, start_within
from agentop.core import records as registry
from agentop.core.tmux import Session
from agentop.harnesses import catalogue
from agentop.measure import MEASURES
from agentop.plugin import read_flags

from . import discovery, meter, role_instructions, snapshot, telemetry
from .names import OWNER

LOG = logging.getLogger(__name__)
STATE_SCHEMA = 2
ROLE_NAMES = {"paxton": "Paxton", "fox": "Fox"}
INPUT_NOTICE = "For new requests, please talk to Paxton."
LOCK_WAIT_SECONDS = 60
# A role starts under the state lock, so its start keeps the old budget rather than the shell and agent limits.
ROLE_START_SECONDS = 30
# A role whose start failed for certain is tried again after this, not on every pass.
ROLE_RETRY_SECONDS = 120
_HELD_LOCK = ContextVar('relay_held_lock', default=None)
_SUMMARY_CACHE_MAX = 1024
_SUMMARY_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[str, tuple[tuple, dict]] = {}


class Conflict(ValueError):
    pass


class UnsupportedState(Conflict):
    pass


class Loaded(dict):
    """State which, read under the project lock, carries `stored`: the file's stamp and a copy of what it holds."""

    stored = None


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


def _flock(lock, wait: bool, bounded: bool) -> None:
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
                raise Conflict(f'The Relay lock stayed busy for {LOCK_WAIT_SECONDS:g}s. Retry shortly.') from None
            time.sleep(0.01)


@contextmanager
def locked(project: str, *, wait: bool = True, bounded: bool = True):
    """Hold the project's state lock."""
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
        _flock(lock, wait, bounded)
        token = _HELD_LOCK.set((project, os.getpid()))
        try:
            yield
        finally:
            _HELD_LOCK.reset(token)


def _held(project: str) -> bool:
    return _HELD_LOCK.get() == (project, os.getpid())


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
    if (any(data.get(key) for key in ('supervised', 'budget_reservations', 'grants', 'work_areas'))
            or any(w.get('controlled') or w.get('protection') for w in data.get('workers', {}).values())):
        raise UnsupportedState('Relay state uses the removed headless or sandbox runtime.')
    for section in ('usage_v1', 'budget_revisions', 'worktrees', 'scripts'):
        if section in data and not isinstance(data[section], dict):
            raise UnsupportedState(f'Invalid {section} in Relay state')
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
    try:
        check_optional_fields(data)
    except (AttributeError, TypeError) as exc:
        raise UnsupportedState(f'Unreadable records in .project/relay.json: {exc!r}') from exc
    return data


@MEASURES.timed('relay_state_load')
def load(project: str, *, view=None) -> dict:
    from . import journal, reuse

    path = Projects.meta_dir(project) / 'relay.json'
    held, copy = _held(project), None
    try:
        with path.open('rb') as file:
            stamp = _stamp(os.fstat(file.fileno()))
            if view is None:
                data, copy = reuse.CACHE.read(path, file, lambda raw: _read_state(path, raw, recover=held), locked=held)
            else:
                data = _read_state(path, json.loads(file.read().decode()), view=view, recover=held)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return fresh()
    if held and view is None and stamp == _stamp_at(path):
        if not isinstance(data, Loaded):
            data = Loaded(data)
        data.stored = stamp, snapshot.copy(data) if copy is None else copy
    return data


def state(project: str) -> dict:
    try:
        return load(project)
    except UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f"Cannot read {project} Relay state: {exc}") from exc


def save(project: str, data: dict) -> None:
    """Replace relay.json unless it already holds `data`."""
    from . import journal, reuse

    path = Projects.meta_dir(project) / 'relay.json'
    check_schema(data)
    held, stamp = _held(project), _stamp_at(path)
    stored = data.stored if held and isinstance(data, Loaded) else None
    # With another stamp the copy says nothing: the file was replaced, restored or removed.
    if stored and stored[0] == stamp:
        if snapshot.same(data, stored[1]):
            return
        check_optional_fields(data)
        reuse.CACHE.forget(path)
        if isinstance(data, journal.State):
            journal.commit(path, data)
        else:
            jsonfile.write_json_atomic(path, data)
        stamp = _stamp_at(path)
    elif _replace(project, path, data):
        stamp = _stamp_at(path)
    if held and isinstance(data, Loaded):
        data.stored = stamp, snapshot.update(stored[1] if stored else {}, data)


def _replace(project: str, path: Path, data: dict) -> bool:
    """Save after reading what is stored now. Returns whether it may have been written."""
    from . import journal

    check_optional_fields(data)
    try:
        previous = json.loads(path.read_text())
        if not isinstance(previous, dict):
            check_schema(previous)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        previous = None
    if isinstance(previous, dict) and previous.get('schema_version') == journal.SCHEMA and 'storage_generation' in previous:
        if not _held(project):
            raise Conflict('Relay schema-3 writes require the project lock')
        journal.save(path, previous, data)
        return True
    if isinstance(data, journal.State):
        raise Conflict('Relay storage changed during this operation. Reload and retry.')
    if previous is not None:
        check_schema(previous)
        check_optional_fields(previous)
        if snapshot.same(data, previous):
            return False
    jsonfile.write_json_atomic(path, data)
    return True


def selected(project: Project, role: str) -> dict:
    return project.settings[role]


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
    if (role == "fox" and record.get("project") == name and record.get("managed")
            and record.get("human_input") != "locked"):
        lock_input(name, old_session)
    if old_session in live:
        failure = previous.get("startup_failure") or {}
        if failure.get("confirmed"):
            wait = failure["at"] + ROLE_RETRY_SECONDS - time.time()
            fixes = " ".join(failure.get("remedies") or ())
            if wait > 0:
                raise Conflict(f"{ROLE_NAMES[role]} did not start: {previous.get('startup_error')} ({failure['reason']}). "
                               f"Nothing of it can start; Relay starts it again in {wait:.0f}s. {fixes}".rstrip())
            # Nothing of that launch can start, so its kept pane goes and the role starts again.
            Session.kill(old_session)
        elif previous.get("startup_error") or record.get("status") != "running" or not previous.get("ready"):
            raise Conflict(f"Inspect {old_session}; startup is uncertain. Close its tmux session before retrying")
        else:
            return previous

    from . import providers

    # The caller's copy may be from before the owner chose another tool.
    project = Projects.find(name) or project
    providers.require_role(project, data, role)
    selection = selected(project, role)
    pair(**selection)
    role_instructions.write(project)
    tool = selection["tool"]
    agent = harnesses.get_agent(tool)
    label = ROLE_NAMES[role]
    session = agent.new_session_name(label)
    resume = record.get("agent_session_id") if record.get("tool") == tool else None
    if record.get("tool") in (None, tool):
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
        lock_input(name, session)
    try:
        with start_within(ROLE_START_SECONDS):
            if can_resume:
                ops.resume_session(tool, resume, str(project.dir), label, name=session, project=name, params=params)
            else:
                ops.start(tool, str(project.dir), label, params, name=session, project=name)
        if not defer_prompt:
            ops.first_prompt(session, orientation(project, role), label)
    except (OpsError, OSError) as exc:
        entry["startup_error"] = str(exc)
        if isinstance(exc, StartFailed):
            record = exc.record()
            entry["startup_failure"] = {"reason": record["reason"], "confirmed": record["confirmed"],
                                        "why": record["why"], "at": time.time(),
                                        "remedies": (record.get("evidence") or {}).get("remedies") or []}
        save(name, data)
        raise
    entry.update(ready=True, oriented=not defer_prompt)
    from .upgrade import mark_refreshed

    mark_refreshed(data, role, 'new session')
    save(name, data)
    return entry


def lock_input(project: str, session: str) -> None:
    registry.upsert_session(session, {
        "project": project, "human_input": "locked", "human_input_notice": INPUT_NOTICE,
    })


def sync_input_policies(project: str, data: dict, records: dict | None = None) -> None:
    sessions = {w["session"] for w in data["workers"].values() if w["status"] == "open"}
    sessions.add(data["roles"].get("fox", {}).get("session"))
    for session, record in (registry.load()["sessions"] if records is None else records).items():
        if record["project"] != project or not record.get("managed"):
            continue
        # Earlier Fox sessions and their History resumes carry Relay's original notice.
        legacy_fox = record.get("human_input") == "guarded" and record.get("human_input_notice") == INPUT_NOTICE
        if (session in sessions or legacy_fox) and record.get("human_input") != "locked":
            lock_input(project, session)


def reconcile_input_before_resume(project: str) -> None:
    try:
        data = state(project)
    except UnsupportedState:
        return
    sync_input_policies(project, data)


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


def _stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _stamp_at(path: Path) -> tuple | None:
    try:
        return _stamp(path.stat())
    except FileNotFoundError:
        return None


def _summarize(data: dict) -> dict:
    from . import engine

    try:
        check_optional_fields(data)
        if not isinstance(data['run_state'], str):
            raise TypeError('run_state is not text')
        return {
            'run_state': data['run_state'],
            'open_questions': sum(not q.get('answer') and not engine.cancelled(q) for q in data['questions'].values()),
            'policy_record': data.get('provider_policy'),
            'role_tools': {role: entry['tool'] for role, entry in data['roles'].items() if 'tool' in entry},
        }
    except (AttributeError, KeyError, TypeError) as exc:
        raise UnsupportedState(f'Unreadable records in .project/relay.json: {exc!r}') from exc


def _read_summary(path: Path) -> dict:
    from . import journal

    key = str(path)
    cached = _SUMMARY_CACHE.get(key)
    if cached and cached[0] == _stamp(path.stat()):
        return cached[1]
    # One decode at a time: json holds the GIL anyway, and callers waiting for the same file then find it cached.
    with _SUMMARY_LOCK:
        with path.open('rb') as file:
            stamp = _stamp(os.fstat(file.fileno()))
            cached = _SUMMARY_CACHE.get(key)
            if cached and cached[0] == stamp:
                return cached[1]
            data = json.loads(file.read())
            unchanged = _stamp(os.fstat(file.fileno())) == stamp
        pointer = isinstance(data, dict) and data.get('schema_version') == journal.SCHEMA and 'storage_generation' in data
        if not pointer:
            check_schema(data)
            entry = _summarize(data)
            if unchanged:
                _SUMMARY_CACHE.pop(key, None)
                while len(_SUMMARY_CACHE) >= _SUMMARY_CACHE_MAX:
                    del _SUMMARY_CACHE[next(iter(_SUMMARY_CACHE))]
                _SUMMARY_CACHE[key] = stamp, entry
            return entry
    # Never cached: storage can go missing while the pointer stays the same.
    journal.check_pointer(path, data)
    return _summarize(data)


def _summary(project: Project) -> dict:
    from . import journal

    path = project.meta_dir / 'relay.json'
    try:
        return _read_summary(path)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return _summarize(fresh())
    except UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f"Cannot read {project.name} Relay state: {exc}") from exc


def status_summary(project: Project) -> dict:
    """What the app shows of a project's status, read without its history."""
    from . import health, providers

    found = _summary(project)
    read = providers.read(project.settings, {providers.RECORD: found['policy_record']})
    policy = 'lost' if read.problem and read.token == 'none' else read.token
    seen = health.view(project) if found['run_state'] != 'closed' else {}
    return {
        # Present only with a policy; when it changes, the app reads the policy again.
        **({'provider_policy': policy} if policy != 'none' else {}),
        **({'health': health.section(seen)} if seen else {}),
        'run_state': found['run_state'],
        'open_questions': found['open_questions'],
        'roles': {role: {'tool': found['role_tools'].get(role, project.settings[role]['tool']),
                         'effective_model': project.settings[role].get('model') or 'Configured default'}
                  for role in ROLE_NAMES},
    }


def state_stamp(project: Project) -> tuple | None:
    return _stamp_at(project.meta_dir / 'relay.json')


_TOP_LEVEL = re.compile(rb'\n  "(run_state|workers|questions|messages|events)": (?:"([a-z]+)")?')


def closed_by_head(project: Project, *, schema: bool = False) -> bool:
    """Whether the start of the state says the project is closed, reading none of its Workers, messages or events.

    False also when it can't tell. A JSON string holds no raw newline, so in an indented file only a top-level key
    follows one and two spaces. With `schema`, only a state this version writes counts.
    """
    text = b''
    try:
        with (project.meta_dir / 'relay.json').open('rb') as file:
            while chunk := file.read(1 << 16):
                text += chunk
                if found := _TOP_LEVEL.search(text, max(0, len(text) - len(chunk) - 64)):
                    if found[1] == b'run_state' and found.end() >= len(text):
                        text += file.read(64)
                        found = _TOP_LEVEL.search(text, found.start())
                    known = re.match(rb'\{\n  "schema_version": %d,' % STATE_SCHEMA, text)
                    return found[1] == b'run_state' and found[2] == b'closed' and bool(known or not schema)
    except OSError:
        pass
    return False


def _forget_summaries(live: set[str]) -> None:
    with _SUMMARY_LOCK:
        for key in _SUMMARY_CACHE.keys() - live:
            del _SUMMARY_CACHE[key]


def list_projects(*, closed: bool = False) -> list[Project]:
    """List this plugin's projects by open or closed state without waking sessions."""
    found = Projects.list(owner=OWNER)
    _forget_summaries({str(p.meta_dir / 'relay.json') for p in found})
    projects = []
    for project in found:
        try:
            if (closed_by_head(project, schema=True) or _summary(project)["run_state"] == "closed") == closed:
                projects.append(project)
        except (UnsupportedState, OSError) as exc:
            LOG.warning("Cannot list Relay %s: %s", project.name, exc)
    return projects


def reopen_project(name: str) -> dict:
    from . import providers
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
            providers.require_role(project, data, role)
        for mid, message in data.get('messages', {}).items():
            if message['state'] not in ('sent', 'dropped'):
                message.setdefault('id', mid)
                supersede_message(data, message, 'The project reopened')
        data['run_state'] = 'idle'
        save(name, data)
        paxton = ensure_role(project, data, 'paxton')
    return {'project': name, 'folder': str(project.dir), 'paxton_session': paxton['session']}


def revision(project: str) -> tuple | None:
    """What names the stored state now: every write replaces the file."""
    try:
        stat = (Projects.meta_dir(project) / 'relay.json').stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def sweep(found: discovery.Discovery | None = None, *, projects: int = 1, complete: bool = False) -> discovery.Sweep:
    """Start one round over `projects` projects, on what `found` kept from earlier rounds."""
    return discovery.Sweep(lambda: registry.load(closed=True)['sessions'], lambda: Session.list_all(), found,
                           projects=projects, complete=complete)


def collect_usage(project, data, shared: discovery.Sweep | None = None, revision: tuple | None = None):
    """Meter the project's sources: all of them, or in a shared sweep those which can change and a share of the rest."""
    telemetry.collect(project, data, shared or sweep(complete=True), revision)
