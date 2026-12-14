"""Role-scoped Relay commands."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from agentop import ops
from agentop.core import OpsError, ProjectError, Projects
from agentop.harnesses.base import TIERS

from . import (
    archive,
    budget,
    confine,
    control,
    delivery,
    engine,
    grants,
    journal,
    meter,
    quota,
    relay,
    scripts,
    storage,
    upgrade,
    worktrees,
)
from . import metrics as usage
from .names import OWNER

READ_COMMANDS = ('status', 'metrics')


def register_cli(cli):
    root = cli.command('relay', run, help='Coordinate plans and Workers')
    commands = root.add_subparsers(dest='relay_command', required=True)

    def command(parent, name):
        parser = parent.add_parser(name)
        parser.add_argument('--project', help='Relay project name (status and metrics can read another project)')
        parser.add_argument('--json', action='store_true')
        return parser

    create = command(commands, 'create')
    create.add_argument('name')
    for role in relay.ROLE_NAMES:
        create.add_argument(f'--{role}-tool', required=True)
        create.add_argument(f'--{role}-model')
    status = command(commands, 'status')
    status.add_argument('identity', nargs='?')
    status.add_argument('--history', action='store_true', help="include every plan's Workers, questions and closure facts")
    command(commands, 'metrics')
    gc = command(commands, 'gc')
    archival = gc.add_mutually_exclusive_group()
    archival.add_argument('--dry-run', action='store_true', help='Print a checksummed archive manifest (default)')
    archival.add_argument('--apply', metavar='MANIFEST', help='Archive from a saved manifest file or stdin (-)')
    archival.add_argument('--restore', metavar='SHA256', help='Restore from this archive; retry to resume')
    index = command(commands, 'rebuild-index')
    index.description = 'Build a disposable SQLite index from the authoritative Relay JSON revision'
    migration = command(commands, 'migrate-storage').add_mutually_exclusive_group()
    migration.add_argument('--dry-run', action='store_true', help='Inspect storage and report cutover blockers (default)')
    migration.add_argument('--apply', action='store_true', help='Archive the original JSON and activate schema-3 storage')
    migration.add_argument('--rollback', action='store_true', help='Restore complete schema-2 JSON with all new records')
    upgraded = command(commands, 'upgrade')
    upgraded.description = ('Refresh shipped role instructions in place and ask live roles to reread them. '
                            'Dry-run by default; the project, its records and live sessions stay as they are')
    upgraded.add_argument('--apply', action='store_true', help='Refresh instructions and record the upgrade; retry to resume')
    upgraded.add_argument('--restart-roles', action='store_true',
                          help='Owner at a terminal: restart live roles now, resuming their conversations')
    legacy = command(commands, 'archive-legacy')
    legacy.description = ('List retired pre-Relay files with purpose, size, mtime and SHA-256 (default); '
                          'archive them reversibly, never deleting')
    choice = legacy.add_mutually_exclusive_group()
    choice.add_argument('--apply', action='store_true', help='Move the listed files into a checksummed archive; retry to resume')
    choice.add_argument('--restore', metavar='SHA256', help='Move an archive back; refuses collisions and changed bytes')
    owner = commands.add_parser('owner', help='Owner-only decisions, confirmed at a terminal').add_subparsers(
        dest='operation', required=True)
    command(owner, 'grants')
    for name in ('approve', 'deny'):
        p = command(owner, name)
        p.add_argument('grant')
        if name == 'approve':
            p.add_argument('--expires', type=int, default=grants.DEFAULT_SECONDS, help='Seconds the grant stays usable')
    for name in ('attach', 'detach'):
        p = command(owner, name)
        p.add_argument('path')
        if name == 'attach':
            p.add_argument('--read-only', action='store_true', help='Workers may read and run it, never change it')
    for role, names in {'paxton': ('new-plan', 'append', 'edit', 'consult', 'answer', 'withdraw', 'budget', 'pause', 'resume', 'close'),
                        'fox': ('execute', 'steer', 'continue', 'push-back', 'signoff', 'accept-worker', 'give-up', 'confirm', 'close', 'stop-worker', 'run-script'),
                        'worker': ('report', 'tail')}.items():
        sub = commands.add_parser(role).add_subparsers(dest='operation', required=True)
        for name in names:
            p = command(sub, name)
            if name == 'new-plan':
                p.add_argument('file')
                p.add_argument('--approval', required=True)
                p.add_argument('--expected-track', metavar='track/N', help='Require the track shown by status')
            elif name == 'budget':
                p.add_argument('--plan', required=True, help='Current or queued plan ID')
                p.add_argument('--action', help='Action within the selected plan')
                limit = p.add_mutually_exclusive_group(required=True)
                limit.add_argument('--limit', type=int, help='Noncached token limit')
                limit.add_argument('--revoke', action='store_true', help='Remove this scope budget; parent scope still applies')
                p.add_argument('--mode', choices=budget.MODES, default=budget.CONTROL)
                p.add_argument('--reserve', type=int, help='Capacity held per Worker round (default: limit)')
                p.add_argument('--stale-seconds', type=int, help='Stop after this interval without new measurable usage')
            elif name in ('append', 'edit'):
                adding = name == 'append'
                p.add_argument('milestone' if adding else 'action')
                for field in ('title', 'goal'):
                    p.add_argument(f'--{field}', required=adding)
                p.add_argument('--accept', required=adding, action='append',
                               help=None if adding else 'Replaces every criterion')
                if adding:
                    p.add_argument('--after', action='append', metavar='ACTION', help='Depend on ACTION; repeatable')
                else:
                    deps = p.add_mutually_exclusive_group()
                    deps.add_argument('--after', action='append', metavar='ACTION',
                                      help='Replaces every dependency; repeatable')
                    deps.add_argument('--clear-after', action='store_true', help='Remove every dependency')
                p.add_argument('--plan', help='Current or queued plan ID; required while a plan is queued')
            elif name == 'consult':
                p.add_argument('question', nargs='?')
                p.add_argument('--recommend', required=True)
                p.add_argument('--owner-only', action='store_true')
            elif name == 'answer':
                p.add_argument('question')
                p.add_argument('answer')
                p.add_argument('--by', choices=('owner', 'paxton'), required=True)
            elif name == 'close' and role == 'fox':
                p.add_argument('action')
                outcome = p.add_mutually_exclusive_group(required=True)
                for value in engine.TERMINAL_ACTIONS:
                    outcome.add_argument(f'--{value}', dest='outcome', action='store_const', const=value)
                p.add_argument('--evidence', required=True, help='Evidence and reason for workerless closure')
                p.add_argument('--authorization', required=True, metavar='Q',
                               help='Current scoped closure decision answered "approve done" or "approve skipped"')
            elif name == 'accept-worker':
                p.add_argument('worker')
                p.add_argument('--checked', required=True, help='Checks supporting acceptance while the action stays open')
            elif name in ('close', 'withdraw'):
                if name == 'withdraw':
                    p.add_argument('question')
                p.add_argument('--reason', required=True)
            elif name == 'tail':
                p.add_argument('worker')
                p.add_argument('--lines', type=int, default=40)
                p.add_argument('--follow', action='store_true', help='Stream until the round ends')
                p.add_argument('--raw', action='store_true', help='Provider events as recorded')
            elif name == 'stop-worker':
                p.add_argument('worker')
                p.add_argument('--reason', required=True)
            elif name == 'run-script':
                p.add_argument('action')
                p.add_argument('--cwd', help='Folder in the work areas or a Worker worktree (default: the project)')
                p.add_argument('--timeout', type=int, default=scripts.DEFAULT_SECONDS)
                p.add_argument('--env', action='append', default=[], metavar='NAME=VALUE',
                               help='The only variables added to the cleared environment; repeatable')
                p.add_argument('--cmd', nargs=argparse.REMAINDER, required=True,
                               help='Program and arguments, taken as they are; give it last')
            elif name == 'steer':
                p.add_argument('action')
                p.add_argument('--text', required=True, help='Instruction for the running turn')
                p.add_argument('--worker', help='Refuse unless this is the current attempt')
                p.add_argument('--plan', help='Refuse unless this is the running plan')
            elif name == 'continue':
                p.add_argument('action')
                p.add_argument('--checkpoint', action='store_true', required=True,
                               help='Record progress; after a report, continue without a push-back')
                p.add_argument('--note', help='What was reached and what comes next')
            elif name in ('execute', 'push-back', 'signoff', 'give-up'):
                p.add_argument('action')
                if name == 'execute':
                    p.add_argument('--brief', required=True)
                    p.add_argument('--worktree', metavar='REPO', help='Give the Worker its own Git worktree of REPO')
                    p.add_argument('--base', metavar='SHA', help='Commit the worktree starts from (default: HEAD)')
                    p.add_argument('--no-subagents', action='store_true',
                                   help='Refuse provider subagents and other agent conversations')
                elif name == 'push-back':
                    feedback = p.add_mutually_exclusive_group()
                    feedback.add_argument('--gap')
                    feedback.add_argument('--better')
                    p.add_argument('--fresh', action='store_true',
                                   help='Replace the attempt with a fresh one; alone, retry a replacement which did not start')
                else:
                    p.add_argument('--checked' if name == 'signoff' else '--learned', required=True)
            elif name == 'confirm':
                for field in ('question', 'recommend'):
                    p.add_argument(f'--{field}', required=True)
                p.add_argument('--action')
                p.add_argument('--close-as', choices=engine.TERMINAL_ACTIONS,
                               help='Request explicit closure authorization for --action')
                p.add_argument('--if-revision', action='append', metavar='TOKEN',
                               help='A revision token from status which the question rests on; repeatable')
                p.add_argument('--obsolete-if', metavar='PREDICATE', help='actions_exist(plan=P1, ids=[M1A2,M1A3])')
                p.add_argument('--owner-only', action='store_true')
            elif name == 'report':
                p.add_argument('--summary', required=True)
                p.add_argument('--blocked', action='store_true')
                p.add_argument('--likely', type=int)
            if name in ('confirm', 'consult'):
                p.add_argument('--supersedes', metavar='Q', help='Cancel Q and replace it with the new/current question')
            if name in ('execute', 'consult'):
                p.add_argument('--tier', choices=TIERS, default='standard')
                p.add_argument('--tool')
                p.add_argument('--model')


def read(value):
    return sys.stdin.read() if value == '-' else value


def project_of(args):
    here = ops.current_session()
    name = args.project or (here[1] if here else None)
    if not name:
        raise ValueError('Give --project NAME or run from a managed Relay session')
    if here and here[1] != name and args.relay_command not in READ_COMMANDS:
        raise relay.Conflict(f'This session belongs to {here[1]}')
    project = Projects.find(name)
    if project is None or project.owner != OWNER:
        raise relay.Conflict(f'{name} is not a Relay project')
    return project, here


def project_status(project):
    return status_of(project, ops.current_session())


def status_of(project, here, identity=None, history=False):
    if identity is None and not history:
        cached = storage.current(project, here)
        if cached is not None:
            return cached
        return engine.overview(project, engine.load(project.name, view='current'), here)
    return engine.overview(project, engine.load(project.name), here, identity, history=history)


def invoke(args):
    if args.relay_command == 'create':
        return relay.create_project(args.name, {r: {'tool': getattr(args, f'{r}_tool'), 'model': getattr(args, f'{r}_model')}
                                               for r in relay.ROLE_NAMES})
    project, here = project_of(args)
    if args.relay_command == 'owner':
        return owner_command(project, here, args)
    if args.relay_command == 'status':
        return status_of(project, here, args.identity, args.history)
    if args.relay_command == 'rebuild-index':
        return storage.rebuild(project)
    if args.relay_command == 'migrate-storage':
        return journal.migrate(project, apply=args.apply, rollback=args.rollback, here=here)
    if args.relay_command in ('upgrade', 'archive-legacy'):
        upgrade.check_compatible(project)
        upgrade.check_caller(project, engine.load(project.name), here)
        if args.relay_command == 'archive-legacy':
            return (upgrade.restore_legacy(project, args.restore) if args.restore
                    else upgrade.archive_legacy(project, apply=args.apply))
        if args.restart_roles:
            if not args.apply:
                raise ValueError('--restart-roles needs --apply')
            confirm_owner(here, f'Restart the live Paxton and Fox sessions of {project.name}, '
                          'resuming their conversations with the new instructions', project.name)
        return upgrade.upgrade(project, apply=args.apply, restart=args.restart_roles)
    if args.relay_command == 'gc':
        if args.apply is None and args.restore is None:
            return archive.dry_run(project, engine.load(project.name))
        manifest = None
        if args.apply is not None:
            manifest = json.loads(sys.stdin.read() if args.apply == '-' else Path(args.apply).read_text())
        with relay.locked(project.name):
            return archive.collect(project, engine.load(project.name), manifest, restore_id=args.restore)
    if args.relay_command == 'metrics':
        data = engine.load(project.name)
        return usage.new_report(project, data, current_role=engine.current_role(project, data, here))
    if args.operation == 'tail':
        return tail_command(project, here, args)
    if args.operation == 'stop-worker':
        return stop_command(project, here, args)
    if args.operation == 'run-script':
        return script_command(project, here, args)
    if args.operation == 'execute':
        prepare_execute(project, args)
    if args.operation in ('execute', 'consult'):
        args.evidence = quota.gather(project, args.tool)
    with relay.locked(project.name):
        data = engine.load(project.name)
        if here:
            if args.relay_command == 'worker':
                if not any(w['session'] == here[0] and w['status'] == 'open' for w in data['workers'].values()):
                    raise relay.Conflict('Only an assigned Worker may report')
            else:
                relay.require_role(project, data, here, args.relay_command)
                upgrade.mark_refreshed(data, args.relay_command, 'next command')
        if args.operation in ('execute', 'steer', 'continue', 'consult', 'push-back', 'new-plan', 'signoff', 'accept-worker', 'give-up', 'close', 'budget'):
            relay.collect_usage(project, data)
        engine.review_questions(data)
        try:
            result = mutate(project, data, here, args)
        except engine.Undelivered:
            engine.save(project.name, data)
            raise
        except (budget.AdmissionDenied, confine.LaunchDenied) as exc:
            # Discard partial changes from a rejected compound command.
            audit = engine.load(project.name)
            if isinstance(exc, confine.LaunchDenied):
                meter.event(audit, 'worker.launch-denied', tool=exc.tool, reason=exc.reason)
            else:
                meter.event(audit, 'budget.exhausted', plan=exc.plan, action=exc.action, reason=str(exc))
            engine.save(project.name, audit)
            if isinstance(exc, confine.LaunchDenied):
                raise relay.Conflict(str(exc)) from None
            raise
        engine.review_questions(data)
        engine.save(project.name, data)
        engine.render(project, data)
        result = {**result, 'status': engine.overview(project, data, here)}
    try:
        delivery.kick(project.name)
    except (OpsError, OSError) as exc:
        result['delivery_pending'] = str(exc)
        result['next'] = 'The command is recorded. The service loop will retry pending delivery; do not repeat the mutation.'
    return result


def prepare_execute(project, args):
    """Read the brief and check the repository before taking the state lock."""
    args.brief = read(args.brief)
    args.launch = {'worktree': args.worktree, 'base': args.base, 'no_subagents': args.no_subagents}
    data = engine.load(project.name)
    policy = engine.launch_policy(data, args.action, args.launch)
    args.resolved = (worktrees.resolve(project, data, policy['worktree'], policy['base'])
                     if policy['worktree'] else None)


def tail_command(project, here, a):
    """Strictly a read of the recorded output: nothing is sent to the Worker."""
    data = engine.load(project.name)
    if here and any(w['session'] == here[0] for w in data['workers'].values()):
        raise relay.Conflict('Workers do not read each other\'s output')
    result, offset = control.tail(data, a.worker, a.lines, raw=a.raw)
    if not a.follow:
        return result
    print(control.header(result))
    for text in result['warnings']:
        print(f'WARNING: {text}', file=sys.stderr, flush=True)
    for line in result['lines']:
        print(line)
    control.follow(project.name, a.worker, offset, lambda line: print(line, flush=True), raw=a.raw,
                   number=result['round'], warn=lambda text: print(f'WARNING: {text}', file=sys.stderr, flush=True))
    return None


def as_fox(project, here):
    data = engine.load(project.name)
    if here:
        relay.require_role(project, data, here, 'fox')
    return data


def stop_command(project, here, a):
    reason = read(a.reason)
    with relay.locked(project.name):
        data = as_fox(project, here)
        record = control.request_stop(data, a.worker, reason, here[0] if here else None)
        engine.save(project.name, data)
    if record['target']:
        worker = data['workers'][a.worker]
        outcome = (control.stop_process(record['target']) if worker.get('controlled')
                   else control.stop_session(project.name, record['target'], worker['tool']))
    else:
        outcome = record['outcome']
    with relay.locked(project.name):
        data = engine.load(project.name)
        control.finish_stop(data, a.worker, record, outcome)
        engine.save(project.name, data)
    try:
        delivery.kick(project.name)
    except (OpsError, OSError):
        pass
    return {'worker': a.worker, 'outcome': outcome, 'status': data['workers'][a.worker]['status'],
            'next': 'The Worker record stays open with its partial work. Give it up, or push back after a report.'}


def script_command(project, here, a):
    """Record, run outside the state lock, then record what happened."""
    with relay.locked(project.name):
        data = as_fox(project, here)
        record = scripts.start(project, data, a.action, a.cmd, cwd=a.cwd, timeout=a.timeout, env=a.env,
                               launched_by=here[0] if here else None)
        engine.save(project.name, data)
    result = scripts.run(project, data, record)
    with relay.locked(project.name):
        data = engine.load(project.name)
        record = scripts.finish(data, record['id'], result)
        engine.save(project.name, data)
    return {**record, 'stdout_tail': scripts.tail(record, 'stdout'), 'stderr_tail': scripts.tail(record, 'stderr')}


def confirm_owner(here, summary, expected):
    """The owner types the confirmation at a terminal: agent shells and sandboxed Workers have neither."""
    if here:
        raise relay.Conflict('Only the owner can do this, from a terminal outside every agentop session')
    if not sys.stdin.isatty():
        raise relay.Conflict('This needs the owner at an interactive terminal')
    print(f'{summary}\nType {expected} to confirm: ', end='', file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != expected:
        raise relay.Conflict('Not confirmed; nothing changed')


def owner_command(project, here, a):
    data = engine.load(project.name)
    if a.operation == 'grants':
        return {'grants': list(data.get('grants', {}).values()), 'work_areas': data.get('work_areas', [])}
    if a.operation in ('approve', 'deny'):
        grant = grants.get(data, a.grant)
        confirm_owner(here, json.dumps(grant, indent=2), grant['digest'][:8])
        shown = grant['digest']
    else:
        path = str(Path(a.path).resolve())
        if a.operation == 'attach':
            confine.check_root(path, writable=not a.read_only)
        confirm_owner(here, f'{a.operation} {path} for every Worker of {project.name}', Path(path).name or path)
    with relay.locked(project.name):
        data = engine.load(project.name)
        if a.operation == 'approve':
            if grants.get(data, a.grant)['digest'] != shown:
                raise relay.Conflict('The request changed while you were reading it')
            result = grants.issue(data, a.grant, a.expires)
        elif a.operation == 'deny':
            result = grants.refuse(data, a.grant)
        else:
            areas = [area for area in data.get('work_areas', []) if area['path'] != path]
            if a.operation == 'attach':
                areas.append({'path': path, 'mode': 'ro' if a.read_only else 'rw', 'at': time.time()})
            data['work_areas'] = areas
            confine.writable_roots(project, data)
            meter.event(data, f'work-area.{a.operation}ed', path=path, mode='ro' if getattr(a, 'read_only', False) else 'rw')
            result = {'work_areas': areas}
        if a.operation in ('approve', 'deny'):
            engine.queue(data, 'fox', f'The owner {"approved" if a.operation == "approve" else "denied"} {a.grant}. '
                         'Run status, then tell the requesting Worker through push-back.', plan=data['current_plan'])
        engine.save(project.name, data)
    try:
        delivery.kick(project.name)
    except (OpsError, OSError):
        pass
    return result


def mutate(project, data, here, a):
    kind = a.operation
    if kind == 'new-plan':
        document = json.loads(read(a.file) if a.file == '-' else Path(a.file).read_text())
        return engine.new_plan(project, data, document, read(a.approval), expected_track=a.expected_track)
    if kind == 'budget':
        value = None if a.revoke else {
            'limit': a.limit, 'mode': a.mode, 'reserve': a.reserve if a.reserve is not None else a.limit,
            'stale_seconds': a.stale_seconds if a.stale_seconds is not None else 30,
        }
        return budget.revision(data, a.plan, a.action, value)
    if kind == 'append':
        return engine.append(project, data, a.milestone, read(a.title), read(a.goal), [read(c) for c in a.accept],
                             a.after or (), plan_id=a.plan, actor_session=here[0] if here else None)
    if kind == 'edit':
        return engine.edit(project, data, a.action, title=None if a.title is None else read(a.title),
                           goal=None if a.goal is None else read(a.goal),
                           acceptance=None if a.accept is None else [read(c) for c in a.accept],
                           after=[] if a.clear_after else a.after, plan_id=a.plan,
                           actor_session=here[0] if here else None)
    if kind == 'consult':
        return engine.consult(project, data, a.question, read(a.recommend), engine.choose(data, a.tool, a.model, a.tier, a.evidence), a.owner_only, supersedes=a.supersedes)
    if kind == 'answer':
        return engine.answer(project, data, a.question, read(a.answer), a.by)
    if kind == 'withdraw':
        return engine.withdraw(data, a.question, read(a.reason))
    if kind == 'close' and a.relay_command == 'fox':
        return engine.close_action(project, data, a.action, a.outcome, read(a.evidence), a.authorization,
                                   actor_session=here[0] if here else None)
    if kind == 'accept-worker':
        return engine.accept_worker(project, data, a.worker, read(a.checked), actor_session=here[0] if here else None)
    if kind in ('pause', 'resume', 'close'):
        return engine.control(project, data, kind, read(a.reason) if kind == 'close' else None)
    if kind == 'execute':
        return engine.execute(project, data, a.action, a.brief, engine.choose(data, a.tool, a.model, a.tier, a.evidence),
                              a.launch, a.resolved)
    if kind == 'push-back':
        text = a.gap or a.better
        if not text and not a.fresh:
            raise ValueError('Give --gap or --better')
        return engine.push_back(project, data, a.action, read(text), 'gap' if a.gap else 'better' if a.better else None,
                                fresh=a.fresh)
    if kind == 'steer':
        return engine.steer(project, data, a.action, read(a.text), worker=a.worker, plan_id=a.plan)
    if kind == 'continue':
        return engine.checkpoint(project, data, a.action, None if a.note is None else read(a.note))
    if kind in ('signoff', 'give-up'):
        return engine.finish(project, data, a.action, read(a.checked if kind == 'signoff' else a.learned),
                             kind == 'signoff', actor_session=here[0] if here else None)
    if kind == 'confirm':
        return engine.confirm(project, data, read(a.question), read(a.recommend), a.action, a.owner_only,
                              supersedes=a.supersedes, close_as=a.close_as, if_revision=a.if_revision,
                              obsolete_if=a.obsolete_if)
    if kind == 'report':
        if not here and len(engine.open_workers(data)) != 1:
            raise relay.Conflict('Report from the assigned Worker session when several Workers are open')
        if not here and engine.open_workers(data)[0].get('controlled'):
            raise relay.Conflict('A protected Worker reports from inside its own round')
        session = here[0] if here else engine.open_workers(data)[0]['session']
        return engine.report(project, data, session, read(a.summary), a.blocked, a.likely)
    raise ValueError(f'Unknown operation {kind}')


def run(args):
    try:
        if sum(v == '-' for v in vars(args).values() if isinstance(v, str)) > 1:
            raise ValueError('Only one argument can read stdin')
        result = invoke(args)
        if result is None:
            return
        if args.relay_command == 'metrics' and not args.json:
            print(usage.format_text(result))
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
    except (relay.Conflict, ProjectError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(3) from None
    except ValueError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(2) from None
    except (OpsError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(1) from None
