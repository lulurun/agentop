"""Role sessions and the initial approved plan for the Project Relay pilot."""

from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from dataclasses import asdict

from agentop import agentclis, jsonfile, ops, projects, registry, starting
from agentop.plugins.projects import track
from agentop.results import OpsError
from agentop.tmux import Session

REVISION = "P1R1"
ROLE_NAMES = {"paxton": "Paxton", "fox": "Fox"}


class Conflict(ValueError):
    pass


def catalog(include_absent: bool) -> list[dict]:
    installed = [agent.name for agent in agentclis.installed()]
    quota = starting.quotas(installed)
    return [
        {"tool": agent.name, "installed": agent.name in installed,
         "models": [asdict(model) for model in agent.models] or
                   [{"id": None, "label": "Configured default", "tier": None}],
         "quota": quota.get(agent.name)}
        for agent in agentclis.AGENTS if include_absent or agent.name in installed
    ]


def pair(tool: str, model: str | None) -> dict:
    agent = agentclis.get_agent(tool)
    if agent is None:
        raise ValueError(f"Unknown agent CLI {tool!r}")
    if not agentclis.installed([agent]):
        raise ValueError(f"{tool} is not installed")
    return {"tool": tool, "model": agent.model_id(model) if model is not None else None}


@contextmanager
def locked(project: str):
    with (projects.meta_dir(project) / "relay.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def state(project: str) -> dict:
    try:
        return json.loads((projects.meta_dir(project) / "relay.json").read_text())
    except FileNotFoundError:
        return {"roles": {}, "approved_revision": None, "executing_revision": None}


def save(project: str, data: dict) -> None:
    jsonfile.write_json_atomic(projects.meta_dir(project) / "relay.json", data)


def selected(project: dict, role: str) -> dict:
    return project["settings"][role]


def require_role(project: dict, data: dict, here, role: str) -> None:
    session = data["roles"].get(role, {}).get("session")
    if not here or here[:2] != (session, project["name"]):
        raise Conflict(f"Run this in {project['name']}'s {ROLE_NAMES[role]} session")


def start_params(selection: dict) -> dict:
    return {"model": selection["model"]} if selection["model"] is not None else {}


def _orientation(project: dict, role: str) -> str:
    name, folder = project["name"], project["folder"]
    if role == "paxton":
        instructions = (
            "Discuss the direction and plan with the owner. After explicit approval, use `agentop project-relay "
            "plan publish --help` to publish the initial plan. After the owner authorizes execution, run "
            "`agentop project-relay run start --revision P1R1` to start Fox."
        )
    else:
        instructions = (
            "Run `agentop project-relay status --json` to read the approved plan and task records. "
            "Use `agentop project-relay agents` or `agentop project-relay task recommend --tier standard` "
            "to choose a Worker CLI and model for each approved action. Use `task start --help` for dispatch. "
            "After a Worker reports, inspect the saved artifact against its criteria and record your verification "
            "with `agentop project-relay task accept`."
        )
    return f"You are {ROLE_NAMES[role]} for the Project Relay project {name}. The project folder is {folder}.\n\n{instructions}"


def ensure_role(project: dict, data: dict, role: str) -> dict:
    name = project["name"]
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
        return previous

    selection = selected(project, role)
    pair(**selection)
    tool = selection["tool"]
    agent = agentclis.get_agent(tool)
    label = ROLE_NAMES[role]
    session = agent.new_session_name(label)
    resume = record.get("agent_session_id") if record.get("tool") == tool else None
    resume = resume or previous.get("resume_from")
    can_resume = bool(resume and agent.get_resume_cmd(resume))
    entry = {"session": session, "ready": False, "resume_from": resume,
             "oriented": can_resume and previous.get("oriented", False)}
    data["roles"][role] = entry
    if role == "fox":
        data["executing_revision"] = data["approved_revision"]
    save(name, data)

    params = start_params(selection)
    try:
        if can_resume:
            ops.resume_session(tool, resume, project["folder"], label, name=session, project=name, params=params)
        else:
            ops.start(tool, project["folder"], label, params, name=session, project=name)
        if role == "fox" or not entry["oriented"]:
            ops.first_prompt(session, _orientation(project, role), name, label)
    except (OpsError, OSError) as exc:
        entry["startup_error"] = str(exc)
        save(name, data)
        raise
    entry.update(ready=True, oriented=True)
    save(name, data)
    return entry


def text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} needs nonempty text")
    return value.strip()


def _items(value, field: str) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} needs a nonempty list")
    return value


def _object(value, fields: set[str], name: str) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"{name} must contain {', '.join(sorted(fields))}")
    return value


def initial_plan(document, approval: str) -> dict:
    document = _object(document, {"schema_version", "direction", "milestones"}, "plan")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("schema_version must be 1")
    milestones = []
    for number, raw in enumerate(_items(document["milestones"], "milestones"), 1):
        milestone = _object(raw, {"title", "actions"}, "milestone")
        actions = []
        for index, raw_action in enumerate(_items(milestone["actions"], "actions"), 1):
            action = _object(raw_action, {"title", "goal", "acceptance"}, "action")
            actions.append({"id": f"M{number}A{index}", "title": text(action["title"], "action title"),
                            "goal": text(action["goal"], "goal"),
                            "acceptance": [text(item, "criterion") for item in _items(action["acceptance"], "acceptance")]})
        milestones.append({"id": f"M{number}", "title": text(milestone["title"], "milestone title"), "actions": actions})
    return {"schema_version": 1, "revision": REVISION, "direction": text(document["direction"], "direction"),
            "milestones": milestones, "approval": text(approval, "approval")}


def publish(project: str, data: dict, approved: dict) -> None:
    previous = data.get("plan")
    if previous is not None:
        if previous != approved:
            raise Conflict(f"{REVISION} is already approved. The pilot supports one revision")
        return
    if track.generation(project) > 1:
        raise Conflict("This Relay project already has a later track")

    target = track.gen_dir(project, 1)
    target.mkdir(parents=True, exist_ok=True)
    track._sole_write(track.direction_path(project, 1), track._direction_file(1, approved["direction"]))
    milestones = []
    for m, milestone in enumerate(approved["milestones"], 1):
        actions = [
            {"m": m, "a": a, "title": track._one_line(action["title"], "Missing action title"), "status": "planned",
             "links": "", "tail": "", "notes": []}
            for a, action in enumerate(milestone["actions"], 1)
        ]
        milestones.append({"m": m, "title": track._one_line(milestone["title"], "Missing milestone title"),
                           "status": "planned", "body": [], "actions": actions})
    track.save_plan(project, {"head": track._plan_file(1).splitlines(), "milestones": milestones}, 1)
    data.update(approved_revision=REVISION, plan=approved)
    save(project, data)
