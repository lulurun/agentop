"""Relay commands, named by the role whose responsibility they serve."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agentop import ops
from agentop.core import OpsError, ProjectError, Projects
from agentop.harnesses.base import TIERS

from . import (
    account,
    activity,
    archive,
    budget,
    control,
    delivery,
    documents,
    engine,
    errors,
    launching,
    meter,
    migration,
    plans,
    provider_policy,
    providers,
    questions,
    quota,
    quotes,
    recommend,
    records,
    recovery,
    relay,
    role_instructions,
    scripts,
    selecting,
    status,
    storage,
    store,
    upgrade,
    worktrees,
)
from . import metrics as usage
from .names import OWNER, ROLE_NAMES

READ_COMMANDS = ('status', 'metrics', 'activity')


def request_options(parser):
    parser.add_argument('--tier', choices=TIERS, help='How demanding the work is (default: standard)')
    parser.add_argument('--tool')
    parser.add_argument('--model', help='Alone, Relay chooses among the allowed tools which list it, and never another model')


def register_cli(cli):
    root = cli.command('relay', run, help='Coordinate plans and Workers')
    commands = root.add_subparsers(dest='relay_command', required=True)

    def command(parent, name):
        parser = parent.add_parser(name)
        parser.add_argument('--project', help='Relay project name (status, metrics and activity can read another project)')
        parser.add_argument('--json', action='store_true')
        return parser

    create = command(commands, 'create')
    create.add_argument('name')
    for role in ROLE_NAMES:
        create.add_argument(f'--{role}-tool', required=True)
        create.add_argument(f'--{role}-model')
    status = command(commands, 'status')
    status.add_argument('identity', nargs='?')
    status.add_argument('--history', action='store_true', help="include every plan's Workers, questions and closure facts")
    status.add_argument('--text', action='store_true', help='print a short summary with the health of Workers and roles')
    command(commands, 'metrics')
    log = command(commands, 'activity')
    log.description = 'List what was decided and what happened, newest first, with reasons and outcomes. It changes nothing'
    log.add_argument('--show', choices=activity.SHOW, default='main', help='all adds messages, usage and quota readings (default: main)')
    log.add_argument('--action', metavar='ACTION', help='Only this action, as M1A1 of the current plan or P1/M1A1')
    log.add_argument('--worker', metavar='W')
    log.add_argument('--question', metavar='Q')
    log.add_argument('--limit', type=int, default=activity.LIMIT, help=f'Steps in a page, at most {activity.MOST}')
    log.add_argument('--before', metavar='PLACE', help='The next older page: what `older` of the last one names')
    advice = command(commands, 'recommend')
    advice.description = ('Say which tool and model fox execute would use now, and why. It reads quota as a hire does, '
                          'and starts, records and changes nothing')
    advice.add_argument('action', nargs='?', help='An eligible action: its budget and launch options are checked too')
    request_options(advice)
    policy = command(commands, 'providers')
    policy.description = ('Show or set which agent tools this project prefers, falls back to and excludes. A list given '
                          'replaces that list and leaves the others; none empties it. Nothing running is stopped')
    for name, text in (('prefer', 'Preferred, best first'), ('fallback', 'Used, in order, when no preferred one can run'),
                       ('exclude', 'Never used in this project')):
        policy.add_argument(f'--{name}', nargs='+', metavar='TOOL', help=text)
    policy.add_argument('--clear', action='store_true', help='Remove the policy: Relay chooses among every tool again')
    chosen = command(commands, 'role')
    chosen.description = 'Choose the tool and model Paxton or Fox uses from its next start'
    chosen.add_argument('role', choices=tuple(ROLE_NAMES))
    chosen.add_argument('--tool', required=True)
    chosen.add_argument('--model')
    recovering = command(commands, 'recovery')
    recovering.description = 'Show recoveries under way, or turn automatic recovery of Workers on or off for this project'
    recovering.add_argument('--auto', choices=('on', 'off'))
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
                          help='Restart live roles now, resuming their conversations')
    for role, names in {'paxton': ('new-plan', 'append', 'edit', 'consult', 'answer', 'withdraw', 'budget', 'pause', 'resume', 'close'),
                        'fox': ('execute', 'steer', 'continue', 'push-back', 'relaunch', 'inspect', 'recover', 'signoff', 'accept-worker', 'give-up', 'confirm', 'close', 'stop-worker', 'run-script'),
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
                p.add_argument('--mode', choices=budget.MODES, default=budget.CONTROL,
                               help='stop-after-observation stops Worker sessions once observed usage reaches the limit')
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
                for value in records.TERMINAL_ACTIONS:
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
                p.add_argument('--cwd', help='Folder to run in (default: the project)')
                p.add_argument('--timeout', type=int, default=scripts.DEFAULT_SECONDS)
                p.add_argument('--env', action='append', default=[], metavar='NAME=VALUE',
                               help='Variable added to the environment; repeatable')
                p.add_argument('--cmd', nargs=argparse.REMAINDER, required=True,
                               help='Program and arguments, taken as they are; give it last')
            elif name == 'relaunch':
                p.description = ('Launch the current attempt of ACTION again after it did not start: the same Worker, '
                                 'brief, worktree and lineage, and no push-back. Refused while its earlier launch '
                                 'could still start')
                p.add_argument('action')
            elif name == 'inspect':
                p.description = ('Say what is known of whether WORKER has ended, what is not, and what each choice would do. '
                                 'It changes nothing')
                p.add_argument('worker')
            elif name == 'recover':
                p.description = ('Replace WORKER, once it has ended, by one linked Worker with its brief, worktree and history, '
                                 'and no push-back. Refused while Relay cannot show that it has ended, unless the owner says so')
                p.add_argument('worker')
                p.add_argument('--ended', metavar='STATEMENT', help="The owner's words that it has ended. Recorded; needs --seen")
                p.add_argument('--seen', metavar='TOKEN', help='From inspect: names exactly what was not proven when the owner was asked')
                p.add_argument('--tool', help='Another tool (default: the same, or one with room after a usage limit)')
                p.add_argument('--model')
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
                                   help="Start the Worker's CLI with its subagents turned off")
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
                p.add_argument('--close-as', choices=records.TERMINAL_ACTIONS,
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
                request_options(p)
                p.add_argument('--allow-excluded', metavar='APPROVAL',
                               help="The owner's approval to use the excluded provider named by --tool, for this one "
                                    'Worker. It is recorded and carries over to no other')


def read(value):
    return sys.stdin.read() if value == '-' else value


def project_of(args):
    here = ops.current_session()
    name = args.project or (here[1] if here else None)
    if not name:
        raise ValueError('Give --project NAME or run from a managed Relay session')
    if here and here[1] != name and args.relay_command not in READ_COMMANDS:
        raise errors.Conflict(f'This session belongs to {here[1]}')
    project = Projects.find(name)
    if project is None or project.owner != OWNER:
        raise errors.Conflict(f'{name} is not a Relay project')
    return project, here


def project_status(project):
    return status.with_health(project, status_of(project, ops.current_session()))


def status_of(project, here, identity=None, history=False):
    return quotes.record(_status_of(project, here, identity, history))


def _status_of(project, here, identity, history):
    if identity is None and not history:
        cached = storage.current(project, here)
        if cached is not None:
            return cached
        data = store.load(project.name, view='current')
        return status.with_recovery(account.overview(project, data, here), data)
    data = store.load(project.name)
    return status.with_recovery(account.overview(project, data, here, identity, history=history), data)


def invoke(args):
    if args.relay_command == 'create':
        return relay.create_project(args.name, {r: {'tool': getattr(args, f'{r}_tool'), 'model': getattr(args, f'{r}_model')}
                                               for r in ROLE_NAMES})
    project, here = project_of(args)
    if args.relay_command == 'status':
        found = status_of(project, here, args.identity, args.history)
        # The history is the stored record as it is; health is about now.
        return found if args.history else status.with_health(project, found)
    if args.relay_command == 'activity':
        return activity.read(project, show=args.show, action=args.action, worker=args.worker, question=args.question,
                             before=args.before, limit=args.limit)
    if args.relay_command == 'recommend':
        return engine.dry_run(project, store.load(project.name), args.action, tool=args.tool, model=args.model,
                                 tier=args.tier, evidence=gather(project, args.tool, args.model))
    if args.relay_command == 'providers':
        return providers_command(project, here, args)
    if args.relay_command == 'role':
        return providers.set_role(project, args.role, args.tool, args.model, actor=here[0] if here else None)
    if args.relay_command == 'recovery':
        return recovery_command(project, here, args)
    if args.relay_command == 'rebuild-index':
        return storage.rebuild(project)
    if args.relay_command == 'migrate-storage':
        return migration.migrate(project, apply=args.apply, rollback=args.rollback, here=here)
    if args.relay_command == 'upgrade':
        if args.restart_roles:
            if not args.apply:
                raise ValueError('--restart-roles needs --apply')
            upgrade.check_restart_caller(project, store.load(project.name), here)
        return upgrade.upgrade(project, apply=args.apply, restart=args.restart_roles)
    if args.relay_command == 'gc':
        if args.apply is None and args.restore is None:
            return archive.dry_run(project, store.load(project.name))
        manifest = None
        if args.apply is not None:
            manifest = json.loads(sys.stdin.read() if args.apply == '-' else Path(args.apply).read_text())
        with store.locked(project.name):
            return archive.collect(project, store.load(project.name), manifest, restore_id=args.restore)
    if args.relay_command == 'metrics':
        data = store.load(project.name)
        return usage.new_report(project, data, current_role=account.current_role(project, data, here))
    if args.operation == 'inspect':
        return quotes.record(recovery.inspect(project, store.load(project.name), args.worker))
    if args.operation == 'tail':
        return tail_command(project, here, args)
    if args.operation == 'stop-worker':
        return stop_command(project, here, args)
    if args.operation == 'run-script':
        return script_command(project, here, args)
    if args.operation == 'execute':
        prepare_execute(project, args)
    if args.operation in ('execute', 'consult'):
        args.evidence = gather(project, args.tool, args.model)
    if args.operation == 'push-back':
        args.evidence = replacement_evidence(project, args)
    if args.operation == 'recover':
        args.evidence = recovery_evidence(project, args)
    with store.locked(project.name):
        data = store.load(project.name)
        if role := account.current_role(project, data, here):
            role_instructions.mark_refreshed(data, role, 'next command')
        if args.operation in ('execute', 'steer', 'continue', 'consult', 'push-back', 'recover', 'new-plan', 'signoff', 'accept-worker', 'give-up', 'close', 'budget'):
            relay.collect_usage(project, data)
        questions.review_questions(data)
        try:
            result = mutate(project, data, here, args)
        except (engine.Undelivered, engine.LateReport):
            store.save(project.name, data)
            raise
        except budget.AdmissionDenied as exc:
            # Discard partial changes from a rejected compound command.
            audit = store.load(project.name)
            meter.event(audit, 'budget.exhausted', plan=exc.plan, action=exc.action, reason=str(exc))
            if args.operation == 'recover':
                recovery.refused(audit, args.worker, exc, here[0] if here else None)
            store.save(project.name, audit)
            raise
        except (errors.Conflict, OpsError) as exc:
            if args.operation == 'recover':
                audit = store.load(project.name)
                recovery.refused(audit, args.worker, exc, here[0] if here else None)
                store.save(project.name, audit)
            raise
        questions.review_questions(data)
        store.save(project.name, data)
        documents.render(project, data)
        found = quotes.record(status.with_recovery(account.overview(project, data, here), data))
        result = {**result, 'status': status.with_health(project, found)}
    try:
        delivery.kick(project.name)
    except (OpsError, OSError) as exc:
        result['delivery_pending'] = str(exc)
        result['next'] = 'The command is recorded. The service loop will retry pending delivery; do not repeat the mutation.'
    return result


def providers_command(project, here, a):
    given = {name: [] if value == ['none'] else value for name in provider_policy.LISTS if (value := getattr(a, name)) is not None}
    if a.clear and given:
        raise ValueError('--clear takes no lists')
    actor = here[0] if here else None
    if a.clear:
        return providers.clear(project, actor=actor)
    if given:
        return providers.change(project, given, actor=actor)
    return provider_policy.report(project, store.load(project.name))


def gather(project, tool=None, model=None):
    policy = provider_policy.read(project.settings, {})
    exclude = None if policy.problem else recommend.skipped(policy, tool, model)
    return {} if exclude is None else quota.gather(project, tool, exclude)


def replacement_evidence(project, args):
    """Quota for a fresh replacement, read only when the policy makes Relay choose its provider again."""
    policy = provider_policy.read(project.settings, {})
    if not args.fresh or not policy.exclude:
        return None
    data = store.load(project.name)
    old = records.worker_for(data, args.action)
    return gather(project, model=recommend.asked(data, old)['model']) if old['tool'] in policy.exclude else None


def recovery_evidence(project, args):
    """Quota for a manual recovery, read only when Relay has to choose another provider."""
    data = store.load(project.name)
    old = recovery.worker(data, args.worker)
    policy = provider_policy.read(project.settings, {})
    if args.model or (old.get('recovery') or {}).get('cause') == 'quota' or old['tool'] in policy.exclude:
        return gather(project, args.tool, args.model or recommend.asked(data, old)['model'])
    return None


def recovery_command(project, here, a):
    if a.auto is not None:
        recovery.set_automatic(project, a.auto == 'on', actor=here[0] if here else None)
        project = Projects.find(project.name)
    return status.recovery(store.load(project.name), recovery.automatic(project))


def prepare_execute(project, args):
    """Read the brief and check the repository before taking the state lock."""
    args.brief = read(args.brief)
    args.launch = {'worktree': args.worktree, 'base': args.base, 'no_subagents': args.no_subagents}
    data = store.load(project.name)
    policy = plans.launch_policy(data, args.action, args.launch)
    args.resolved = (worktrees.resolve(project, data, policy['worktree'], policy['base'])
                     if policy['worktree'] else None)


def tail_command(project, here, a):
    """Strictly a read of the recorded output: nothing is sent to the Worker."""
    data = store.load(project.name)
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


def stop_command(project, here, a):
    reason = read(a.reason)
    with store.locked(project.name):
        data = store.load(project.name)
        record = control.request_stop(data, a.worker, reason, here[0] if here else None)
        store.save(project.name, data)
    outcome = control.stop(project.name, data['workers'][a.worker], record)
    with store.locked(project.name):
        data = store.load(project.name)
        control.finish_stop(data, a.worker, record, outcome)
        store.save(project.name, data)
    try:
        delivery.kick(project.name)
    except (OpsError, OSError):
        pass
    return {'worker': a.worker, 'outcome': outcome, 'status': data['workers'][a.worker]['status'],
            'next': 'The Worker record stays open with its partial work. Give it up, or push back after a report.'}


def script_command(project, here, a):
    """Record, run outside the state lock, then record what happened."""
    with store.locked(project.name):
        data = store.load(project.name)
        record = scripts.start(project, data, a.action, a.cmd, cwd=a.cwd, timeout=a.timeout, env=a.env,
                               launched_by=here[0] if here else None)
        store.save(project.name, data)
    result = scripts.run(project, data, record)
    with store.locked(project.name):
        data = store.load(project.name)
        record = scripts.finish(data, record['id'], result)
        store.save(project.name, data)
    return {**record, 'stdout_tail': scripts.tail(record, 'stdout'), 'stderr_tail': scripts.tail(record, 'stderr')}


def choose(project, data, here, a):
    no_subagents = a.operation == 'execute' and plans.launch_policy(data, a.action, a.launch)['no_subagents']
    return selecting.choose(data, a.tool, a.model, a.tier, a.evidence, policy=providers.current(project, data),
                         approval=a.allow_excluded, by=here[0] if here else None, no_subagents=no_subagents)


def mutate(project, data, here, a):
    kind = a.operation
    if kind == 'new-plan':
        document = json.loads(read(a.file) if a.file == '-' else Path(a.file).read_text())
        return engine.new_plan(project, data, document, read(a.approval), expected_track=a.expected_track)
    if kind == 'budget':
        value = None if a.revoke else {'limit': a.limit, 'mode': a.mode}
        return budget.revision(data, a.plan, a.action, value)
    if kind == 'append':
        return plans.append(project, data, a.milestone, read(a.title), read(a.goal), [read(c) for c in a.accept],
                             a.after or (), plan_id=a.plan, actor_session=here[0] if here else None)
    if kind == 'edit':
        return plans.edit(project, data, a.action, title=None if a.title is None else read(a.title),
                           goal=None if a.goal is None else read(a.goal),
                           acceptance=None if a.accept is None else [read(c) for c in a.accept],
                           after=[] if a.clear_after else a.after, plan_id=a.plan,
                           actor_session=here[0] if here else None)
    if kind == 'consult':
        return engine.consult(project, data, a.question, read(a.recommend), choose(project, data, here, a), a.owner_only, supersedes=a.supersedes)
    if kind == 'answer':
        return questions.answer(project, data, a.question, read(a.answer), a.by)
    if kind == 'withdraw':
        return questions.withdraw(data, a.question, read(a.reason))
    if kind == 'close' and a.relay_command == 'fox':
        return engine.close_action(project, data, a.action, a.outcome, read(a.evidence), a.authorization,
                                   actor_session=here[0] if here else None)
    if kind == 'accept-worker':
        return engine.accept_worker(project, data, a.worker, read(a.checked), actor_session=here[0] if here else None)
    if kind in ('pause', 'resume', 'close'):
        return plans.control(project, data, kind, read(a.reason) if kind == 'close' else None)
    if kind == 'execute':
        return engine.execute(project, data, a.action, a.brief, choose(project, data, here, a),
                              a.launch, a.resolved)
    if kind == 'push-back':
        text = a.gap or a.better
        if not text and not a.fresh:
            raise ValueError('Give --gap or --better')
        return engine.push_back(project, data, a.action, read(text), 'gap' if a.gap else 'better' if a.better else None,
                                retry=launching.retry, fresh=a.fresh, evidence=a.evidence)
    if kind == 'relaunch':
        return launching.retry(project, data, a.action)
    if kind == 'recover':
        return recovery.recover(project, data, a.worker, retry=launching.retry,
                                ended=None if a.ended is None else read(a.ended), seen=a.seen,
                                tool=a.tool, model=a.model, evidence=a.evidence, by=here[0] if here else None)
    if kind == 'steer':
        return engine.steer(project, data, a.action, read(a.text), worker=a.worker, plan_id=a.plan)
    if kind == 'continue':
        return engine.checkpoint(project, data, a.action, None if a.note is None else read(a.note))
    if kind in ('signoff', 'give-up'):
        return engine.finish(project, data, a.action, read(a.checked if kind == 'signoff' else a.learned),
                             kind == 'signoff', actor_session=here[0] if here else None)
    if kind == 'confirm':
        return questions.confirm(project, data, read(a.question), read(a.recommend), a.action, a.owner_only,
                              supersedes=a.supersedes, close_as=a.close_as, if_revision=a.if_revision,
                              obsolete_if=a.obsolete_if)
    if kind == 'report':
        if not here and len(records.open_workers(data)) != 1:
            raise errors.Conflict('Report from the assigned Worker session when several Workers are open')
        session = here[0] if here else records.open_workers(data)[0]['session']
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
        elif args.relay_command == 'status' and args.text and not args.json:
            print(status.text(result))
        elif args.relay_command == 'activity' and not args.json:
            print(activity.text(result))
        elif args.relay_command == 'recommend' and not args.json:
            print(recommend.format_text(result))
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
    except (errors.Conflict, ProjectError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(3) from None
    except ValueError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(2) from None
    except (OpsError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        raise SystemExit(1) from None
