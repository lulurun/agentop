"""Project Relay role sessions and persisted state."""

from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from dataclasses import asdict

from agentop import agentclis, cli_models, jsonfile, ops, paths, projects, registry, starting
from agentop.plugin_manifest import read_flags
from agentop.results import OpsError
from agentop.tmux import Session

ROLE_NAMES = {"paxton": "Paxton", "fox": "Fox"}


class Conflict(ValueError):
    pass


def enabled() -> bool:
    flags = read_flags(paths.state_dir() / 'plugins.json') or {}
    flag = flags.get(projects.RELAY)
    return isinstance(flag, dict) and flag.get('enabled') is True

def catalog(include_absent: bool) -> list[dict]:
    installed = [agent.name for agent in agentclis.installed()]
    quota = starting.quotas(installed)
    cli_models.ready()
    return [
        {"tool": agent.name, "installed": agent.name in installed,
         "models": [asdict(model) for model in agent.listed_models()] or
                   [{"id": None, "label": "Configured default", "tier": None}],
         "quota": quota.get(agent.name), "discovery": cli_models.describe(agent)}
        for agent in agentclis.AGENTS if include_absent or agent.name in installed
    ]


def pair(tool: str, model: str | None) -> dict:
    agent = agentclis.get_agent(tool)
    if agent is None:
        raise ValueError(f"Unknown agent CLI {tool!r}")
    if not agentclis.installed([agent]):
        raise ValueError(f"{tool} is not installed")
    return {"tool": tool, "model": agent.model_id(model, agent.listed_models()) if model is not None else None}


@contextmanager
def locked(project: str, *, wait: bool = True):
    with (projects.meta_dir(project) / "relay.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


def state(project: str) -> dict:
    try:
        data = json.loads((projects.meta_dir(project) / "relay.json").read_text())
    except FileNotFoundError:
        data = {"roles": {}, "approved_revision": None, "executing_revision": None}
    except ValueError as exc:
        raise OSError(f"Cannot read {project} Relay state: {exc}") from exc
    for key in ("plans", "deliveries", "requests", "inbox", "decisions", "projected_tasks", "reviews"):
        data.setdefault(key, {})
    data.setdefault("events", [])
    data.setdefault("run_state", "running" if data["executing_revision"] else "idle")
    if data.get("plan"):
        data["plans"].setdefault(data["approved_revision"], data.pop("plan"))
        data.setdefault("track_revision", data["approved_revision"])
    return data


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


def orientation(project: dict, role: str) -> str:
    name, folder = project["name"], project["folder"]
    if role == "paxton":
        instructions = (
            "Discuss the direction and plan with the owner. After explicit approval, use `agentop project-relay "
            "plan draft save --help` to save a private draft and `plan publish --help` to approve a revision. "
            "Use `run --help` for owner-authorized execution controls and `inbox list` to read passive updates."
        )
    else:
        instructions = (
            "Run `agentop project-relay status --json` to read the approved plan and task records. "
            "Use `agentop project-relay agents` or `agentop project-relay task recommend --tier standard` "
            "to choose a Worker CLI and model for each approved action. Use `task start --help` for dispatch. "
            "After a Worker reports, inspect the saved artifact against its criteria and record your verification "
            "with `agentop project-relay task accept`, `reject` or `fail`. Record commit and test evidence "
            "and any concerns in the artifact or your verification. Omit `--keep` from task acceptance. Relay "
            "records and verifies Worker cleanup after acceptance or terminal failure. Rejection leaves the Worker "
            "available for correction. Accept and direct `note --done` save an action boundary. "
            "Reports, corrections and failed attempts preserve your context. If multiple reports arrive, accept one "
            "action, then inspect remaining reports from recovery after the clear. Save a specific next step and "
            "end the turn with `yield waiting --revision <revision> --next <specific next step>` or the appropriate "
            "owner, blocked or done yield. Relay verifies your turn ended, clears the Fox conversation and "
            "wakes you with a compact recovery checkpoint when work continues. On restoration read "
            "`agentop project-relay recovery` and `status` for action evidence and Worker cleanup, then follow the "
            "saved next step. Use `yield done` after milestone closure and run review."
        )
    if project.get("migration") and role == "paxton":
        instructions += (
            " This project was migrated from Projects. Read the preserved project instructions in "
            ".project/legacy-projects/ and the existing track, briefs and results. The old Coordinator's "
            "conversation is available in session history. Discuss the next plan with the owner; "
            "legacy plans do not authorize Relay execution."
        )
    return f"You are {ROLE_NAMES[role]} for the Project Relay project {name}. The project folder is {folder}.\n\n{instructions}"


def ensure_role(project: dict, data: dict, role: str, *, defer_prompt: bool = False) -> dict:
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
        if role == "fox":
            protect_input(name, old_session, "guarded")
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
             "oriented": not defer_prompt and can_resume and previous.get("oriented", False)}
    data["roles"][role] = entry
    save(name, data)

    params = start_params(selection)
    if role == "fox":
        protect_input(name, session, "guarded")
    try:
        if can_resume:
            ops.resume_session(tool, resume, project["folder"], label, name=session, project=name, params=params)
        else:
            ops.start(tool, project["folder"], label, params, name=session, project=name)
        if not defer_prompt and (role == "fox" or not entry["oriented"]):
            ops.first_prompt(session, orientation(project, role), name, label)
    except (OpsError, OSError) as exc:
        entry["startup_error"] = str(exc)
        save(name, data)
        raise
    entry.update(ready=True, oriented=not defer_prompt)
    save(name, data)
    return entry


def protect_input(project: str, session: str, policy: str) -> None:
    registry.upsert_session(session, {
        "project": project, "human_input": policy,
        "human_input_notice": "For new requests, please talk to Paxton.",
    })


def sync_input_policies(project: str, data: dict) -> None:
    records = registry.load()["sessions"]
    targets = {item["target"]: "locked" for item in data["deliveries"].values()
               if item.get("kind") == "brief" and item.get("target") not in ROLE_NAMES}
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


def create_project(name: str, selections: dict, *, caller: tuple | None = None) -> dict:
    """Create or recover Paxton; a None caller represents the external owner."""
    if name == projects.DEFAULT or not projects.is_valid_name(name):
        raise ValueError("Choose a non-default project name (1–96 lowercase letters, digits, '-' or '_')")
    settings = {role: pair(selections[role]["tool"], selections[role].get("model"))
                for role in ROLE_NAMES}
    if caller:
        raise Conflict("Create or recover Paxton from outside a managed session")
    project = projects.get(name)
    if project is None:
        project = projects.create(name, projects.RELAY, fresh=True, settings=settings)
    if project.get("owner") != projects.RELAY or project.get("settings") != settings:
        raise Conflict(f"{name} is already in use with different project settings")
    with locked(name):
        data = state(name)
        if data["run_state"] == "closed":
            raise Conflict(f"{name} is closed; use status to inspect its records")
        paxton = ensure_role(project, data, "paxton")
    return {"project": name, "folder": project["folder"], "selections": settings, "paxton_session": paxton["session"]}


def list_projects(*, closed: bool = False) -> list[dict]:
    """List this plugin's projects by open or closed state without waking sessions."""
    return [p for p in projects.list_projects(projects.RELAY)
            if (state(p["name"])["run_state"] == "closed") == closed]


def reopen_project(name: str) -> dict:
    """Reopen a closed project with its saved selections and Paxton conversation."""
    from agentop.plugins.projects import track

    project = projects.get(name)
    if project is None or project.get("owner") != projects.RELAY:
        raise Conflict("No such Project Relay project")
    with locked(name):
        data = state(name)
        if data["run_state"] != "closed":
            raise Conflict(f"{name} is not closed")
        for selection in project["settings"].values():
            pair(**selection)
        # Finish durable close projections before changing state; retain uncertain Fox boundaries.
        from . import recovery

        recovery.records(name, data)
        paxton = ensure_role(project, data, "paxton")
        for item in data["deliveries"].values():
            if item["kind"] not in ("boundary", "clear", "stop") and item["delivery_state"] not in ("confirmed", "superseded"):
                item.update(delivery_state="superseded", error=None)
        data["run_state"] = "idle"
        data.pop("closed_by", None)
        data.pop("close_reason", None)
        save(name, data)
        track.mark(name, "reopened", "the owner, in the app")
    return {"project": name, "folder": project["folder"], "paxton_session": paxton["session"]}
