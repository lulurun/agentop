"""Shared business-logic layer used by both the web API and the CLI."""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from agentop import harnesses
from agentop.core import (
    OpsError,
    PastSession,
    Project,
    ProjectError,
    Projects,
    Sent,
    Session,
    SessionNotFound,
    Sessions,
    StartResult,
    StateInfo,
    StopResult,
    tmux,
)
from agentop.core import records as registry
from agentop.core.session import stop_agent
from agentop.core.tmux import PasteError, StopPane
from agentop.core.tmux import Session as TmuxSession
from agentop.harnesses import catalogue, get_agent
from agentop.harnesses.base import Harness
from agentop.jsonfile import write_json_atomic
from agentop.paths import HOME_ENV, logs_dir, state_dir

# Goes into a tmux session name, where "." and ":" separate target parts.
LOG = logging.getLogger(__name__)

_SHORT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")


def is_valid_short_name(name: str) -> bool:
    return bool(_SHORT_NAME.fullmatch(name))


def get_sessions(with_meta: bool = True) -> list[dict]:
    """Every running session agentop started, as a row with its record's fields and, `with_meta`, its tool's.

    A row whose tool's fields could not be read has `meta_failed` instead of them.
    """
    rows = []
    for session in Sessions.list():
        row = dict(session.row)
        agent = get_agent(session.tool)
        if with_meta and agent and row["cwd"]:
            try:
                row.update(agent.get_session_meta(row["pid"], row["cwd"]))
            except Exception:
                LOG.warning("Could not read what %s is doing", session.id, exc_info=True)
                row["meta_failed"] = True
        if session.description:
            row["description"] = session.description
        row["project"] = session.project
        row["display_name"] = session.record.get("display_name") or _bare(session.id)
        row["readonly"] = session.readonly
        rows.append(row)
    if with_meta:
        for agent in harnesses.AGENTS:
            agent.forget_session_meta({row["pid"] for row in rows if row["tool"] == agent.name})
    return rows

def current_session() -> tuple[str, str, str] | None:
    """The agentop session this process runs in, as (tmux name, project, name), or None outside one."""
    tmux_name = Sessions.current_id()
    if not tmux_name:
        return None
    record = registry.load()["sessions"][tmux_name]
    return tmux_name, record.get("project") or Projects.DEFAULT, record.get("display_name") or _bare(tmux_name)


def _agent(tool: str) -> Harness:
    agent = get_agent(tool)
    if agent is None:
        raise OpsError(f"Unknown tool: {tool}")
    return agent


def accepts_prompts(row: dict) -> bool:
    """Whether a session can be sent prompts: agentop started it, and its plugin didn't make it read-only (a dialogue's agents)."""
    return bool(row.get("managed")) and not row.get("readonly")


def _launch_params(params: dict | None, cwd: str, project: str) -> dict:
    """Sessions outside a non-default project's folder get access to that folder."""
    params = dict(params or {})
    if project == Projects.DEFAULT:
        params.setdefault("remote_control", True)
        return params
    folder = os.path.realpath(Projects.folder(project))
    working = os.path.realpath(cwd)
    if os.path.commonpath((working, folder)) != folder:
        params["add_dir"] = folder
    return params


def project_header(project: Project, name: str) -> str:
    """What a session of a core project is told first, before its task."""
    return (
        f"[agentop project {project.name}] You are `{name}`, a session of the agentop project `{project.name}`. "
        f"Its folder is {project.dir}: source repositories are under its `code/` directory, and project notes, "
        "plans, and hand-overs go in the project folder, where other sessions read them."
    )


def first_prompt(name: str, prompt: str, display_name: str | None = None) -> None:
    """Give a session that has just started its first prompt, once its tool takes input. Raises OpsError.

    A session of a core project other than the default one is told about its project first (project_header).
    """
    record = registry.load()["sessions"].get(name) or {}
    display_name = display_name or record.get("display_name") or _bare(name)
    agent = _agent(record.get("tool") or "")
    found = Projects.find(record.get("project") or Projects.DEFAULT)
    if found and found.name != Projects.DEFAULT and found.owner == Projects.CORE:
        prompt = f"{project_header(found, display_name)}\n\n{prompt.strip()}"
    # Before the tool is ready, a paste is dropped without a word.
    time.sleep(agent.boot_seconds)
    try:
        agent.deliver(name, prompt)
    except PasteError as exc:
        raise OpsError(f"The first prompt didn't reach {display_name}: {exc}") from exc


def _started(session: Session) -> StartResult:
    return StartResult(session.id, session.pid, session.started_at, session.record.get("agent_session_id"),
                       session.record.get("agent_identity"), session.record.get("launch_seconds"))


def start(
    tool: str,
    cwd: str,
    short_name: str = "",
    params: dict | None = None,
    name: str | None = None,
    on_progress=None,
    project: str = Projects.DEFAULT,
    readonly: bool = False,
    counted: bool = True,
) -> StartResult:
    """Launch a new managed agent session. Raises OpsError, or StartFailed with the tmux session's name if one was left behind.

    `readonly` and `counted` are the starting plugin's (SessionModel): a dialogue's agents are read-only and not counted.
    """
    _agent(tool)
    return _started(Sessions.start(tool, cwd, project=project, name=name or "", display_name=short_name,
                                   params=_launch_params(params, cwd, project), readonly=readonly, counted=counted,
                                   on_progress=on_progress))


def stop(name: str, sessions: list[dict] | None = None, *, pane: StopPane | None = None,
         agent_alive=None, guard=nullcontext) -> StopResult:
    """Gracefully stop a managed session. Raises OpsError."""
    if sessions is None:
        sessions = get_sessions(with_meta=False)
    s = next((s for s in sessions if s["name"] == name), None)
    if s is None:
        raise OpsError(f"Session not found: {name}")
    if not s.get("managed"):
        raise OpsError(f"{name} is not a managed session")
    _agent(s["tool"])
    tmux_name = (s.get("tmux") or {}).get("session") or name
    if pane is not None and (pane.session != tmux_name or agent_alive is None):
        raise OpsError("Pinned stop requires the original session and process")
    return stop_agent(tmux_name) if pane is None else stop_agent(tmux_name, pane=pane, agent_alive=agent_alive, guard=guard)


def stop_detached(name: str, sessions: list[dict] | None = None) -> None:
    """Stop a managed session from a process of its own, so stopping the session this runs in still finishes. Raises OpsError."""
    if sessions is None:
        sessions = get_sessions(with_meta=False)
    s = next((s for s in sessions if s["name"] == name), None)
    if s is None or not s.get("managed"):
        raise OpsError(f"{name} is not a managed session")
    _agent(s["tool"])
    tmux_name = (s.get("tmux") or {}).get("session") or name
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(Path(__file__).parent.parent), os.environ.get("PYTHONPATH")]))}
    # Its own session: the stop types C-c into this pane, and the agent may then end this process.
    subprocess.Popen(
        [sys.executable, "-c", "import sys; from agentop.ops import _stop_now; _stop_now(sys.argv[1], sys.argv[2])", s["tool"], tmux_name],
        env=env, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _stop_now(tool: str, tmux_name: str) -> None:
    _agent(tool)
    stop_agent(tmux_name)


def resume_session(
    tool: str,
    session_id: str,
    cwd: str,
    short_name: str = "",
    name: str | None = None,
    on_progress=None,
    project: str = Projects.DEFAULT,
    *,
    params: dict | None = None,
) -> StartResult:
    """Resume a saved agent session in a new tmux window. Raises as start does."""
    _agent(tool)
    return _started(Sessions.start(tool, cwd, project=project, name=name or "", display_name=short_name,
                                   resume=session_id, params=_launch_params(params, cwd, project),
                                   on_progress=on_progress))


def delete_saved_session(tool: str, session_id: str) -> None:
    """Permanently delete a saved session from its source storage. Raises OpsError."""
    try:
        _agent(tool).delete_session(session_id)
    except (OSError, NotImplementedError) as exc:
        raise OpsError(str(exc)) from exc


def _bare(name: str) -> str:
    """A session name without its trailing -<suffix>: Eiger-2953204 is Eiger."""
    head, sep, _ = name.rpartition("-")
    return head if sep and head else name


def find_session(target: str, sessions: list[dict] | None = None, project: str | None = None) -> dict:
    """The one live session called target, ignoring case. Raises OpsError, with the matches when several.

    A name is looked up in `project` (`other/dev` names another). A tmux session's
    own name is found in any project, and without the -<suffix> agentop adds in `project`.
    """
    if sessions is None:
        sessions = get_sessions(with_meta=False)
    named_project, bare_target = Projects.split_target(target.strip().lstrip("#"))
    project = named_project or project
    wanted = bare_target.lower()
    in_project = [s for s in sessions if s.get("managed") and (project is None or s.get("project") == project)]
    found = [s for s in in_project if (s.get("display_name") or "").lower() == wanted]
    if not found and named_project is None:
        exact = [s for s in sessions if s["name"].lower() == wanted]
        pool = in_project if project else sessions
        found = exact or [s for s in pool if _bare(s["name"]).lower() == wanted]
    if len(found) == 1:
        return found[0]
    if not found:
        where = f" in {project}" if project else ""
        raise SessionNotFound(f"I don't see an active session called '{target}'{where}")
    names = [s["name"] for s in found]
    raise OpsError(f"Several active sessions are called '{target}': {', '.join(names)}", matches=names)


def _core_agent(s: dict, doing: str) -> Session:
    """The core's handle on a live row from find_session, once it may be `doing` (sent prompts, cleared). Raises OpsError."""
    if not s.get("managed"):
        raise OpsError(f"{s['name']} was not started by agentop, so it can't be {doing}")
    if not accepts_prompts(s):
        raise OpsError(f"{s['name']} is read-only, so it can't be {doing}")
    if not (s.get("tmux") or {}).get("session"):
        raise OpsError(f"{s['name']} has no tmux session")
    return _handle(s)


def _handle(s: dict) -> Session:
    return Session(registry.load()["sessions"].get(s["name"]) or {}, s)


def clear(target: str, sessions: list[dict] | None = None, project: str | None = None) -> Sent:
    """Start a fresh conversation in a live managed session, keeping the agent and the saved one. Raises OpsError."""
    agent = _core_agent(find_session(target, sessions, project), "cleared")
    agent.clear()
    return Sent(agent.id, agent.tmux)


def send(target: str, text: str, sessions: list[dict] | None = None, project: str | None = None,
         *, sender: str | None = None) -> Sent:
    """Type a prompt into a live managed session and submit it, the way its tool takes a paste. Raises OpsError.

    target is matched by find_session, in `project`. With `sender`, the prompt says who it is from.
    """
    agent = _core_agent(find_session(target, sessions, project), "sent prompts")
    if not text.strip():
        raise OpsError("The prompt is empty")
    agent.send(text, sender=sender)
    return Sent(agent.id, agent.tmux)


# ---------------------------------------------------------------------- the core operations
# What the CLI and the API's /core routes both offer, each returning the same plain dict, so
# `agentop ... --json` prints exactly what the route answers. A session is named by its id or, in a project, its name.


def project_info(project: Project) -> dict:
    """A project's info, and its state: OPEN or CLOSED."""
    return {**asdict(project.info), "dir": str(project.dir), "state": project.state.value}


def session_info(session: Session) -> dict:
    """What stays the same while a session runs."""
    return asdict(session.info)


def state_info(session_id: str, info: StateInfo) -> dict:
    """What changes while it runs: IDLE or NON_IDLE, since when, and how that was seen."""
    return {"id": session_id, "state": info.state.value, "since": info.since, "source": info.source,
            "detail": info.detail}


def _project(name: str) -> Project:
    return Projects.default() if name == Projects.DEFAULT else Projects.get(name)


def _session(target: str, project: str | None = None) -> Session:
    return _handle(find_session(target, project=project))


def _plugins_project(owner: str, name: str, doing: str) -> str:
    return f"{name} is the {owner} plugin's project: {doing} it there"


def _closed_owner(name: str) -> str | None:
    """Who a closed project's kept folder belonged to, when its plugin said."""
    try:
        record = json.loads((Projects.meta_dir(name) / "closed.json").read_text())
    except (OSError, ValueError):
        record = None
    return record.get("owner") if isinstance(record, dict) else None


def list_projects() -> list[dict]:
    return [project_info(p) for p in Projects.list()]


def get_project(name: str) -> dict:
    """Raises ProjectNotFound."""
    return project_info(_project(name))


def project_sessions(name: str) -> list[dict]:
    """The project's running sessions. Raises ProjectNotFound."""
    return [session_info(s) for s in _project(name).sessions]


def create_project(name: str) -> dict:
    """A core project, or one again on a closed core project's kept folder. A plugin's project is its plugin's to make. Raises OpsError."""
    if Projects.kept(name) and (owner := _closed_owner(name)) not in (None, Projects.CORE):
        raise OpsError(_plugins_project(owner, name, "create"))
    try:
        return project_info(Projects.create(name, owner=Projects.CORE))
    except ProjectError as exc:
        raise OpsError(str(exc)) from exc


def close_project(name: str) -> dict:
    """Stop the project's sessions, then drop its record; its folder is kept. A plugin's project is its plugin's to close. Raises OpsError."""
    if name == Projects.DEFAULT:
        raise OpsError("The default project can't be closed")
    project = Projects.get(name)
    if project.owner not in ("", Projects.CORE):
        raise OpsError(_plugins_project(project.owner, name, "close"))
    here = Sessions.current_id()
    running = project.sessions
    stopped = []
    for session in running:
        if session.id != here:
            session.stop()
            stopped.append(session.id)
    # Read before the record goes: a closed project's sessions are no longer listed.
    live = get_sessions(with_meta=False)
    project.close(while_running=True)
    if any(s.id == here for s in running):
        # Last, and from a process of its own: it ends the session this runs in.
        stop_detached(here, live)
        stopped.append(here)
    return {**project_info(project), "state": "CLOSED", "stopped": stopped}


IDLE_HOURS = 24


def idle_hours() -> float:
    """How long a default session may sit idle before tidying closes it; 0 turns tidying off."""
    hours = catalogue.settings().get("idle_hours", IDLE_HOURS)
    valid = isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours >= 0
    return hours if valid else IDLE_HOURS


def last_activity() -> dict[str, int]:
    """{tmux session: epoch of its first window's last output}, the signal Waiting for input reads too."""
    try:
        r = tmux.run("list-windows", "-a", "-F", "#{session_name}\t#{window_index}\t#{window_activity}", timeout=3, text=True)
    except (OSError, ValueError):
        return {}
    if r.returncode != 0:
        return {}
    first: dict[str, tuple[int, int]] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            continue
        window, activity = int(parts[1]), int(parts[2])
        if parts[0] not in first or window < first[parts[0]][0]:
            first[parts[0]] = (window, activity)
    return {name: activity for name, (_, activity) in first.items()}


def tidy_candidates(rows: list[dict], activity: dict[str, int]) -> list[tuple[float, dict]]:
    """(last activity, row) of the default project's counted sessions that tidying may close, oldest first."""
    found = []
    for row in rows:
        if (row.get("project") or Projects.DEFAULT) != Projects.DEFAULT or not row.get("managed") or row.get("counted") is False:
            continue
        if row.get("status") not in ("running", "exited"):
            continue
        tmux_name = (row.get("tmux") or {}).get("session") or row["id"]
        last = activity.get(tmux_name) or row.get("created_at") or 0
        found.append((float(last), row))
    return sorted(found, key=lambda pair: pair[0])


def idle_to_close(rows: list[dict], activity: dict[str, int], hours: float, now: float | None = None) -> list[dict]:
    if hours <= 0:
        return []
    now = now or time.time()
    return [row for last, row in tidy_candidates(rows, activity) if now - last >= hours * 3600]


def close_idle(rows: list[dict], scan: list[dict] | None = None) -> list[str]:
    """Stop the default project's sessions idle for idle_hours (docs/0_04_sessions.md); answers their ids."""
    hours = idle_hours()
    if not hours:
        return []
    closed = []
    for row in idle_to_close(rows, last_activity(), hours):
        why = f"idle for {hours:g}h"
        try:
            stop(row["id"], scan)
        except OpsError as exc:
            LOG.warning("Could not close %s (%s): %s", row["id"], why, exc)
            continue
        LOG.info("Closed %s: %s", row["id"], why)
        closed.append(row["id"])
    return closed


def describe_session(session_id: str, description: str) -> None:
    """Set a session's description, running or ended; an empty one clears it. Raises SessionNotFound."""
    Sessions.update(session_id, description=description.strip() or None)


def dismiss_session(session_id: str) -> None:
    """Take a session whose agent isn't running (exited, or failed to start) off the list, ending its tmux session if any.

    Its conversation stays, as a past session. Raises SessionNotFound, or OpsError while its agent runs.
    """
    record = registry.load()["sessions"].get(session_id)
    if not (record and record.get("managed")):
        raise SessionNotFound(f"No session called {session_id}")
    if any(s.id == session_id for s in Sessions.list()):
        raise OpsError(f"{record.get('display_name') or session_id} is running: stop it first")

    if TmuxSession.has(session_id):
        TmuxSession.kill(session_id)
    registry.upsert_session(session_id, {"status": None, "step": None, "error": None, "ended_at": time.time()})


def _kill_tmux(name: str) -> None:
    TmuxSession.kill(name)


def _check_policy(project: Project, tool: str) -> None:
    """Raises OpsError for a tool the project's Relay provider policy excludes."""
    if project.owner == "relay":
        importlib.import_module("agentop.plugins.relay.providers").require_plain(project, tool)


def start_session(project: str, tool: str, name: str, *, work_dir: str | None = None, model: str | None = None,
                  prompt: str | None = None, remote_control: bool = True) -> dict:
    """Start a session called `name` in a project, working in `work_dir` (default: the project's folder).

    With `prompt`, it is typed in once the tool is up. Raises OpsError, or StartFailed with the tmux session kept.
    """
    found = _project(project)
    agent = _agent(tool)
    if not is_valid_short_name(name):
        raise OpsError("A session's name is 1-32 letters, digits, '-' or '_', starting with a letter or digit")
    if any(s.display_name.lower() == name.lower() for s in found.sessions):
        raise OpsError(f"A session called {name} is already in {found.name}. Pick another name")
    _check_policy(found, tool)
    params = {}
    if model:
        try:
            params["model"] = agent.model_id(model)
        except ValueError as exc:
            raise OpsError(str(exc)) from exc
    if not remote_control:
        params["remote_control"] = False
    work_dir = os.path.abspath(os.path.expanduser(work_dir)) if work_dir else str(found.dir)
    if not os.path.isdir(work_dir):
        raise OpsError(f"No such folder: {work_dir}")
    session = Sessions.start(tool, work_dir, project=found.name, display_name=name,
                             params=_launch_params(params, work_dir, found.name))
    if prompt and prompt.strip():
        first_prompt(session.id, prompt)
    return session_info(session)


def get_session(target: str, project: str | None = None) -> dict:
    """Raises SessionNotFound, or OpsError when several match."""
    return session_info(_session(target, project))


def session_state(target: str, project: str | None = None) -> dict:
    """IDLE or NON_IDLE, as the service's monitor sees it; NON_IDLE `unknown` when the service isn't running."""
    session = _session(target, project)
    return state_info(session.id, session.state_info)


def clear_session(target: str, project: str | None = None) -> dict:
    """A fresh conversation in the same agent; the old one stays saved. Raises OpsError, NotReady unless it is idle."""
    session = _core_agent(find_session(target, project=project), "cleared")
    cleared = session.clear()
    return {"id": session.id, "old_conversation_id": cleared.old_conversation_id,
            "new_conversation_id": cleared.new_conversation_id}


def clear_after_turn(target: str, project: str | None = None, *, then: str | None = None,
                     guard: str | None = None, guard_args: dict | None = None,
                     job_id: str | None = None, since: float | None = None) -> dict:
    """Clear a session once its running turn ends, then send it `then`. Returns at once, so a session can do it to itself. Raises OpsError.

    `guard`, a "module:function", is called as function(session_id, **guard_args) before the clear; it must return True.
    """
    if then is not None and not then.strip():
        raise OpsError("The prompt is empty")
    session = _core_agent(find_session(target, project=project), "cleared")
    job = {"id": job_id or uuid.uuid4().hex, "since": since if since is not None else time.time(),
           "then": then, "guard": guard, "guard_args": guard_args or {}}
    # One per session: a later call replaces the job, and the earlier helper then stops.
    write_json_atomic(_after_turn_job(session.id), job)
    kept = (HOME_ENV, tmux.SOCKET_ENV, "TMUX", "TMUX_TMPDIR", "PATH")
    env = [f"{name}={os.environ[name]}" for name in kept if name in os.environ]
    path = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parent.parent), os.environ.get("PYTHONPATH")]))
    helper = shlex.join(["env", *env, f"PYTHONPATH={path}", sys.executable, "-P", "-c",
                         "import sys; from agentop.ops import _clear_after_turn_now; _clear_after_turn_now(*sys.argv[1:])",
                         session.id, job["id"]])
    logs_dir().mkdir(parents=True, exist_ok=True)
    log = shlex.quote(str(logs_dir() / "after-turn.log"))
    # A child of the tmux server: the agent's CLI may end what its own commands leave running. Output would open a view in a pane.
    started = tmux.run("run-shell", "-b", f"{helper} >/dev/null 2>>{log} || true".replace("#", "##"), text=True)
    if started.returncode:
        raise OpsError(f"tmux didn't start the helper: {started.stderr.strip()}")
    return {"id": session.id, "then": then, "job_id": job["id"]}


def run_module_detached(module: str, arguments: list[str], log_name: str) -> None:
    kept = (HOME_ENV, tmux.SOCKET_ENV, "TMUX_TMPDIR", "PATH", "PYTHONPATH")
    env = [f"{key}={os.environ[key]}" for key in kept if key in os.environ]
    command = shlex.join(["env", *env, sys.executable, "-B", "-c", f"import importlib; importlib.import_module({module!r}).main()", *arguments])
    logs_dir().mkdir(parents=True, exist_ok=True)
    log = shlex.quote(str(logs_dir() / log_name))
    result = tmux.run("run-shell", "-b", f"{command} >/dev/null 2>>{log} || true".replace("#", "##"), text=True)
    if result.returncode:
        raise OpsError(f"Could not start helper: {result.stderr}")


def _after_turn_job(session_id: str) -> Path:
    return state_dir() / "after_turn" / f"{session_id}.json"


def after_turn_result_path(session_id: str) -> Path:
    return state_dir() / "after_turn_results" / f"{session_id}.json"


def _clear_after_turn_now(session_id: str, job_id: str) -> None:
    path = _after_turn_job(session_id)

    def current() -> dict | None:
        try:
            job = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        return job if job["id"] == job_id else None

    job = current()
    if job is None:
        return
    cleared = False
    try:
        def wanted():
            if current() is None:
                return False
            if job.get("guard_file"):  # A job written before guards were named callables: never clear on it.
                return False
            if not job.get("guard"):
                return True
            module, _, function = job["guard"].partition(":")
            try:
                return getattr(importlib.import_module(module), function)(session_id, **job.get("guard_args", {})) is True
            except Exception:  # noqa: BLE001 - a guard which fails must stop the clear, never the helper.
                return False

        cleared = Sessions.get(session_id).clear_after_turn(job["then"], since=job["since"], wanted=wanted)
    except OpsError as exc:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {session_id}: {exc}", file=sys.stderr)
    finally:
        if current():
            write_json_atomic(after_turn_result_path(session_id), {'id': job_id, 'cleared': cleared})
            path.unlink(missing_ok=True)


def stop_session(target: str, project: str | None = None) -> dict:
    """Ask the agent to exit, then end its tmux session; the session this runs in is stopped from a process of its own."""
    session = _session(target, project)
    if session.id == Sessions.current_id():
        stop_detached(session.id)
        return {"id": session.id, "detached": True}
    result = session.stop()
    return {"id": session.id, "detached": False, "sent_exit": result.sent_exit, "exited": result.exited,
            "forced": result.forced, "tmux_killed": result.tmux_killed}


def send_prompt(target: str, prompt: str, project: str | None = None, *, sender: str | None = None) -> dict:
    """Type a prompt into a session and submit it; with `sender`, it says who it is from. Raises OpsError or NotReady."""
    session = _session(target, project)
    Sessions.send_to(session.id, prompt, sender=sender)
    return {"id": session.id, "project": session.project, "display_name": session.display_name}


def rename_session(target: str, name: str, project: str | None = None) -> dict:
    """A running session's new display name, unique in its project; its id and tmux session stay. Raises OpsError."""
    if not is_valid_short_name(name):
        raise OpsError("A session's name is 1-32 letters, digits, '-' or '_', starting with a letter or digit")
    return session_info(Sessions.rename(_session(target, project).id, name))


def past_info(past: PastSession) -> dict:
    return asdict(past)


def _past(target: str, project: str | None = None) -> PastSession:
    """An ended session by its id, or by its name in `project` (`other/dev` names another). Raises SessionNotFound, OpsError."""
    named_project, bare = Projects.split_target(target.strip())
    found = [] if named_project else Sessions.find_past(lambda id, _project, _name: id == bare)
    if not found:
        where = named_project or project
        found = Sessions.find_past(
            lambda _id, its_project, name: name.lower() == bare.lower() and (where is None or its_project == where))
    if len(found) == 1:
        return found[0]
    if not found:
        raise SessionNotFound(f"No past session called '{target}'{f' in {named_project or project}' if named_project or project else ''}")
    ids = [p.id for p in found]
    raise OpsError(f"Several past sessions are called '{target}': {', '.join(ids)}. Name one by its id", matches=ids)


def list_past_sessions(project: str, limit: int | None = None) -> list[dict]:
    """A project's ended sessions agentop started, newest first, whose conversation can still be resumed.

    All of them, or the newest `limit`.
    """
    return [past_info(p) for p in Sessions.list_past(project=_project(project).name, limit=limit)]


def past_session_page(project: str, limit: int, cursor: str | None = None, query: str = "") -> dict:
    """One page of a project's ended sessions, newest first, from `cursor`, matching `query` against their records."""
    found, next_cursor = Sessions.past_page(_project(project).name, limit=limit, cursor=cursor, query=query)
    return {"items": [past_info(p) for p in found], "next_cursor": next_cursor}


def past_session_names(ids: list[str]) -> list[dict]:
    """What to call ended sessions, by id: from their records, so it costs no transcript."""
    return Sessions.past_names(ids)


def get_past_session(target: str, project: str | None = None) -> dict:
    """An ended session, with what its transcript holds."""
    past = _past(target, project)
    return {**past_info(past), "stats": past.stats()}


def past_session_conversation(target: str, project: str | None = None, *, last: int = 5000) -> dict:
    """An ended session's main conversation: the `last` messages of it, and how many it has."""
    past = _past(target, project)
    messages = past.messages() or []
    return {"id": past.id, "total": len(messages),
            "messages": [{"role": m.role, "text": m.text, "at": m.at} for m in messages[-last:]]}


def resume_past_session(target: str, project: str | None = None, *, name: str | None = None) -> dict:
    """A new running session holding an ended one's conversation, in its project and folder.

    Without `name` it takes the old name, or a free variant of it. Raises OpsError, or StartFailed.
    """
    past = _past(target, project)
    _agent(past.tool)
    if not (past.work_dir and os.path.isdir(past.work_dir)):
        raise OpsError(f"{past.display_name}'s folder is gone: {past.work_dir or 'unknown'}")
    taken = {s.display_name.lower() for s in Sessions.list(project=past.project)}
    if name:
        if not is_valid_short_name(name):
            raise OpsError("A session's name is 1-32 letters, digits, '-' or '_', starting with a letter or digit")
        if name.lower() in taken:
            raise OpsError(f"A session called {name} is already in {past.project}. Pick another name")
    else:
        base, name, n = past.display_name[:32], past.display_name[:32], 2
        while name.lower() in taken:
            suffix = f"-{n}"
            name, n = f"{base[: 32 - len(suffix)]}{suffix}", n + 1
    _check_policy(_project(past.project), past.tool)
    if _project(past.project).owner == "relay":
        importlib.import_module("agentop.plugins.relay.relay").reconcile_input_before_resume(past.project)
    session = past.resume(display_name=name, params=_launch_params(None, past.work_dir, past.project))
    return session_info(session)


def delete_past_session(target: str, project: str | None = None) -> dict:
    """Delete an ended session's conversation from its tool, and agentop's records of it. Raises OpsError."""
    past = _past(target, project)
    past.delete()
    return {"id": past.id, "project": past.project, "display_name": past.display_name,
            "conversation_id": past.conversation_id}
