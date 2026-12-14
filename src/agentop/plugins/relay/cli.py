"""Role-scoped Relay commands."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from agentop import ops
from agentop.core import OpsError, ProjectError, Projects
from agentop.harnesses.base import TIERS

from . import budget, controlled, delivery, engine, meter, relay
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
    for role, names in {'paxton': ('new-plan', 'append', 'edit', 'consult', 'answer', 'withdraw', 'budget', 'pause', 'resume', 'close'),
                        'fox': ('execute', 'push-back', 'signoff', 'accept-worker', 'give-up', 'confirm', 'close'), 'worker': ('report',)}.items():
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
            elif name in ('execute', 'push-back', 'signoff', 'give-up'):
                p.add_argument('action')
                if name == 'execute':
                    p.add_argument('--brief', required=True)
                elif name == 'push-back':
                    feedback = p.add_mutually_exclusive_group(required=True)
                    feedback.add_argument('--gap')
                    feedback.add_argument('--better')
                else:
                    p.add_argument('--checked' if name == 'signoff' else '--learned', required=True)
            elif name == 'confirm':
                for field in ('question', 'recommend'):
                    p.add_argument(f'--{field}', required=True)
                p.add_argument('--action')
                p.add_argument('--close-as', choices=engine.TERMINAL_ACTIONS,
                               help='Request explicit closure authorization for --action')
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
    if args.relay_command == 'worker' and (credential := os.environ.get(controlled.ENV)) and not here:
        name = credential.partition(':')[0]
        if args.project and args.project != name:
            raise relay.Conflict('Controlled Worker belongs to another project')
    else:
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
    return engine.overview(project, engine.load(project.name), ops.current_session())


def invoke(args):
    if args.relay_command == 'create':
        return relay.create_project(args.name, {r: {'tool': getattr(args, f'{r}_tool'), 'model': getattr(args, f'{r}_model')}
                                               for r in relay.ROLE_NAMES})
    project, here = project_of(args)
    if args.relay_command == 'status':
        return engine.overview(project, engine.load(project.name), here, args.identity, history=args.history)
    if args.relay_command == 'metrics':
        data = engine.load(project.name)
        return usage.new_report(project, data, current_role=engine.current_role(project, data, here))
    with relay.locked(project.name):
        data = engine.load(project.name)
        if here:
            if args.relay_command == 'worker':
                if not any(w['session'] == here[0] and w['status'] == 'open' for w in data['workers'].values()):
                    raise relay.Conflict('Only an assigned Worker may report')
            else:
                relay.require_role(project, data, here, args.relay_command)
        if args.operation in ('execute', 'consult', 'push-back', 'new-plan', 'signoff', 'accept-worker', 'give-up', 'close', 'budget'):
            relay.collect_usage(project, data)
        try:
            result = mutate(project, data, here, args)
        except budget.AdmissionDenied as exc:
            # Discard partial changes from a rejected compound command.
            audit = engine.load(project.name)
            meter.event(audit, 'budget.exhausted', plan=exc.plan, action=exc.action, reason=str(exc))
            engine.save(project.name, audit)
            raise
        engine.save(project.name, data)
        engine.render(project, data)
        result = {**result, 'status': engine.overview(project, data, here)}
    try:
        delivery.kick(project.name)
    except (OpsError, OSError) as exc:
        result['delivery_pending'] = str(exc)
        result['next'] = 'The command is recorded. The service loop will retry pending delivery; do not repeat the mutation.'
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
        return engine.consult(project, data, a.question, read(a.recommend), engine.choose(a.tool, a.model, a.tier), a.owner_only, supersedes=a.supersedes)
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
        return engine.execute(project, data, a.action, read(a.brief), engine.choose(a.tool, a.model, a.tier))
    if kind == 'push-back':
        return engine.push_back(project, data, a.action, read(a.gap or a.better), 'gap' if a.gap else 'better')
    if kind in ('signoff', 'give-up'):
        return engine.finish(project, data, a.action, read(a.checked if kind == 'signoff' else a.learned),
                             kind == 'signoff', actor_session=here[0] if here else None)
    if kind == 'confirm':
        return engine.confirm(project, data, read(a.question), read(a.recommend), a.action, a.owner_only,
                              supersedes=a.supersedes, close_as=a.close_as)
    if kind == 'report':
        if not here and (credential := os.environ.get(controlled.ENV)):
            session = controlled.reporter(data, project.name, credential)
            return engine.report(project, data, session, read(a.summary), a.blocked, a.likely)
        if not here and len(engine.open_workers(data)) != 1:
            raise relay.Conflict('Report from the assigned Worker session when several Workers are open')
        if not here and engine.open_workers(data)[0].get('controlled') and not engine.open_workers(data)[0].get('stopped'):
            raise relay.Conflict('Report from the controlled Worker round')
        session = here[0] if here else engine.open_workers(data)[0]['session']
        return engine.report(project, data, session, read(a.summary), a.blocked, a.likely)
    raise ValueError(f'Unknown operation {kind}')


def run(args):
    try:
        if sum(v == '-' for v in vars(args).values() if isinstance(v, str)) > 1:
            raise ValueError('Only one argument can read stdin')
        result = invoke(args)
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
