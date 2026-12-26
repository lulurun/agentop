"""Relay's projects and their role sessions: create, reopen, list and sum up a project, and start Paxton and Fox."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path

from agentop import harnesses, ops, paths
from agentop.core import OpsError, Project, Projects, StartFailed, start_within
from agentop.core import records as registry
from agentop.core.tmux import Session
from agentop.harnesses import catalogue
from agentop.plugin import read_flags

from . import (
    discovery,
    errors,
    health,
    journal,
    meter,
    provider_policy,
    providers,
    records,
    role_instructions,
    schema,
    selecting,
    store,
    telemetry,
)
from .names import OWNER, ROLE_NAMES
from .schema import STATE_SCHEMA
from .track import pin_next_track

LOG = logging.getLogger(__name__)
# For scripts/ alone: Relay's own modules take it from store.
locked = store.locked
INPUT_NOTICE = "For new requests, please talk to Paxton."
# A role starts under the state lock, so its start keeps the old budget rather than the shell and agent limits.
ROLE_START_SECONDS = 30
# A role whose start failed for certain is tried again after this, not on every pass.
ROLE_RETRY_SECONDS = 120
_SUMMARY_CACHE_MAX = 1024
_SUMMARY_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[str, tuple[tuple, dict]] = {}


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
                raise errors.Conflict(f"{ROLE_NAMES[role]} did not start: {previous.get('startup_error')} ({failure['reason']}). "
                               f"Nothing of it can start; Relay starts it again in {wait:.0f}s. {fixes}".rstrip())
            # Nothing of that launch can start, so its kept pane goes and the role starts again.
            Session.kill(old_session)
        elif previous.get("startup_error") or record.get("status") != "running" or not previous.get("ready"):
            raise errors.Conflict(f"Inspect {old_session}; startup is uncertain. Close its tmux session before retrying")
        else:
            return previous

    # The caller's copy may be from before the owner chose another tool.
    project = Projects.find(name) or project
    providers.require_role(project, data, role)
    selection = selected(project, role)
    selecting.pair(**selection)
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
    store.save(name, data)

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
        store.save(name, data)
        raise
    entry.update(ready=True, oriented=not defer_prompt)
    role_instructions.mark_refreshed(data, role, 'new session')
    store.save(name, data)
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
        data = store.state(project)
    except errors.UnsupportedState:
        return
    sync_input_policies(project, data)


def create_project(name: str, selections: dict) -> dict:
    """Create or recover Paxton."""
    if name == Projects.DEFAULT or not Projects.is_valid_name(name):
        raise ValueError("Choose a non-default project name (1–96 lowercase letters, digits, '-' or '_')")
    settings = {role: selecting.pair(selections[role]["tool"], selections[role].get("model"))
                for role in ROLE_NAMES}
    project = Projects.find(name)
    if project is None:
        project = Projects.create(name, owner=OWNER, fresh=True, settings=settings)
    if project.owner != OWNER or {r: project.settings.get(r) for r in ROLE_NAMES} != settings:
        raise errors.Conflict(f"{name} is already in use with different project settings")
    with store.locked(name):
        data = store.state(name)
        if not (Projects.meta_dir(name) / 'relay.json').exists():
            pin_next_track(project, data)
            store.save(name, data)
        if data["run_state"] == "closed":
            raise errors.Conflict(f"{name} is closed; use status to inspect its records")
        paxton = ensure_role(project, data, "paxton")
    return {"project": name, "folder": str(project.dir), "selections": settings, "paxton_session": paxton["session"]}


def _summarize(data: dict) -> dict:
    try:
        schema.check_optional_fields(data)
        if not isinstance(data['run_state'], str):
            raise TypeError('run_state is not text')
        return {
            'run_state': data['run_state'],
            'open_questions': sum(not q.get('answer') and not records.cancelled(q) for q in data['questions'].values()),
            'policy_record': data.get('provider_policy'),
            'role_tools': {role: entry['tool'] for role, entry in data['roles'].items() if 'tool' in entry},
        }
    except (AttributeError, KeyError, TypeError) as exc:
        raise errors.UnsupportedState(f'Unreadable records in .project/relay.json: {exc!r}') from exc


def _read_summary(path: Path) -> dict:
    key = str(path)
    cached = _SUMMARY_CACHE.get(key)
    if cached and cached[0] == store.stamp_of(path.stat()):
        return cached[1]
    # One decode at a time: json holds the GIL anyway, and callers waiting for the same file then find it cached.
    with _SUMMARY_LOCK:
        with path.open('rb') as file:
            stamp = store.stamp_of(os.fstat(file.fileno()))
            cached = _SUMMARY_CACHE.get(key)
            if cached and cached[0] == stamp:
                return cached[1]
            data = json.loads(file.read())
            unchanged = store.stamp_of(os.fstat(file.fileno())) == stamp
        pointer = isinstance(data, dict) and data.get('schema_version') == journal.SCHEMA and 'storage_generation' in data
        if not pointer:
            schema.check_schema(data)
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
    path = project.meta_dir / 'relay.json'
    try:
        return _read_summary(path)
    except FileNotFoundError:
        journal.require_no_missing_pointer(path)
        return _summarize(schema.fresh())
    except errors.UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f"Cannot read {project.name} Relay state: {exc}") from exc


def status_summary(project: Project) -> dict:
    """What the app shows of a project's status, read without its history."""
    found = _summary(project)
    read = provider_policy.read(project.settings, {provider_policy.RECORD: found['policy_record']})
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
    return store.stamp_at(project.meta_dir / 'relay.json')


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
        except (errors.UnsupportedState, OSError) as exc:
            LOG.warning("Cannot list Relay %s: %s", project.name, exc)
    return projects


def reopen_project(name: str) -> dict:
    project = Projects.find(name)
    if project is None or project.owner != OWNER:
        raise errors.Conflict("No such Relay project")
    with store.locked(name):
        data = store.state(name)
        if data['run_state'] != 'closed':
            raise errors.Conflict(f'{name} is not closed')
        for role in ROLE_NAMES:
            selecting.pair(**project.settings[role])
            providers.require_role(project, data, role)
        for mid, message in data.get('messages', {}).items():
            if message['state'] not in ('sent', 'dropped'):
                message.setdefault('id', mid)
                records.supersede_message(data, message, 'The project reopened')
        data['run_state'] = 'idle'
        store.save(name, data)
        paxton = ensure_role(project, data, 'paxton')
    return {'project': name, 'folder': str(project.dir), 'paxton_session': paxton['session']}


def sweep(found: discovery.Discovery | None = None, *, projects: int = 1, complete: bool = False) -> discovery.Sweep:
    """Start one round over `projects` projects, on what `found` kept from earlier rounds."""
    return discovery.Sweep(lambda: registry.load(closed=True)['sessions'], lambda: Session.list_all(), found,
                           projects=projects, complete=complete)


def collect_usage(project, data, shared: discovery.Sweep | None = None, revision: tuple | None = None):
    """Meter the project's sources: all of them, or in a shared sweep those which can change and a share of the rest."""
    telemetry.collect(project, data, shared or sweep(complete=True), revision)
