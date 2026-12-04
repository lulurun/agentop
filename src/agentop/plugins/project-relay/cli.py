"""Project Relay CLI commands and role routing."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from agentop import agentclis, ops, projects, starting
from agentop.agentclis.base import TIERS
from agentop.plugins.projects import pursuit, review, track
from agentop.results import OpsError
from agentop.tmux import Session

from . import boundary, metrics, plans, recovery, relay, workers, workflow


def register_cli(cli) -> None:
    root = cli.command("project-relay", run, help="Run the opt-in Project Relay lifecycle")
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
    usage = command(commands, "metrics", fox_metrics, "Show observed Fox usage and potential context reduction")
    usage.add_argument("--revision")
    usage.add_argument("--action")
    head = command(commands, "recovery", recovery_head, "Read Fox's compact recovery checkpoint")
    head.add_argument("--reset")
    head.add_argument("--events", action="store_true")
    head.add_argument("--after")
    head.add_argument("--limit", type=int, default=20)

    def group(parent, name, help):
        return parent.add_parser(name, help=help).add_subparsers(required=True)

    def request(parser, *, required=True):
        parser.add_argument("--request-id", required=required)
        return parser

    plan = group(commands, "plan", "Save drafts and publish owner-approved revisions")
    draft = group(plan, "draft", "Manage Paxton's private draft")
    draft_save = command(draft, "save", plan_draft, "Save a draft against a published revision")
    draft_save.add_argument("--base", required=True)
    draft_save.add_argument("--file", required=True)
    draft_save.add_argument("--replace")
    show = command(plan, "show", plan_show, "Read the approved plan, a snapshot, or the private draft")
    view = show.add_mutually_exclusive_group()
    view.add_argument("--draft", action="store_true")
    view.add_argument("--revision")
    show.add_argument("--action")
    publish = request(command(plan, "publish", plan_publish, "Publish the exact owner-approved draft"), required=False)
    source = publish.add_mutually_exclusive_group(required=True)
    source.add_argument("--draft")
    source.add_argument("--file", help="Compatibility form for initial publication only")
    publish.add_argument("--expect", default="none")
    publish.add_argument("--change", choices=("initial", "append", "revise", "direction"), default="initial")
    publish.add_argument("--approval", required=True)
    publish.add_argument("--stop-affected", action="store_true")

    runs = group(commands, "run", "Control Fox's execution run")
    for kind in ("start", "pause", "resume", "close"):
        action = request(command(runs, kind, run_control, f"{kind.capitalize()} a Relay run from Paxton"), required=kind != "start")
        action.set_defaults(kind=kind)
        action.add_argument("--revision", required=True)
        if kind in ("pause", "close"):
            action.add_argument("--reason", required=True)

    tasks = commands.add_parser("task", help="Recommend, dispatch, report and accept Worker tasks").add_subparsers(required=True)
    recommend_parser = command(tasks, "recommend", recommend, "Recommend a CLI/model pair for a task tier", scoped=False)
    recommend_parser.add_argument("--tier", required=True, choices=TIERS)
    start = request(command(tasks, "start", task_start, "Dispatch a Worker from Fox"), required=False)
    start.add_argument("name")
    for option in ("revision", "action", "tool", "selection-reason", "cwd", "artifact"):
        start.add_argument(f"--{option}", required=True)
    start.add_argument("--model")
    start.add_argument("--prompt", default="")
    start.add_argument("--no-remote-control", action="store_true")
    report = request(command(tasks, "report", task_report, "Record a report from the assigned Worker"), required=False)
    report.add_argument("--task", required=True)
    report.add_argument("--round", required=True, type=int)
    report.add_argument("--summary", required=True)
    report.add_argument("--blocked", action="store_true")
    for kind, field in (("accept", "checked"), ("reject", "feedback"), ("fail", "note")):
        decision = request(command(tasks, kind, task_decide, f"{kind.capitalize()} a Worker task"), required=kind != "accept")
        if kind == "accept":
            decision.description = "Record verified evidence and queue Worker closure. Then save Fox's next step with yield and end the turn."
        decision.set_defaults(kind=kind, field=field)
        decision.add_argument("task")
        decision.add_argument(f"--{field}", required=True)
        if kind != "fail":
            decision.add_argument("--report", required=True)
        if kind != "reject":
            decision.add_argument("--keep", action="store_true", help=argparse.SUPPRESS)
    command(tasks, "show", task_show, "Read a Worker task and its report").add_argument("task")
    command(tasks, "list", task_list, "List Worker tasks").add_argument("--all", action="store_true")

    breaks = group(commands, "yield", "Checkpoint Fox's turn")
    for kind, fields in (("done", ("evidence",)), ("waiting", ()), ("owner", ("question", "recommend", "default")),
                         ("blocked", ("need", "tried"))):
        stop = request(command(breaks, kind, yield_turn, f"Record a {kind} checkpoint"))
        stop.set_defaults(kind=kind, fields=fields)
        stop.add_argument("--revision", required=True)
        stop.add_argument("--next", required=True)
        for field in fields:
            stop.add_argument(f"--{field}", required=True)
        flags = stop.add_mutually_exclusive_group()
        flags.add_argument("--clear", action="store_true", help="Compatibility flag; action boundaries control clearing")
        flags.add_argument("--keep", action="store_true", help="Compatibility flag; action boundaries still apply")
        stop.add_argument("--concerns")
        if kind == "owner":
            stop.add_argument("--action")
            stop.add_argument("--meanwhile", default="")

    decisions = group(commands, "decision", "Read and answer Fox's questions")
    command(decisions, "show", decision_show, "Read one decision").add_argument("question")
    answer = request(command(decisions, "answer", decision_answer, "Record the owner's answer from Paxton"))
    answer.add_argument("question")
    answer.add_argument("--answer", required=True)
    inbox = group(commands, "inbox", "Read passive project pings")
    entries = command(inbox, "list", inbox_list, "List unread passive pings")
    entries.add_argument("--after")
    entries.add_argument("--limit", type=int, default=50)
    ack = request(command(inbox, "ack", inbox_ack, "Acknowledge a ping"))
    ack.add_argument("event")

    execution = group(commands, "execution", "Inspect recorded execution evidence")
    history = command(execution, "show", execution_show, "Read execution events in order")
    history.add_argument("--revision")
    history.add_argument("--action")
    history.add_argument("--event")
    history.add_argument("--after")
    history.add_argument("--limit", type=int, default=50)
    reconcile = command(commands, "reconcile", reconcile_delivery, "Reconcile records and verified delivery")
    reconcile.add_argument("--retry", help="Retry a prompt or Worker cleanup after inspecting the intended session")
    reconcile.add_argument("--reason", help="Evidence supporting the retry")
    milestone = group(commands, "milestone", "Record milestone outcomes")
    close = request(command(milestone, "close", milestone_close, "Record a completed milestone"))
    close.add_argument("milestone")
    close.add_argument("--revision", required=True)
    close.add_argument("--summary", required=True)
    note = request(command(commands, "note", execution_note, "Record work Fox performed directly"))
    note.add_argument("action")
    note.add_argument("--revision", required=True)
    note.add_argument("--text", required=True)
    note.add_argument("--evidence", action="append", default=[])
    note.add_argument("--done", action="store_true")
    reviews = request(command(commands, "review", execution_review, "Read or record a pursuit review"), required=False)
    reviews.add_argument("--revision")
    scope = reviews.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--no-write", action="store_true")
    reviews.add_argument("--reflection")


def run(args: argparse.Namespace) -> None:
    try:
        read_fields = ("file", "approval", "reason", "selection_reason", "prompt", "summary", "checked",
                       "feedback", "note", "next", "question", "recommend", "default", "meanwhile",
                       "need", "tried", "answer", "text", "reflection", "concerns")
        if sum(getattr(args, field, None) == "-" for field in read_fields if field != "question" or hasattr(args, "kind")) > 1:
            raise ValueError("Only one argument may read stdin")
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
    elif args.handle == fox_metrics:
        print(metrics.format_text(found))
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
    return starting.choose(args.tier, installed, starting.quotas(installed))


def create(args) -> dict:
    return relay.create_project(args.name, {
        role: {"tool": getattr(args, f"{role}_tool"), "model": getattr(args, f"{role}_model")}
        for role in relay.ROLE_NAMES
    }, caller=ops.current_session())


def _document(path):
    return json.loads(_read(path) if path == '-' else Path(path).expanduser().read_text())


def _private(project, data, here):
    if here:
        relay.require_role(project, data, here, 'paxton')


def _overview(name, data, result):
    return {**workflow.revisions(name, data), **result}


def _write(args, role, operation, payload, commit, *, effects=True):
    project, here = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        if role == 'planning':
            _private(project, data, here)
        elif role == 'worker':
            assigned = _task(name, args.task)['dispatch']['session']
            if not here or here[0] != assigned:
                raise relay.Conflict('Only the assigned Worker may report this task')
        elif role:
            relay.require_role(project, data, here, role)
        if role == 'fox' and boundary.pending(data):
            boundary.reconcile(name, data, Session.list_all() or {}, receipt_only=True)
        result = workflow.request(name, data, here, args.request_id, operation, payload,
                                  lambda eid, sig: commit(project, data, here, eid, sig))
        if effects:
            recovery.reconcile(name, data)
        delivery = data['deliveries'].get(result.get('delivery_id'), {})
        task_id = result.get('task_id')
        if task_id:
            result = {**_task_view(_task(name, task_id), data), **result}
        if delivery:
            result = {**result, 'delivery_state': delivery['delivery_state'], 'delivery_error': delivery.get('error')}
        if result.get('task_event') == 'report':
            result['fox_wake_error'] = delivery.get('error')
        return _overview(name, data, result)


def _changes(old, new):
    before, after = plans.actions(old), plans.actions(new)
    return {'added': sorted(after.keys() - before.keys()), 'removed': sorted(before.keys() - after.keys()),
            'changed': sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
            'direction_changed': bool(old and old['direction'] != new['direction']),
            'milestones_changed': (old or {}).get('milestones') != new['milestones']}


def plan_draft(args):
    project, here = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, 'paxton')
        document = _document(args.file)
        base = data['plans'].get(args.base)
        if args.base != 'none' and base is None:
            raise relay.Conflict(f'No approved revision {args.base}')
        history = [p for rev, p in data['plans'].items()
                   if base and plans.generation(rev) == plans.generation(args.base)]
        normalized, _ = plans.normalize(document, base, history)
        draft_id = 'D-' + hashlib.sha256(json.dumps([args.base, document], sort_keys=True).encode()).hexdigest()[:24]
        previous = data.get('draft', {}).get('draft_id')
        if previous != draft_id and previous != args.replace:
            raise relay.Conflict(f'Current draft is {previous or "none"}; supply its ID with --replace')
        draft = {'draft_id': draft_id, 'base': args.base, 'document': document, 'diff': _changes(base, normalized)}
        data['draft'] = draft
        relay.save(name, data)
        return _overview(name, data, draft)


def plan_show(args):
    project, here = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        if args.draft:
            _private(project, data, here)
            if args.action:
                raise ValueError('--action requires a published revision')
            if not data.get('draft'):
                raise relay.Conflict('Paxton has no saved draft')
            return _overview(name, data, data['draft'])
        revision = args.revision or data['approved_revision']
        plan = data['plans'].get(revision)
        if args.revision and plan is None:
            raise relay.Conflict(f'No approved revision {revision}')
        if args.action:
            action = plans.actions(plan).get(args.action)
            if not action:
                raise relay.Conflict(f'No action {args.action} in revision {revision}')
            return _overview(name, data, {'revision': revision, 'action': action})
        return _overview(name, data, {'plan': plan, 'document': None if plan is None else
                                      {key: plan[key] for key in ('schema_version', 'direction', 'milestones')}})


def plan_publish(args):
    if args.draft and args.request_id is None:
        raise ValueError('--draft publication requires --request-id')
    approval = relay.text(_read(args.approval), 'approval')
    document = _document(args.file) if args.file else None
    payload = [args.draft, args.expect, args.change, approval, args.stop_affected, document]

    def commit(project, data, here, eid, sig):
        source = document
        if args.draft:
            draft = data.get('draft', {})
            if draft.get('draft_id') != args.draft or draft.get('base') != args.expect:
                raise relay.Conflict('Publish the saved draft ID against its approved base revision')
            source = draft['document']
        elif args.change != 'initial' or args.expect != 'none':
            raise ValueError('Save a draft before publishing a new revision')
        result = plans.publish(data, source, args.expect, args.change, approval, args.stop_affected)
        revision = result['published_revision']
        workflow.event(data, eid, 'plan.publish', revision=revision, affected_actions=result['affected_actions'])
        if data['run_state'] == 'running':
            delivery = f'{eid}:publication'
            recovery.queue(data, delivery, 'instruction', 'fox',
                           f'Paxton approved {revision}. Check `agentop project-relay status` before new dispatch.')
            result['delivery_id'] = delivery
        return result

    return _write(args, 'paxton', 'plan.publish', payload, commit)


def run_control(args):
    reason = relay.text(_read(args.reason), 'reason') if hasattr(args, 'reason') else None
    project, here = _project(args)
    name = project['name']
    kind = args.kind
    with relay.locked(name):
        data = relay.state(name)
        relay.require_role(project, data, here, 'paxton')

        def commit(eid, sig):
            state = data['run_state']
            latest = data['approved_revision'] or 'none'
            if kind in ('start', 'resume'):
                if args.revision != latest or latest == 'none':
                    raise relay.Conflict(f'Latest approved revision is {latest}')
                allowed = ('idle', 'complete') if kind == 'start' else ('paused', 'blocked')
                if state not in allowed and not (kind == 'start' and state == 'running' and args.request_id is None):
                    raise relay.Conflict(f'Cannot {kind} a {state} run; retry the original start ID to recover Fox')
                if kind == 'start' and state == 'running':
                    previous = next((item for item in data['deliveries'].values()
                                     if item['kind'] == 'start' and item['revision'] == latest), None)
                    if previous:
                        iid = previous['event_id']
                        return {'instruction_id': iid, 'instruction': kind, 'delivery_id': iid}
                if kind == 'start' and state == 'complete':
                    boundary.require_restored(data)
                    active = plans.actions(data['plans'][latest])
                    rows = track.load_plan(name)['milestones']
                    if not any(track.action_ref(a) in active and a['status'] == 'planned'
                               for m in rows for a in m['actions']):
                        raise relay.Conflict('Approve a revision with new work before starting again')
                data['run_state'] = 'running'
                data['executing_revision'] = data.get('track_revision') or latest
            else:
                workflow.validate_revision(data, args.revision)
                if kind == 'pause' and state not in ('running', 'blocked'):
                    raise relay.Conflict(f'Cannot pause a {state} run')
                if kind == 'close' and state in ('closing', 'closed'):
                    raise relay.Conflict(f'The project is already {state}')
                if kind == 'pause':
                    data['run_state'] = 'paused'
                else:
                    data['close_reason'] = reason
                    reset = boundary.pending(data)
                    boundary_held = reset or boundary.legacy_uncertain(data)
                    if state == 'complete' or (boundary_held and not pursuit.open_tasks(name)):
                        data.update(run_state='closed', executing_revision=None, queued_revision=None, closed_by='Paxton')
                        if reset:
                            data['close_boundary'] = reset['event_id']
                        for decision in data['decisions'].values():
                            if not decision.get('answer'):
                                decision['superseded'] = f'I-{eid}'
                    else:
                        data['run_state'] = 'closing'
            iid = f'I-{eid}'
            result = {'instruction_id': iid, 'instruction': kind}
            workflow.event(data, iid, f'run.{kind}', revision=args.revision, reason=reason)
            if kind != 'start' or state != 'running':
                for item in data['deliveries'].values():
                    if item['kind'] in ('start', 'instruction') and item['delivery_state'] != 'confirmed':
                        item.update(delivery_state='superseded', error=None)
                if kind == 'start':
                    recovery.queue(data, iid, 'start', 'fox',
                                   f'Paxton started revision {args.revision} with instruction {iid}.\n\n'
                                   f'{relay.orientation(project, "fox")}', revision=args.revision)
                elif data['run_state'] != 'closed':
                    recovery.queue(data, iid, 'instruction', 'fox',
                                   f'Paxton recorded {kind}. Read `agentop project-relay status` and inspect the instruction {iid}.')
                if iid in data['deliveries']:
                    result['delivery_id'] = iid
            return result

        result = workflow.request(name, data, here, args.request_id, f'run.{kind}', [args.revision, reason], commit)
        fox = data['roles'].get('fox', {})
        delivery = data['deliveries'].get(result.get('delivery_id'), {})
        if (kind in ('start', 'resume', 'close') and data['run_state'] in ('running', 'closing')
                and not (boundary.pending(data) or boundary.legacy_uncertain(data))):
            deferred = kind == 'start' and delivery.get('delivery_state') in ('queued', 'sending', 'unknown')
            fox = relay.ensure_role(project, data, 'fox', defer_prompt=deferred)
        recovery.reconcile(name, data)
        return _overview(name, data, {**result, 'run_state': data['run_state'], 'fox_session': fox.get('session'),
                                      'delivery_state': delivery.get('delivery_state', 'confirmed' if fox.get('ready')
                                                                     or data['run_state'] == 'closed' else 'queued')})


def _task(name, task_id):
    task = next((task for task in pursuit.load_tasks(name) if task['id'] == task_id), None)
    if task is None:
        raise relay.Conflict(f'No task {task_id} in {name}')
    return task


def _task_view(task, data):
    rid = workflow.report_id(task)
    brief_id = f"{task['id']}:brief:{len(task['rounds'])}"
    delivery = data['deliveries'].get(brief_id, {})
    cleanup = data['deliveries'].get(f"{task['id']}:stop")
    return {**task, 'task_id': task['id'], 'report_id': rid,
            'pending_report_id': rid if task['status'] == 'open' else None,
            'brief_delivery_id': brief_id if delivery else None, 'brief_text': delivery.get('text'),
            'delivery_state': delivery.get('delivery_state', 'confirmed' if rid else 'unknown'),
            'worker_cleanup': workers.summary(cleanup) if cleanup else None,
            'startup_error': data.get('worker_startup_errors', {}).get(task['id'])}


def status(args):
    project, _ = _project(args)
    return project_status(project)


def fox_metrics(args):
    project, _ = _project(args)
    name = project['name']
    with relay.locked(name):
        return metrics.report(name, relay.state(name), revision=args.revision, action=args.action)


def recovery_head(args):
    project, _ = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        resets = [row for row in data['deliveries'].values() if row['kind'] == 'boundary']
        if args.reset:
            item = next((row for row in resets if row['event_id'] == args.reset), None)
            if item is None:
                raise relay.Conflict(f'No Fox action boundary {args.reset}')
        else:
            item = boundary.pending(data) or (resets[-1] if resets else None)
        if item is None:
            return {'project': name, 'recovery': None}
        if args.events:
            return {'project': name, 'reset_id': item['event_id'],
                    **_page(item.get('restore_events', ()), args.after, args.limit)}
        head = item.get('restore_head', item['head'])
        cleanup = data['deliveries'].get(item['outcome'].get('cleanup_id'))
        return {'project': name, 'recovery': {**head, 'worker_cleanup': workers.summary(cleanup)} if cleanup else head,
                'reset': {key: value for key, value in item.items()
                          if key not in ('head', 'restore_head', 'restore_events', 'outcome')}}


def project_status(project: dict) -> dict:
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        live = Session.list_all()
        here = ops.current_session()
        current_role = next((role for role in relay.ROLE_NAMES
                             if here and here[1] == name and data['roles'].get(role, {}).get('session') == here[0]), None)
        roles = {}
        for role in relay.ROLE_NAMES:
            entry = data['roles'].get(role, {})
            selection = relay.selected(project, role)
            roles[role] = {**entry, **selection, 'effective_model': selection['model'] or 'Configured default',
                           'tmux_present': None if live is None else entry.get('session') in live}
        deliveries = [{key: value for key, value in item.items()
                       if key not in ('text', 'head', 'restore_head', 'restore_events', 'outcome')}
                      for item in data['deliveries'].values() if item['delivery_state'] not in ('confirmed', 'superseded')]
        return _overview(name, data, {'folder': project['folder'], 'run_state': data['run_state'], 'roles': roles,
                                      'current_role': current_role,
                                      'queued_plan': data['plans'].get(data.get('queued_revision')),
                                      'inbox_unread': sum(not row['read'] for row in data['inbox'].values()),
                                      'plan': data['plans'].get(data['executing_revision'] or data['approved_revision']),
                                      'checkpoint': data.get('checkpoint'), 'deliveries': deliveries,
                                      'fox_metrics': metrics.COMMAND,
                                      'record_paths': {'plan': str(track.plan_path(name)) if track.exists(name) else None,
                                                       'next': str(pursuit.next_path(name)),
                                                       'track': str(track.root(name))},
                                      'pending_operation': data.get('pending_task', {}).get('event_id'),
                                      'decisions': [q for q in data['decisions'].values() if not (q.get('answer') or q.get('superseded'))],
                                      'tasks': [_task_view(task, data) for task in pursuit.load_tasks(name)]})


def _eligible(project, data, action_id):
    revision = data['executing_revision']
    action = plans.actions(data['plans'].get(revision)).get(action_id)
    if not action:
        raise relay.Conflict(f'{action_id} is outside {revision}')
    queued = data['plans'].get(data.get('queued_revision'), {})
    if queued.get('change') == 'direction' or action_id in queued.get('affected_actions', []):
        raise relay.Conflict(f"{action_id} is held for queued revision {queued['revision']}")
    if any(not q.get('answer') and not q.get('superseded') and q['action'] in (None, action_id)
           for q in data['decisions'].values()):
        raise relay.Conflict(f'An owner decision is pending for {action_id}')
    plan = track.load_plan(project)
    m, a = track.parse_ref(project, action_id, True)
    status = track.find_action(plan, m, a)['status']
    if status != 'planned':
        raise relay.Conflict(f'{action_id} has status {status}')
    for dependency in action.get('depends_on', []):
        m, a = track.parse_ref(project, dependency, True)
        if track.find_action(plan, m, a)['status'] != 'done':
            raise relay.Conflict(f'{action_id} waits for dependency {dependency}')
    return action


def task_start(args):
    selection = relay.pair(args.tool, args.model)
    reason = ' '.join(relay.text(_read(args.selection_reason), 'selection reason').split())
    cwd = Path(args.cwd).expanduser().resolve()
    if not ops.is_valid_short_name(args.name) or args.name.lower() in relay.ROLE_NAMES:
        raise ValueError('Choose a Worker name of 1–32 letters, digits, or hyphens or underscores, distinct from Paxton and Fox')
    prompt = _read(args.prompt).strip()
    payload = [args.name, args.revision, args.action, selection, reason, str(cwd), args.artifact, prompt, args.no_remote_control]

    def commit(project, data, here, eid, sig):
        name = project['name']
        if not cwd.is_dir():
            raise ValueError(f'No working directory at {cwd}')
        workflow.validate_revision(data, args.revision)
        if data['run_state'] != 'running':
            raise relay.Conflict(f"Dispatch is paused while the run is {data['run_state']}")
        boundary.require_restored(data)
        action = _eligible(name, data, args.action)
        tasks = pursuit.load_tasks(name)
        if any(t['status'] == 'open' and t['action'] == args.action for t in tasks):
            raise relay.Conflict(f'{args.action} already has an open task')
        if action.get('attempt_budget') and sum(
            t['direction'] == plans.generation(args.revision) and t['action'] == args.action and
            plans.actions(data['plans'].get(t['dispatch']['revision'])).get(args.action) == action for t in tasks
        ) >= action['attempt_budget']:
            raise relay.Conflict(f"Attempt budget reached. Record a decision against the exit criterion: {action['exit_criterion']}")
        session = agentclis.get_agent(args.tool).new_session_name(args.name)
        dispatch = {'revision': args.revision, 'selection_reason': reason, 'session': session, 'prompt': prompt,
                    'no_remote_control': args.no_remote_control}
        return workflow.task_commit(name, data, eid, sig, lambda: pursuit.open_task(
            name, args.name, args.tool, str(cwd), action['goal'], action['acceptance'], args.artifact,
            action=args.action, model=selection['model'], brief=f'Selection reason: {reason}\n{prompt}',
            dispatch=dispatch, relay_event=eid))

    return _write(args, 'fox', 'task.start', payload, commit)


def task_show(args):
    project, _ = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        return _overview(name, data, _task_view(_task(name, args.task), data))


def task_list(args):
    project, _ = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        tasks = pursuit.load_tasks(name) if args.all else pursuit.open_tasks(name)
        return _overview(name, data, {'tasks': [_task_view(task, data) for task in tasks]})


def _require_artifact(project, task):
    path = pursuit.resolve_artifact(project, task['artifact'])
    if not path.is_file():
        raise relay.Conflict(f"Write the evidence file {task['artifact']} before reporting or accepting it")
    return path


def task_report(args):
    summary = relay.text(_read(args.summary), 'report summary')

    def commit(project, data, here, eid, sig):
        name = project['name']
        task = _task(name, args.task)
        if args.round != len(task['rounds']):
            raise relay.Conflict(f'{args.task} is on round {len(task["rounds"])}')
        path = pursuit.resolve_artifact(name, task['artifact']) if args.blocked else _require_artifact(name, task)
        with path.open('rb') if path.is_file() else nullcontext() as artifact:
            digest = hashlib.file_digest(artifact, 'sha256').hexdigest() if artifact is not None else None
        return workflow.task_commit(name, data, eid, sig, lambda: pursuit.report(
            name, task['session'], summary, args.blocked, task_id=args.task, relay_event=eid, artifact_sha256=digest))

    return _write(args, 'worker', 'task.report', [args.task, args.round, summary, args.blocked], commit)


def task_decide(args):
    if getattr(args, 'keep', False):
        raise relay.Conflict(f'task {args.kind} --keep is no longer supported. Omit --keep; terminal Worker tasks '
                             'require cleanup. Fox checkpoints use the separate yield command.')
    text = relay.text(_read(getattr(args, args.field)), args.field)
    rid = getattr(args, 'report', None)

    def commit(project, data, here, eid, sig):
        name = project['name']
        task = _task(name, args.task)
        if task['status'] != 'open' or (args.kind != 'fail' and workflow.report_id(task) != rid):
            raise relay.Conflict(f'{rid or args.task} is not an open task or pending report')
        if args.kind == 'accept':
            boundary.require_restored(data)
            with _require_artifact(name, task).open('rb') as artifact:
                digest = task['rounds'][-1].get('artifact_sha256')
                if digest and hashlib.file_digest(artifact, 'sha256').hexdigest() != digest:
                    raise relay.Conflict('The artifact changed since this report; request a correction with fresh evidence')
        queued = data['plans'].get(data.get('queued_revision'), {})
        stop_affected = queued.get('stop_affected') and task['action'] in queued['affected_actions']
        if args.kind == 'reject' and (data['run_state'] == 'closing' or stop_affected):
            raise relay.Conflict('An owner instruction asks Fox to drain this task; accept or fail it and record partial effects')
        mutate = getattr(pursuit, args.kind)
        origin = boundary.anchor(name, data) if args.kind == 'accept' else None
        return workflow.task_commit(name, data, eid, sig, lambda: mutate(
            name, task['session'], text, task_id=args.task, relay_event=eid), origin=origin)

    # Preserve the request signature for retries of decisions recorded without --keep.
    result = _write(args, 'fox', f'task.{args.kind}', [args.task, rid, text, False], commit)
    if args.kind == 'accept':
        revision = result['executing_revision'] or result['approved_revision']
        result['next_step'] = (f"Save Fox's next step with `agentop project-relay yield waiting --revision "
                               f"{revision} --next <specific next step>` or the appropriate "
                               'owner, blocked or done yield. End the turn so Relay can verify the action-boundary reset. '
                               'Read recovery and status on restoration.')
    return result


def yield_turn(args):
    fields = {field: relay.text(_read(getattr(args, field)), field) for field in args.fields}
    fields['next'] = pursuit.check_next(_read(args.next))
    if args.concerns is not None:
        fields['concerns'] = relay.text(_read(args.concerns), 'unresolved concerns')
    if args.kind == 'owner':
        fields.update(action=args.action, meanwhile=_read(args.meanwhile).strip())
    return _write(args, 'fox', f'yield.{args.kind}', [args.revision, fields, args.clear, args.keep],
                  lambda project, data, here, eid, sig: workflow.checkpoint(
                      project['name'], data, eid, args.kind, args.revision, fields))


def _decision(data, question):
    found = data['decisions'].get(question)
    if found is None:
        raise relay.Conflict(f'No decision {question}')
    return found


def decision_show(args):
    project, _ = _project(args)
    name = project['name']
    data = relay.state(name)
    return _overview(name, data, _decision(data, args.question))


def decision_answer(args):
    answer = relay.text(_read(args.answer), 'answer')

    def commit(project, data, here, eid, sig):
        decision = _decision(data, args.question)
        if decision.get('answer') or decision.get('superseded') or data['run_state'] == 'closed':
            raise relay.Conflict('This decision is already answered or superseded')
        decision.update(answer=answer, answer_id=f'A-{eid}', answered_at=time.time())
        workflow.event(data, f'A-{eid}', 'decision.answer', revision=decision['revision'], action=decision['action'], question_id=args.question)
        recovery.queue(data, f'A-{eid}', 'decision', 'fox',
                       f'The owner answered {args.question}. Run `agentop project-relay decision show {args.question}`.')
        return {'question_id': args.question, 'answer_id': f'A-{eid}', 'delivery_id': f'A-{eid}'}

    return _write(args, 'paxton', 'decision.answer', [args.question, answer], commit)


def _page(rows, after, limit, include=lambda row: True):
    if not 1 <= limit <= 200:
        raise ValueError('--limit must be between 1 and 200')
    rows = list(rows)
    if after:
        cursor = next((i for i, row in enumerate(rows) if row['event_id'] == after), None)
        if cursor is None:
            raise relay.Conflict(f'Unknown event cursor {after}')
        rows = rows[cursor + 1:]
    rows = [row for row in rows if include(row)]
    return {'entries': rows[:limit], 'next_cursor': rows[limit - 1]['event_id'] if len(rows) > limit else None}


def inbox_list(args):
    project, here = _project(args)
    name = project['name']
    data = relay.state(name)
    _private(project, data, here)
    pending = [q['question_id'] for q in data['decisions'].values() if not (q.get('answer') or q.get('superseded'))]
    return _overview(name, data, {**_page(data['inbox'].values(), args.after, args.limit, lambda row: not row['read']),
                                  'pending_decisions': pending})


def inbox_ack(args):
    def commit(project, data, here, eid, sig):
        row = data['inbox'].get(args.event)
        if row is None:
            raise relay.Conflict(f'No inbox event {args.event}')
        row['read'] = True
        return {'event_id': args.event, 'read': True}

    return _write(args, 'planning', 'inbox.ack', [args.event], commit, effects=False)


def execution_show(args):
    project, _ = _project(args)
    name = project['name']
    data = relay.state(name)
    if args.event:
        row = next((entry for entry in data['events'] if entry['event_id'] == args.event), None)
        if row is None:
            raise relay.Conflict(f'No execution event {args.event}')
        return _overview(name, data, {'event': row})
    revision = args.revision or data['executing_revision'] or data['approved_revision']
    if revision and revision not in data['plans']:
        raise relay.Conflict(f'No approved revision {revision}')
    return _overview(name, data, {'revision': revision, **_page(data['events'], args.after, args.limit,
                     lambda row: row.get('revision') == revision and (not args.action or row.get('action') == args.action))})


def reconcile_delivery(args):
    project, here = _project(args)
    name = project['name']
    with relay.locked(name):
        data = relay.state(name)
        if here:
            relay.require_role(project, data, here, 'fox')
        workflow.recover_task(name, data)
        if args.retry:
            reason = relay.text(_read(args.reason), 'retry reason')
            item = data['deliveries'].get(args.retry, {})
            if item.get('kind') == 'stop' and item['delivery_state'] in ('sending', 'unknown'):
                if not item.get('identity'):
                    raise relay.Conflict('Worker cleanup lacks a pinned launch identity. Inspect the original session and task records')
                item.update(retry_at=0, retry_reason=reason)
            elif item.get('delivery_state') != 'unknown' or item['kind'] in ('boundary', 'clear', 'resume', 'stop'):
                raise relay.Conflict('Retry requires an unverified prompt delivery or Worker cleanup. Inspect status')
            elif item['kind'] == 'brief' and not item.get('launched'):
                raise relay.Conflict('Worker launch is unverified. Inspect its effects and record a task decision')
            else:
                item.update(delivery_state='queued', retry_reason=reason, retried=True)
            relay.save(name, data)
        recovery.reconcile(name, data)
        return _overview(name, data, {'deliveries': list(data['deliveries'].values())})


def milestone_close(args):
    summary = relay.text(_read(args.summary), 'milestone summary')

    def commit(project, data, here, eid, sig):
        name = project['name']
        workflow.validate_active(data, args.revision)
        mid, _ = track.parse_ref(name, args.milestone, False)
        milestone = track.find_milestone(track.load_plan(name), mid)
        if milestone['status'] == 'done' or any(not a['status'].startswith(track.CLOSED) for a in milestone['actions']):
            raise relay.Conflict(f'{args.milestone} is already closed or still has open actions')
        data['pending_record'] = {'kind': 'milestone.close', 'ref': args.milestone, 'text': summary}
        workflow.event(data, eid, 'milestone.close', revision=args.revision, milestone=args.milestone, summary=summary)
        return {'event_id': eid, 'milestone': args.milestone}

    return _write(args, 'fox', 'milestone.close', [args.revision, args.milestone, summary], commit)


def execution_note(args):
    text = relay.text(_read(args.text), 'note')

    def commit(project, data, here, eid, sig):
        name = project['name']
        workflow.validate_active(data, args.revision)
        if args.action not in plans.actions(data['plans'].get(args.revision)):
            raise relay.Conflict(f'{args.action} is outside {args.revision}')
        if any(t['action'] == args.action for t in pursuit.open_tasks(name)):
            raise relay.Conflict('Resolve the open task with a task decision first')
        if args.done:
            if data['run_state'] != 'running':
                raise relay.Conflict('The run must be running to complete an action')
            boundary.require_restored(data)
            _eligible(name, data, args.action)
            if not args.evidence:
                raise ValueError('--done requires --evidence')
        hashes = {}
        for path in args.evidence:
            artifact = pursuit.resolve_artifact(name, path)
            if not artifact.is_file():
                raise relay.Conflict(f'No evidence at {path}')
            if args.done:
                with artifact.open('rb') as stream:
                    hashes[path] = hashlib.file_digest(stream, 'sha256').hexdigest()
        evidence = '\n\nEvidence: ' + ', '.join(args.evidence) if args.evidence else ''
        data['pending_record'] = {'kind': 'note', 'ref': args.action, 'text': text + evidence, 'done': args.done, 'id': eid}
        workflow.event(data, eid, 'note', revision=args.revision, action=args.action, text=text,
                       evidence=args.evidence, evidence_sha256=hashes, done=args.done)
        if args.done:
            data['pending_record'].update(event=data['events'][-1], origin=boundary.anchor(name, data))
        result = {'event_id': eid, 'action': args.action}
        if args.done:
            result['reset_id'] = boundary.reset_id(args.revision, args.action)
        return result

    return _write(args, 'fox', 'note', [args.revision, args.action, text, args.evidence, args.done], commit)


def execution_review(args):
    project, here = _project(args)
    name = project['name']
    if args.no_write:
        with relay.locked(name):
            data = relay.state(name)
            _private(project, data, here)
            revision = args.revision or data['executing_revision'] or data['approved_revision']
            row = data['reviews'].get(revision)
            return _overview(name, data, {'review': row, 'text': (Path(project['folder']) / row['path']).read_text() if row else None})
    if args.request_id is None:
        raise ValueError('Writing a review requires --request-id')
    reflection = relay.text(_read(args.reflection), 'review reflection')

    def commit(project, data, here, eid, sig):
        revision = args.revision or data['executing_revision']
        workflow.validate_active(data, revision)
        if revision not in data['plans']:
            raise relay.Conflict('Approve a plan first')
        name = project['name']
        first = next((e['at'] for e in data['events'] if e['kind'] == 'plan.publish' and
                      plans.generation(e['revision']) == plans.generation(revision)), 0)
        since = first if args.all else data['reviews'].get(revision, {}).get('at', first)
        body, _, metrics = review.run(name, since=since, write=False)
        path = f'reviews/{time.strftime("%Y-%m-%d-%H%M%S")}-relay-{eid}.md'
        data['reviews'][revision] = {'path': path, 'at': metrics['until']}
        data['pending_record'] = {'kind': 'review', 'path': path,
                                  'text': body.replace(pursuit.REFLECTION_PLACEHOLDER, reflection), 'id': eid}
        workflow.event(data, eid, 'review', revision=revision, path=path)
        return {'event_id': eid, 'path': path}

    return _write(args, 'fox', 'review', [args.revision, args.all, reflection], commit)
