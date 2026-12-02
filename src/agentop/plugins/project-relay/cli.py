"""CLI entry points for one approved plan and its Worker tasks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agentop import agentclis, ops, projects, starting
from agentop.agentclis.base import TIERS
from agentop.plugins.projects import pursuit, track
from agentop.results import OpsError
from agentop.tmux import Session

from . import relay


def register_cli(cli) -> None:
    root = cli.command("project-relay", run, help="Run the opt-in Project Relay pilot")
    commands = root.add_subparsers(required=True)
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("--project", help="Project name (defaults to the current managed session's project)")
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="Show structured output")

    def command(sub, name, handle, help, scoped=True):
        parser = sub.add_parser(name, help=help, parents=[project, output] if scoped else [output])
        parser.set_defaults(handle=handle)
        return parser

    agents = command(commands, "agents", agents_list, "List CLI/model choices and local quota", scoped=False)
    agents.add_argument("--all", action="store_true", help="Include CLIs absent from this host")
    create_parser = command(commands, "create", create, "Create a Relay project or recover Paxton", scoped=False)
    create_parser.add_argument("name")
    for role in relay.ROLE_NAMES:
        create_parser.add_argument(f"--{role}-tool", required=True)
        create_parser.add_argument(f"--{role}-model")
    command(commands, "status", status, "Show the approved plan, role selections and Worker tasks")

    plan = commands.add_parser("plan", help="Publish the initial owner-approved plan").add_subparsers(required=True)
    publish_parser = command(plan, "publish", plan_publish, "Publish P1R1 in Paxton after owner approval")
    publish_parser.add_argument("--file", required=True, help=(
        "JSON file or - for stdin. Use schema_version: 1, direction (text), and milestones. "
        "Each milestone has title and actions. Each action has title, goal and acceptance (list of text)."
    ))
    publish_parser.add_argument("--approval", required=True, help="Record of the owner's approval for this plan")

    runs = commands.add_parser("run", help="Start the approved plan").add_subparsers(required=True)
    command(runs, "start", run_start, "Start or recover Fox from Paxton").add_argument("--revision", required=True)

    tasks = commands.add_parser("task", help="Recommend, dispatch, report and accept Worker tasks").add_subparsers(required=True)
    recommend_parser = command(tasks, "recommend", recommend, "Recommend a CLI/model pair for a task tier", scoped=False)
    recommend_parser.add_argument("--tier", required=True, choices=TIERS)
    start = command(tasks, "start", task_start, "Dispatch a Worker from Fox")
    start.add_argument("name")
    for option in ("revision", "action", "tool", "selection-reason", "cwd", "artifact"):
        start.add_argument(f"--{option}", required=True)
    start.add_argument("--model")
    start.add_argument("--prompt", default="")
    start.add_argument("--no-remote-control", action="store_true")
    report = command(tasks, "report", task_report, "Record a report from the assigned Worker")
    report.add_argument("--task", required=True)
    report.add_argument("--round", required=True, type=int)
    report.add_argument("--summary", required=True)
    report.add_argument("--blocked", action="store_true")
    accept = command(tasks, "accept", task_accept, "Record Fox's acceptance of a named report")
    accept.add_argument("task")
    accept.add_argument("--report", required=True)
    accept.add_argument("--checked", required=True, help="Evidence Fox verified against the criteria")
    accept.add_argument("--keep", action="store_true")
    command(tasks, "show", task_show, "Read a Worker task and its report").add_argument("task")


def run(args: argparse.Namespace) -> None:
    try:
        found = args.handle(args)
    except (relay.Conflict, track.TrackError, projects.ProjectError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(3) from None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OpsError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
    elif isinstance(found, list):
        for row in found:
            models = ", ".join(f"{model['id'] or 'default'} ({model['label']}, {model['tier'] or 'default tier'})"
                               for model in row["models"])
            print(f"{row['tool']} {'installed' if row['installed'] else 'absent'} | {models} | local quota: {row['quota'] or 'unknown'}")
        print("Installation and registration do not verify authentication or model access.")
    else:
        for key, value in found.items():
            shown = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
            print(f"{key}: {shown}")


def _read(value: str) -> str:
    return sys.stdin.read() if value == "-" else value


def _project(args) -> tuple[dict, tuple | None]:
    here = ops.current_session()
    name = args.project or (here[1] if here else None)
    if name is None:
        raise ValueError("Give --project or run from a Relay session")
    if here and here[1] != name:
        raise relay.Conflict(f"This session belongs to {here[1]}")
    project = projects.get(name)
    if not project or project.get("owner") != projects.RELAY:
        raise relay.Conflict(f"{name} is not a Project Relay project")
    return project, here


def agents_list(args) -> list[dict]:
    return relay.catalog(args.all)


def recommend(args) -> dict:
    installed = [agent.name for agent in agentclis.installed()]
    if not installed:
        raise relay.Conflict("No agent CLI is installed")
    return starting.choose(args.tier, installed, starting.quotas(installed), starting.settings()["tool_order"])


def create(args) -> dict:
    name = args.name
    if name == projects.DEFAULT or not projects.is_valid_name(name):
        raise ValueError("Choose a non-default project name (1–96 lowercase letters, digits, '-' or '_')")
    settings = {role: relay.pair(getattr(args, f"{role}_tool"), getattr(args, f"{role}_model"))
                for role in relay.ROLE_NAMES}
    if settings["paxton"] == settings["fox"]:
        raise ValueError("Choose distinct Paxton and Fox CLI/model pairs")
    if ops.current_session():
        raise relay.Conflict("Create or recover Paxton from outside a managed session")
    project = projects.get(name)
    if project is None:
        project = projects.create(name, projects.RELAY, fresh=True, settings=settings)
    if project.get("owner") != projects.RELAY or project.get("settings") != settings:
        raise relay.Conflict(f"{name} is already in use with different project settings")
    with relay.locked(name):
        data = relay.state(name)
        paxton = relay.ensure_role(project, data, "paxton")
    return {"project": name, "folder": project["folder"], "selections": settings, "paxton_session": paxton["session"]}


def plan_publish(args) -> dict:
    project, here = _project(args)
    name = project["name"]
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, "paxton")
        raw = sys.stdin.read() if args.file == "-" else Path(args.file).expanduser().read_text()
        approved = relay.initial_plan(json.loads(raw), args.approval)
        relay.publish(name, data, approved)
    return {"project": name, "approved_revision": relay.REVISION, "plan": approved}


def run_start(args) -> dict:
    project, here = _project(args)
    name = project["name"]
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, "paxton")
        if data["approved_revision"] != args.revision:
            raise relay.Conflict(f"Approved revision is {data['approved_revision'] or 'none'}")
        fox = relay.ensure_role(project, data, "fox")
    return {"project": name, "executing_revision": args.revision, "fox_session": fox["session"]}


def _check_running(data: dict, revision: str) -> None:
    if data["executing_revision"] != revision:
        raise relay.Conflict(f"Executing revision is {data['executing_revision'] or 'none'}")


def _task(name: str, task_id: str) -> dict:
    task = next((task for task in pursuit.load_tasks(name) if task["id"] == task_id), None)
    if task is None:
        raise relay.Conflict(f"No task {task_id} in {name}")
    return task


def _task_view(task: dict, data: dict) -> dict:
    reported = task["rounds"][-1].get("reported_at") is not None
    report_id = f"{task['id']}:1" if reported else None
    return {**task, "task_id": task["id"], "report_id": report_id,
            "pending_report_id": report_id if task["status"] == "open" else None,
            "delivery_state": "confirmed" if reported else "unknown",
            "startup_error": data.get("worker_startup_errors", {}).get(task["id"])}


def status(args) -> dict:
    project, _ = _project(args)
    name = project["name"]
    data = relay.state(name)
    live = Session.list_all()
    roles = {}
    for role in relay.ROLE_NAMES:
        entry = data["roles"].get(role, {})
        selection = relay.selected(project, role)
        roles[role] = {**entry, **selection, "effective_model": selection["model"] or "Configured default",
                       "tmux_present": None if live is None else entry.get("session") in live}
    return {"project": name, "folder": project["folder"], "approved_revision": data["approved_revision"],
            "executing_revision": data["executing_revision"], "roles": roles, "plan": data.get("plan"),
            "tasks": [_task_view(task, data) for task in pursuit.load_tasks(name)]}


def _brief(project: str, task: dict) -> str:
    dispatch = task["dispatch"]
    criteria = "\n".join(f"- {criterion}" for criterion in task["accept"])
    artifact = pursuit.resolve_artifact(project, task["artifact"])
    return (
        f"You are the Worker for {task['id']} on {dispatch['revision']} in Project Relay project {project}.\n\n"
        f"Goal: {task['goal']}\n\nAcceptance criteria:\n{criteria}\n\n"
        f"Fox selected {task['tool']} / {task['model'] or 'configured default'} because {dispatch['selection_reason']}.\n"
        f"Write evidence to {artifact}. Report to Fox with `agentop project-relay task report --task {task['id']} "
        '--round 1 --summary "what you did and verified"`. Use --blocked if you cannot complete the task.'
        f"\n\n{dispatch['prompt']}"
    ).strip()


def task_start(args) -> dict:
    selection = relay.pair(args.tool, args.model)
    project, here = _project(args)
    name = project["name"]
    reason = " ".join(relay.text(args.selection_reason, "selection reason").split())
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise ValueError(f"No working directory at {cwd}")
    if not ops.is_valid_short_name(args.name) or args.name.lower() in relay.ROLE_NAMES:
        raise ValueError("Choose a Worker name of 1–32 letters, digits, '-' or '_', distinct from Paxton and Fox")
    prompt = _read(args.prompt).strip()
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, "fox")
        _check_running(data, args.revision)
        action = next((action for m in data["plan"]["milestones"] for action in m["actions"] if action["id"] == args.action), None)
        if action is None:
            raise relay.Conflict(f"{args.action} is not in approved revision {args.revision}")
        if any(task["action"] == args.action for task in pursuit.open_tasks(name)):
            raise relay.Conflict(f"{args.action} already has an open task")
        params = relay.start_params(selection)
        if args.no_remote_control:
            params["remote_control"] = False
        session = agentclis.get_agent(args.tool).new_session_name(args.name)
        task = pursuit.open_task(
            name, args.name, args.tool, str(cwd), action["goal"], action["acceptance"], args.artifact,
            action=args.action, model=selection["model"], brief=f"Selection reason: {reason}\n{prompt}",
            dispatch={"revision": args.revision, "selection_reason": reason, "session": session, "prompt": prompt,
                      "no_remote_control": args.no_remote_control},
        )
        try:
            ops.start(args.tool, str(cwd), args.name, params, name=session, project=name)
            ops.first_prompt(session, _brief(name, task), name, args.name)
        except (OpsError, OSError) as exc:
            data.setdefault("worker_startup_errors", {})[task["id"]] = str(exc)
            relay.save(name, data)
            raise OpsError(f"{task['id']} is recorded with unknown delivery: {exc}") from exc
    return {"project": name, **_task_view(task, data)}


def task_show(args) -> dict:
    project, _ = _project(args)
    name = project["name"]
    return {"project": name, **_task_view(_task(name, args.task), relay.state(name))}


def _require_artifact(project: str, task: dict) -> None:
    if not pursuit.resolve_artifact(project, task["artifact"]).is_file():
        raise relay.Conflict(f"Write the evidence file {task['artifact']} before reporting or accepting it")


def task_report(args) -> dict:
    project, here = _project(args)
    name = project["name"]
    summary = relay.text(_read(args.summary), "report summary")
    with relay.locked(name):
        data = relay.state(name)
        task = _task(name, args.task)
        if not here or here[0] != task["dispatch"]["session"] or args.round != 1:
            raise relay.Conflict(f"{args.task} round 1 can only be reported by its assigned Worker")
        if not args.blocked:
            _require_artifact(name, task)
        task = pursuit.report(name, task["session"], summary, args.blocked, task_id=task["id"])
    report = _task_view(task, data)
    fox = data["roles"]["fox"]["session"]
    wake_error = None
    try:
        from agentop.cli import deliver

        deliver(fox, f"Worker report {report['report_id']} is recorded. Inspect it with `agentop project-relay "
                     f"task show {task['id']}` and verify its evidence.", name)
    except (OpsError, OSError) as exc:
        wake_error = str(exc)
    return {"project": name, **report, "fox_wake_error": wake_error}


def task_accept(args) -> dict:
    project, here = _project(args)
    name = project["name"]
    checked = relay.text(_read(args.checked), "Fox's verification")
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, "fox")
        task = _task_view(_task(name, args.task), data)
        if task["pending_report_id"] != args.report:
            raise relay.Conflict(f"{args.report} is not the pending report for {args.task}")
        _require_artifact(name, task)
        task = pursuit.accept(name, task["session"], checked, task_id=args.task)
    stop_error = None
    if not args.keep:
        try:
            ops.stop(task["dispatch"]["session"])
        except (OpsError, OSError) as exc:
            stop_error = str(exc)
    return {"project": name, **_task_view(task, data), "worker_stop_error": stop_error}
