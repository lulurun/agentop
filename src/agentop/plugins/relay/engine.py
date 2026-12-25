"""Relay's command transitions and durable records."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from agentop import harnesses

from . import (
    artifacts,
    budget,
    chooser,
    meter,
    metrics,
    outcomes,
    providers,
    quota,
    quotes,
    recommend,
    relay,
    role_instructions,
    snapshot,
    telemetry,
    worktrees,
)
from .role_instructions import DISCUSSION

DEFAULTS = {'decision_timeout': 3600, 'decision_score': 70, 'push_backs': 5, 'auto_recovery': True}
TERMINAL_ACTIONS = ('done', 'skipped')
# A Worker attempt in one of these states has no turn which could still receive an instruction.
ENDED_LAUNCHES = ('budget-stopped', 'operator-stopped', 'denied', 'uncertain', 'failed', 'withdrawn')
# A launch in one of these states did not start; `fox relaunch` retries it (retry_launch).
RETRYABLE_LAUNCHES = ('failed', 'uncertain', 'denied')
_SCOPE = ('worker', 'round', 'plan', 'question', 'question_revision', 'recommendation_revision')
PREDICATE = re.compile(r'actions_exist\(\s*plan=(P[1-9][0-9]*)\s*,\s*ids=\[([^\]]*)\]\s*\)')

fresh = relay.fresh
load = relay.load
save = relay.save


class Undelivered(relay.Conflict):
    """A refused report which handed instructions over, so the hand-over must be saved."""


class LateReport(relay.Conflict):
    """A report from a replaced attempt: refused as the current one, and kept as late, which must be saved."""


def event(data, kind, **fields):
    item = {'id': uuid.uuid4().hex, 'at': time.time(), 'kind': kind, **fields}
    data['events'].append(item)
    return item


def queue(data, target, text, **scope):
    mid = uuid.uuid4().hex
    data['messages'][mid] = {'id': mid, 'effect_id': mid, 'target': target, 'text': quotes.text(text), 'state': 'queued',
                            'created_at': time.time(), 'submission': 'pending', 'disposition': 'active', **scope}
    return mid


def supersede_message(data, message, reason):
    if message.get('disposition') == 'superseded':
        return
    if message['state'] in ('queued', 'held'):
        message['state'] = 'dropped'
    message.update(disposition='superseded', superseded_at=time.time(), superseded_reason=reason)
    event(data, 'message.superseded', effect=message['id'], reason=reason)


def open_workers(data, coordinator=None):
    return [w for w in data['workers'].values() if w['status'] == 'open'
            and (coordinator is None or w['coordinator'] == coordinator)]


def end_consults(data, why, wanted=lambda worker: True):
    """End experts nobody will judge any more, so one that hangs can't hold anything up."""
    for w in open_workers(data, 'paxton'):
        if wanted(w):
            w.update(status='failed', closed_at=time.time(), note=why)


def actions(plan):
    return {a['id']: a for m in (plan or {}).get('milestones', []) for a in m['actions']}


def plan(data):
    return data['plans'].get(data['current_plan'])


def settings(project):
    return {**DEFAULTS, **{k: v for k, v in project.settings.items() if k in DEFAULTS}}


def check_acyclic(refs):
    try:
        tuple(TopologicalSorter({k: a['depends_on'] for k, a in refs.items()}).static_order())
    except CycleError:
        raise ValueError('Cyclic dependencies') from None


def launch_config(value):
    """A plan's or action's launch defaults."""
    if not isinstance(value, dict) or set(value) - {'no_subagents', 'worktree', 'base'}:
        raise ValueError('launch takes no_subagents, worktree and base')
    if not isinstance(value.get('no_subagents', False), bool):
        raise ValueError('launch.no_subagents must be true or false')  # noqa: TRY004
    for key in ('worktree', 'base'):
        if key in value:
            relay.text(value[key], f'launch.{key}')
    return dict(value)


def launch_policy(data, aid, override=None):
    """What an execute of `aid` uses: plan defaults, then the action's, then the command. A default only tightens."""
    current = plan(data) or {}
    action = actions(plan(data)).get(aid, {})
    layers = [current.get('launch', {}), action.get('launch', {}), override or {}]
    merged = {}
    for layer in layers:
        if 'worktree' in layer:
            merged.pop('base', None)
        merged.update({k: v for k, v in layer.items() if v is not None and k != 'no_subagents'})
    if not merged.get('worktree') and merged.get('base'):
        raise ValueError('--base needs a worktree')
    return {'no_subagents': any(layer.get('no_subagents') for layer in layers),
            'worktree': merged.get('worktree'), 'base': merged.get('base')}


def normalize(document):
    if not isinstance(document, dict) or not isinstance(document.get('milestones'), list) or not document['milestones']:
        raise ValueError('A plan needs direction and nonempty milestones')
    direction = relay.text(document.get('direction'), 'direction')
    milestones, refs, keys = [], {}, {}
    titles = set()
    for i, raw in enumerate(document['milestones'], 1):
        mid = f'M{i}'
        milestone = {'id': mid, 'title': relay.text(raw.get('title'), 'milestone title'), 'actions': []}
        for j, item in enumerate(relay._items(raw.get('actions'), 'actions'), 1):
            aid = f'{mid}A{j}'
            title = relay.text(item.get('title'), 'title')
            if title in titles:
                raise ValueError(f'Duplicate action title: {title}')
            titles.add(title)
            acceptance = [relay.text(v, 'criterion') for v in relay._items(item.get('acceptance'), 'acceptance')]
            deps = item.get('depends_on', [])
            if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
                raise ValueError('depends_on must be action references')
            action = {'id': aid, 'title': title, 'goal': relay.text(item.get('goal'), 'goal'),
                      'acceptance': acceptance, 'depends_on': deps, 'status': 'pending', 'push_backs': 0, 'allowance': 0}
            if 'budget' in item:
                action['budget'] = budget.config(item['budget'])
            if 'launch' in item:
                action['launch'] = launch_config(item['launch'])
            key = item.get('key', aid)
            if key in keys:
                raise ValueError(f'Duplicate action key {key}')
            keys[key] = aid
            refs[aid] = action
            milestone['actions'].append(action)
        milestones.append(milestone)
    for action in refs.values():
        action['depends_on'] = [keys.get(d, d) for d in action['depends_on']]
        if any(d not in refs for d in action['depends_on']):
            raise ValueError('Unknown dependency')
    check_acyclic(refs)
    normalized = {'direction': direction, 'milestones': milestones}
    if 'budget' in document:
        normalized['budget'] = budget.config(document['budget'])
    if 'launch' in document:
        normalized['launch'] = launch_config(document['launch'])
    return normalized


TRACK_MARKERS = frozenset({'PLAN.md', 'DIRECTION.md', 'EXECUTIONS.md', 'DECISIONS.md', 'CLOSED.md'})


def track_reference(project, data):
    numbers = [int(k[1:]) for k in data['plans']]
    if pin := data.get('next_direction_track'):
        return pin
    root = project.dir / 'track'
    if root.is_dir():
        numbers.extend(int(p.name) for p in root.iterdir() if re.fullmatch(r'[1-9][0-9]*', p.name)
                       and p.is_dir() and any((p / name).exists() for name in TRACK_MARKERS))
    return f'track/{max(numbers, default=0) + 1}'


def ambiguous_track(project, track):
    path = project.dir / track
    return (path.is_symlink() or path.parent.is_symlink()
            or (path.exists() and (not path.is_dir() or any(f.name != DISCUSSION for f in path.iterdir()))))


def pin_next_track(project, data):
    track = track_reference(project, data)
    if not ambiguous_track(project, track):
        data['next_direction_track'] = track


def new_plan(project, data, document, approval, *, expected_track=None):
    normalized = normalize(document)
    approval = relay.text(approval, 'owner approval')
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    if data.get('queued_plan'):
        raise relay.Conflict('A plan change is already waiting for Workers to finish')
    previous = data['current_plan']
    track = track_reference(project, data)
    if expected_track is not None and expected_track != track:
        raise relay.Conflict(f'Expected {expected_track}, but the next direction is {track}. Review status before approving')
    pid = f'P{track.split("/")[-1]}'
    path = project.dir / track
    if (pid in data['plans'] or path.is_symlink() or path.parent.is_symlink()
            or (path.exists() and not path.is_dir())
            or any((path / name).exists() or (path / name).is_symlink() for name in TRACK_MARKERS)):
        raise relay.Conflict(f'{track} conflicts with a registered or historical track. Inspect the folder and Relay records')
    if not data.get('next_direction_track') and expected_track is None and ambiguous_track(project, track):
        raise relay.Conflict(f'{track} has unregistered attachments. Inspect it and use --expected-track {track} if it is the draft')
    normalized.update(id=pid, approval=approval, created_at=time.time())
    data['plans'][pid] = normalized
    data['queued_plan'] = pid
    data.pop('next_direction_track', None)
    pin_next_track(project, data)
    event(data, 'paxton.new-plan', plan=pid, approval=approval, track=track)
    settle(project, data)
    if previous and not open_workers(data, 'fox') and data['roles'].get('fox', {}).get('session'):
        request_clear(data)
    return {'plan': pid}


def settle(project, data):
    if open_workers(data, 'fox'):
        return
    if data['run_state'] == 'closing':
        data['run_state'] = 'closed'
        data.pop('clear_requested', None)
        end_consults(data, 'The project closed')
        for mid, message in data['messages'].items():
            if message['state'] not in ('sent', 'dropped'):
                message.setdefault('id', mid)
                supersede_message(data, message, 'The project closed')
        event(data, 'closed')
        return
    paused = data['run_state'] == 'paused'
    current = plan(data)
    if (current and data['run_state'] in ('running', 'paused')
            and all(a['status'] in TERMINAL_ACTIONS for a in actions(current).values())):
        data['run_state'] = 'complete'
        queue(data, 'paxton', f'{current["id"]} is complete. Read status, judge the whole against the direction, append missing work or tell the owner it is done.', plan=current['id'])
        event(data, 'plan.complete', plan=current['id'])
    if data.get('queued_plan'):
        pid = data.pop('queued_plan')
        data['queued_plan'] = None
        data.update(current_plan=pid, run_state='paused' if paused else 'running')
        for q in data['questions'].values():
            if q.get('plan') != pid and not cancelled(q):
                cancel_question(data, q, f'{pid} replaced the plan', historical=True)
        queue(data, 'fox', f'Paxton approved {pid}. Read FOX_SKILL.md completely, run agentop relay status --json, and execute eligible actions.', plan=pid)
        started = event(data, 'plan.start', plan=pid)['at']
        for role, entry in data['roles'].items():
            existing = data.get('usage_v1', {}).get('epochs', {}).get(entry.get('session'))
            if existing:
                meter.anchor(data, existing['session'], existing['tool'], role, pid, at=started)


def plan_revision(target):
    return target.get('revision', 1)


def editable_plan(data, pid=None):
    """The plan an append or edit applies to: the current one, or `pid` naming it or the queued one."""
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    current, queued = data.get('current_plan'), data.get('queued_plan')
    if pid is None:
        if queued:
            raise relay.Conflict(f'{queued} is queued to replace {current}. Add --plan {queued} to change the queued plan')
        pid = current
    if pid not in data['plans']:
        raise relay.Conflict(f'No plan {pid}' if pid else 'There is no current plan')
    if queued and pid == current:
        raise relay.Conflict(f'{pid} is draining and {queued} replaces it. Use --plan {queued}')
    if pid not in (current, queued):
        raise relay.Conflict(f'{pid} is history. Choose the current or queued plan')
    return data['plans'][pid]


def dependencies(data, target, aid, references):
    refs = actions(target)
    found = list(dict.fromkeys(relay.text(r, 'dependency') for r in references))
    for ref in found:
        if ref == aid:
            raise ValueError(f'{aid} cannot depend on itself')
        if ref not in refs:
            others = [pid for pid, p in data['plans'].items() if ref in actions(p)]
            hint = f'; it belongs to {", ".join(others)} and dependencies cannot cross plans' if others else ''
            raise ValueError(f'Unknown dependency {ref} in {target["id"]}{hint}')
    return found


def next_action_id(data, target, milestone):
    used = [*actions(target), *(e.get('action') for e in data['events'] if e.get('plan') == target['id'])]
    numbers = [int(m[1]) for a in used if a and (m := re.fullmatch(rf'{milestone["id"]}A([0-9]+)', a))]
    return f'{milestone["id"]}A{max(numbers, default=0) + 1}'


def title_taken(target, title, aid=None):
    if any(a['title'] == title and a['id'] != aid for a in actions(target).values()):
        raise relay.Conflict('An action with that title already exists')


def record_plan_change(data, target, kind, aid, actor_session, verb, **fields):
    target['revision'] = plan_revision(target) + 1
    event(data, kind, plan=target['id'], action=aid, revision=target['revision'], actor='paxton',
          actor_session=actor_session, **fields)
    # A queued plan's messages would be dropped as stale; its adoption message covers the change.
    if target['id'] == data['current_plan']:
        queue(data, 'fox', f'Paxton {verb} {aid}. Run agentop relay status and pursue eligible work.', plan=target['id'])


def append(project, data, milestone, title, goal, acceptance, after=(), *, plan_id=None, actor_session=None):
    target = editable_plan(data, plan_id)
    title = relay.text(title, 'title')
    title_taken(target, title)
    group = next((m for m in target['milestones'] if m['id'] == milestone), None)
    if not group:
        raise relay.Conflict(f'No milestone {milestone} in {target["id"]}')
    aid = next_action_id(data, target, group)
    action = {'id': aid, 'title': title, 'goal': relay.text(goal, 'goal'),
              'acceptance': [relay.text(v, 'criterion') for v in acceptance],
              'depends_on': dependencies(data, target, aid, after),
              'status': 'pending', 'push_backs': 0, 'allowance': 0}
    check_acyclic({**actions(target), aid: action})
    group['actions'].append(action)
    if target['id'] == data['current_plan'] and data['run_state'] == 'complete':
        data['run_state'] = 'running'
    record_plan_change(data, target, 'action.appended', aid, actor_session, 'appended', previous=None,
                       changes={k: action[k] for k in ('title', 'goal', 'acceptance', 'depends_on')})
    review_questions(data)
    return {'plan': target['id'], 'action': aid, 'revision': target['revision']}


def edit(project, data, aid, *, title=None, goal=None, acceptance=None, after=None, plan_id=None,
         actor_session=None):
    """Change a pending action; `after` replaces its dependencies and None leaves a field unchanged."""
    target = editable_plan(data, plan_id)
    refs = actions(target)
    action = refs.get(aid)
    if not action:
        raise relay.Conflict(f'No action {aid} in {target["id"]}')
    if any(w['plan'] == target['id'] and w.get('action') == aid for w in open_workers(data, 'fox')):
        raise relay.Conflict(f'{aid} has an open Worker; only a pending action can be edited')
    if action['status'] != 'pending':
        raise relay.Conflict(f'{aid} is {action["status"]}; only a pending action can be edited')
    if title is None and goal is None and acceptance is None and after is None:
        raise ValueError('Give --title, --goal, --accept, --after or --clear-after')
    changes = {}
    if title is not None:
        changes['title'] = relay.text(title, 'title')
        title_taken(target, changes['title'], aid)
    if goal is not None:
        changes['goal'] = relay.text(goal, 'goal')
    if acceptance is not None:
        changes['acceptance'] = [relay.text(v, 'criterion') for v in relay._items(acceptance, 'acceptance')]
    if after is not None:
        changes['depends_on'] = dependencies(data, target, aid, after)
    changes = {k: v for k, v in changes.items() if v != action[k]}
    if not changes:
        return {'plan': target['id'], 'action': aid, 'revision': plan_revision(target), 'unchanged': True}
    check_acyclic({**refs, aid: {**action, **changes}})
    previous = {k: action[k] for k in changes}
    action.update(changes)
    if changes.keys() - {'depends_on'}:
        # An approval to close covered the old wording.
        for q in list(data['questions'].values()):
            if q.get('plan') == target['id'] and q.get('action') == aid and q.get('close_as') and not cancelled(q):
                cancel_question(data, q, f'{aid} was edited', historical=True)
    record_plan_change(data, target, 'action.edited', aid, actor_session, 'edited', previous=previous, changes=changes)
    review_questions(data)
    return {'plan': target['id'], 'action': aid, 'revision': target['revision']}


def eligible(data):
    current = plan(data)
    if data['run_state'] != 'running' or data.get('queued_plan') or not current:
        return []
    refs = actions(current)
    held = {q.get('action') for q in data['questions'].values()
            if q.get('plan') == current['id'] and not q.get('answer') and not cancelled(q)}
    return [aid for aid, a in refs.items() if a['status'] == 'pending' and aid not in held
            and all(refs[d]['status'] == 'done' for d in a['depends_on'])]


def worker_for(data, action):
    found = [w for w in open_workers(data) if w.get('action') == action and w['plan'] == data['current_plan']]
    if not found:
        raise relay.Conflict(f'No open Worker for {action}')
    return found[0]


def choose(data, tool=None, model=None, tier=None, evidence=None, *, policy=providers.NONE, approval=None, by=None,
           no_subagents=False, avoid=None):
    """`evidence` is quota.gather's, read before the state lock; without a named tool it decides availability.

    `policy` is providers.current's; `approval` is the owner's for a named provider it excludes. No `tier` means
    standard, and is kept as not given. `avoid` is a tool which is at its limit now, whatever was measured.
    """
    installed = recommend.ordered(h.name for h in harnesses.installed())
    if not installed:
        raise relay.Conflict('No agent CLI installed')
    evidence = evidence or {}
    now = time.time()
    unavailable = {n: v['unavailable'] for n, v in evidence.items() if 'unavailable' in v}
    if avoid:
        unavailable[avoid] = 'its Worker reached the usage limit'
    if no_subagents:
        unavailable.update({n: NO_SUBAGENTS_OPTION for n in installed if not harnesses.get_agent(n).can_disable_subagents})
    named, wanted, fixed = tool, model, None
    if model and not tool and not policy.problem:
        fixed = recommend.offering(policy, model, installed)
        if len(fixed) == 1:
            named, wanted = next((name, found.id) for name, found in fixed.items())
        unavailable.update({n: f'does not list {model}' for n in installed if n not in fixed})
    records = outcomes.gather(data, tier or 'standard', now) if not named and (tier or not model) else {}
    try:
        selection = providers.choose(
            policy, tier or 'standard', installed, {n: v.get('reading') for n, v in evidence.items()}, named_tool=named,
            named_model=wanted, approval=approval, by=by, unavailable=unavailable, accounts={n: v.get('account') for n, v in evidence.items()},
            history=quota.history(data, installed, now), outcomes=records, fixed=fixed, now=now)
    except chooser.NoProvider as exc:
        raise relay.Conflict(str(exc)) from None
    if named and not tool:
        selection['trace']['decided_by'] = 'model'
        selection['why'] = f'{named} is {recommend.DECIDED["model"]}, {model}'
    if selection['basis']['mode'] == 'auto':
        selection['basis']['history_seconds'] = quota.HISTORY_SECONDS
        for name in harnesses.names():
            if name not in installed and name not in policy.exclude:
                selection['basis']['providers'][name] = {'state': 'unavailable', 'reason': 'not installed'}
    recommend.explain(selection, policy, records, now, tool=tool, model=model, tier=tier)
    relay.pair(selection['tool'], selection['model'])
    return selection


NO_SUBAGENTS_OPTION = 'has no option to turn off subagents'


def require_launch(tool, no_subagents):
    if no_subagents and not harnesses.get_agent(tool).can_disable_subagents:
        raise relay.Conflict(f'{tool} {NO_SUBAGENTS_OPTION}. Dispatch without --no-subagents, or choose a tool which has one')


def new_worker(project, data, coordinator, brief, selection, *, action=None, question=None, lineage=None,
               no_subagents=False, checkout=None, inherit=None):
    """Record one Worker attempt and its first round. Returns it with its assignment prompt."""
    wid = f'W{len(data["workers"]) + 1}'
    pid = data['current_plan']
    override = selection.get('override')
    providers.require(project, data, selection['tool'], override=override)
    require_launch(selection['tool'], no_subagents)
    prefix = f'{pid}_{action}' if action else f'consult_{question or wid}'
    folder = artifacts.worker_dir(pid, wid)
    artifact = (folder / f'{prefix}_{wid}.md').as_posix()
    worker = {'id': wid, 'plan': pid, 'action': action, 'question': question, 'coordinator': coordinator,
              'session': harnesses.get_agent(selection['tool']).new_session_name(wid),
              'tool': selection['tool'], 'model': selection['model'], 'selection': selection['why'],
              'brief': relay.text(brief, 'brief'), 'artifact': artifact, 'artifact_layout': 1,
              'status': 'open', 'project': project.name,
              'opened_at': time.time(), 'rounds': [{'round': 1, 'sent_at': time.time()}],
              'launch': 'replacement-pending' if lineage else 'queued', **(lineage or {})}
    if override:
        worker['provider_override'] = override
        event(data, 'provider.exclusion-overridden', worker=wid, action=action, question=question, **override)
    budget.admit(data, worker)
    meter.anchor(data, worker['session'], worker['tool'], 'worker' if coordinator == 'fox' else 'consult',
                 pid, at=worker['opened_at'], action=action, attempt=wid)
    if no_subagents:
        worker['no_subagents'] = True
    tree = None
    if checkout:
        tree = worktrees.reserve(data, project, worker, checkout)
    elif inherit:
        tree = data['worktrees'][inherit]
        if tree['state'] not in worktrees.ACTIVE:
            raise relay.Conflict(f'{inherit} was already cleaned up; give up and dispatch again')
        tree['worker'] = wid
    if tree:
        worker['worktree'] = tree['id']
    data['workers'][wid] = worker
    if action:
        a = actions(plan(data))[action]
        a['status'] = 'working'
        worker.update(goal=a['goal'], acceptance=list(a['acceptance']))
    else:
        worker.update(goal='Try to prove the recommendation wrong; judge its likelihood and explain why.',
                      acceptance=['Independent evidence and a likelihood score from 0 to 100'])
    with artifacts.directory(project.dir, folder.parts, create=True):
        pass
    prompt = (f'You are Worker {wid}, hired by {coordinator}, in {project.dir}. Your responsibility is this assignment; Paxton and Fox coordinate the project.\n'
              f'Goal: {worker["goal"]}\nCriteria: {json.dumps(worker["acceptance"])}\nBrief:\n{brief}\n'
              f'Write the result to {project.dir.resolve() / artifact}. Preserve previous rounds. '
              'For code, name the commit in the report.\n'
              'Then run agentop relay worker report --summary TEXT' + (' --likely 0-100' if not action else '') +
              '. Use --blocked if you cannot proceed. Wait for feedback after reporting; do not stop yourself.')
    prompt += launch_notes(data, worker)
    return worker, prompt


def launch_notes(data, worker):
    """What a Worker must be told about its checkout and policy, at each fresh conversation."""
    notes = ''
    if tree := data.get('worktrees', {}).get(worker.get('worktree')):
        notes += (f'\nYour session starts in the Git worktree {tree["path"]}, on branch {tree["branch"]} from commit '
                  f'{tree["base"]} of {tree["repo"]}. Commit the work for this action on that branch.')
    if worker.get('no_subagents'):
        notes += '\nThe owner chose to run this action without subagents, so your CLI was started with them turned off.'
    return notes


def hire(project, data, coordinator, brief, selection, *, action=None, question=None, **launch):
    worker, prompt = new_worker(project, data, coordinator, brief, selection, action=action, question=question, **launch)
    wid = worker['id']
    pid = worker['plan']
    scope = {'worker': wid, 'round': 1, 'plan': pid}
    if question:
        q = data['questions'][question]
        worker['recommendation_revision'] = recommendation_revision(q)
        scope.update(question=question, plan=pid, question_revision=question_revision(q),
                     recommendation_revision=recommendation_revision(q))
    queue(data, worker['session'], prompt, **scope)
    event(data, f'{coordinator}.hire', worker=wid, action=action, plan=pid)
    record_basis(data, worker, selection.get('basis'))
    return {'worker': wid, 'session': worker['session'], 'artifact': worker['artifact'],
            'selection': recommend.answer(selection)}


def record_basis(data, worker, basis):
    """Keep why this Worker's provider was taken, and what each provider's quota surface showed."""
    if not basis:
        return
    recommend.with_budget(basis, data, worker['plan'], worker.get('action'))
    worker['selection_basis'] = basis
    for tool, found in basis['providers'].items():
        event(data, 'provider.quota-observed', worker=worker['id'], tool=tool,
              **{k: v for k, v in found.items() if k != 'history'})


def execute(project, data, action, brief, selection, launch=None, resolved=None):
    """`resolved` is the worktree request already checked outside the state lock, if it still matches."""
    if action not in eligible(data):
        raise relay.Conflict(f'{action} cannot start: inspect status, dependencies, questions and run controls')
    policy = launch_policy(data, action, launch)
    checkout = None
    if policy['worktree']:
        request = [policy['worktree'], policy['base']]
        checkout = resolved if resolved and resolved['request'] == request else worktrees.resolve(project, data, *request)
    result = hire(project, data, 'fox', brief, selection, action=action, no_subagents=policy['no_subagents'],
                  checkout=checkout)
    worker = data['workers'][result['worker']]
    if worker.get('worktree'):
        result['worktree'] = data['worktrees'][worker['worktree']]
    return result


def question_revision(q):
    return q.get('revision', 1)


def recommendation_revision(q):
    return q.get('recommendation_revision', 1)


def current_score(q):
    return q.get('score_revision', 1) == recommendation_revision(q)


def answer_revision(q):
    return q.get('answer_revision', len(q.get('answers', [])))


def cancelled(q):
    return q.get('cancelled_at') is not None or bool(q.get('superseded'))


def question_for(data, qid):
    q = data['questions'].get(qid)
    if not q or cancelled(q) or q.get('plan') != data['current_plan']:
        raise relay.Conflict(f'No current question {qid}')
    return q


def cancel_question(data, q, reason, *, replacement=None, historical=False):
    qid = q['id']
    if q.get('score') is not None:
        q['cancelled_score'] = {'score': q['score'], 'recommendation_revision': q.get('score_revision', 1)}
    q.update(cancelled_at=time.time(), cancellation_reason=reason, score=None,
             revision=question_revision(q) + 1)
    if not historical or not q.get('answer'):
        q['superseded'] = True
    if replacement:
        q['replaced_by'] = replacement
    end_consults(data, reason, lambda w: w['question'] == qid)
    revoke_allowance(data, q)
    for message in list(data['messages'].values()):
        if message.get('question') != qid or message.get('correction_for'):
            continue
        supersede_message(data, message, reason)
        if message['state'] in ('sent', 'sending', 'uncertain') and message.get('submission') != 'prepared':
            target = message['target']
            if target in relay.ROLE_NAMES:
                queue(data, target,
                      f'{qid} ({q["plan"]}, {q.get("action") or "plan decision"}) was cancelled: {reason}. '
                      f'Disregard Relay message {message["id"]} and review the current decision.',
                      correction_for=message['id'], cancelled_question=qid, cancellation_revision=q['revision'])
            else:
                # The coordinator owns corrections for its Workers, including ones already stopped.
                worker = data['workers'].get(message.get('worker'))
                if worker:
                    queue(data, worker['coordinator'],
                          f'{qid} ({q["plan"]}, {q.get("action") or "plan decision"}) was cancelled: {reason}. '
                          f'Review {worker["id"]} and disregard instructions from Relay message {message["id"]}.',
                          correction_for=message['id'], cancelled_question=qid, cancellation_revision=q['revision'])
    event(data, 'question.cancelled', question=qid, plan=q['plan'], revision=q['revision'],
          reason=reason, replaced_by=replacement)


def revoke_allowance(data, q):
    if q.get('close_as'):
        return
    action = actions(data['plans'].get(q['plan'])).get(q.get('action'))
    if not action:
        return
    grants = action.get('allowance_grants')
    if grants is not None:
        grant = grants.get(q['id'])
        if grant:
            grant['revoked_at'] = q['cancelled_at']
        elif q.get('answer') and action.get('legacy_allowance_floor'):
            action['legacy_allowance_revoked'] = action['legacy_allowance_floor']
            action['legacy_allowance_floor'] = 0
        action['allowance'] = max([action.get('legacy_allowance_floor', 0),
                                   *(g['limit'] for g in grants.values() if 'revoked_at' not in g)])
    elif q.get('answer') and action.get('allowance'):
        # Legacy grants lack provenance; preserve the old value in history and require a new decision.
        action['legacy_allowance_revoked'] = action['allowance']
        action['allowance'] = 0


def withdraw(data, qid, reason):
    if data['run_state'] == 'closed':
        raise relay.Conflict('The project is closed')
    q = question_for(data, qid)
    cancel_question(data, q, relay.text(reason, 'reason'))
    return q


def confirm(project, data, question, recommend, action=None, owner_only=False, *, supersedes=None, close_as=None,
            if_revision=None, obsolete_if=None):
    if not plan(data) or data['run_state'] in ('closed', 'closing'):
        raise relay.Conflict('No active plan for a question')
    review_questions(data)
    old = question_for(data, supersedes) if supersedes else None
    if old:
        if action is None:
            action = old.get('action')
        if action != old.get('action'):
            raise relay.Conflict('A replacement must apply to the same action')
        owner_only = owner_only or old['owner_only']
        if close_as is None:
            close_as = old.get('close_as')
    target = actions(plan(data)).get(action)
    if action and not target:
        raise relay.Conflict(f'No action {action}')
    if close_as is not None:
        if close_as not in TERMINAL_ACTIONS:
            raise ValueError('Closure outcome must be done or skipped')
        if (not target or target['status'] not in ('pending', 'working')
                or data['run_state'] not in ('running', 'paused')):
            raise relay.Conflict('Closure confirmation requires an unfinished action in the active plan')
    tokens = list(dict.fromkeys(if_revision or ()))
    check_revisions(data, tokens, action)
    predicate = parse_predicate(data, obsolete_if) if obsolete_if else None
    if predicate is None and old and old['plan'] == data['current_plan']:
        predicate = old.get('obsolete_if')
    if predicate and predicate_holds(data, predicate):
        raise relay.Conflict(f'{describe(predicate)} already holds, so there is nothing to ask. Run status and re-read the plan')
    qid = f'Q{len(data["questions"]) + 1}'
    q = {'id': qid, 'plan': data['current_plan'], 'action': action,
         'question': relay.text(question, 'question'), 'recommend': relay.text(recommend, 'recommendation'),
         'owner_only': owner_only, 'created_at': time.time(), 'score': None, 'answer': None, 'answers': [],
         'revision': 1, 'recommendation_revision': 1, 'answer_revision': 0}
    if close_as is not None:
        q['close_as'] = close_as
    q['snapshot'] = {'tokens': tokens} if tokens else {'missing': True}
    if predicate:
        q['obsolete_if'] = predicate
    if old:
        q['supersedes'] = supersedes
        cancel_question(data, old, f'Replaced by {qid}', replacement=qid)
    data['questions'][qid] = q
    closure = (f'\nScoped decision: close {action} as {close_as}. '
               f'To authorize, answer "approve {close_as}".' if close_as else '')
    queue(data, 'paxton', f'Fox asks {qid}: {question}\nRecommendation: {recommend}{closure}\nAsk the owner right away with a recommendation, then run paxton consult {qid} to check it.',
          plan=q['plan'], question=qid, question_open=True, question_revision=q['revision'])
    event(data, 'fox.confirm', question=qid, action=action, plan=q['plan'], supersedes=supersedes,
          **({'close_as': close_as} if close_as else {}))
    return q


def consult(project, data, qid, recommend, selection, owner_only=False, *, supersedes=None):
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    recommend = relay.text(recommend, 'recommendation')
    if supersedes:
        old = question_for(data, supersedes)
        if qid:
            q = question_for(data, qid)
            if (qid == supersedes or q.get('action') != old.get('action')
                    or q.get('close_as') != old.get('close_as') or q.get('answer') or q.get('supersedes')):
                raise relay.Conflict('Choose an unanswered replacement with the same scope, or omit Q to create one')
            owner_only = owner_only or old['owner_only']
            q['supersedes'] = supersedes
            cancel_question(data, old, f'Replaced by {qid}', replacement=qid)
        else:
            q = confirm(project, data, old['question'], recommend, old.get('action'), owner_only, supersedes=supersedes)
            qid = q['id']
    if qid:
        q = question_for(data, qid)
        if q.get('answer'):
            raise relay.Conflict('Use --supersedes to replace an answered question')
        end_consults(data, 'A new consult replaced this one', lambda w: w['question'] == qid)
        q.setdefault('recommendations', []).append({
            'revision': recommendation_revision(q), 'text': q['recommend'], 'score': q['score'],
        })
        q.update(recommend=recommend, score=None, recommendation_revision=recommendation_revision(q) + 1,
                 owner_only=q['owner_only'] or owner_only)
        event(data, 'paxton.recommendation', question=qid, plan=q['plan'],
              revision=q['recommendation_revision'], recommend=recommend)
    hired = hire(project, data, 'paxton', f'Check this recommendation independently: {recommend}', selection, question=qid)
    if supersedes:
        hired['question'] = qid
    return hired


def answer(project, data, qid, text, by, *, timeout=False):
    review_questions(data)
    q = question_for(data, qid)
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('The project is closing or closed')
    if by != 'owner':
        cfg = settings(project)
        if q.get('stale'):
            raise relay.Conflict(f'{qid} is stale: its plan snapshot changed. Refresh it with confirm --supersedes or withdraw it')
        if q['owner_only'] or q['score'] is None or q['score'] <= cfg['decision_score'] or not current_score(q):
            raise relay.Conflict('This recommendation must wait for the owner or a passing expert score')
        if time.time() < q['created_at'] + cfg['decision_timeout']:
            raise relay.Conflict('The owner still has time to answer')
        if text != q['recommend']:
            raise relay.Conflict('Only the checked recommendation may go ahead without the owner')
        if q.get('answered_by') == 'owner':
            raise relay.Conflict('The owner answer wins')
    revision = answer_revision(q) + 1
    q.update(answer=relay.text(text, 'answer'), answered_by='timeout' if timeout else by,
             answered_at=time.time(), answer_revision=revision)
    q['answers'].append({'text': text, 'by': q['answered_by'], 'at': q['answered_at'], 'revision': revision,
                         'recommendation_revision': recommendation_revision(q),
                         **({'stale': True} if q.get('stale') else {})})
    for message in data['messages'].values():
        if message.get('question') == qid and (message.get('question_open') or 'answer_at' in message):
            supersede_message(data, message, f'{qid} answer revision {revision}')
    end_consults(data, f'{qid} was answered', lambda w: w['question'] == qid)
    if q.get('action') and not q.get('close_as'):
        a = actions(data['plans'].get(q['plan'])).get(q['action'])
        limit = settings(project)['push_backs']
        if a and a['push_backs'] >= max(limit, a['allowance']):
            a.setdefault('legacy_allowance_floor', a['allowance'] if 'allowance_grants' not in a else 0)
            a['allowance'] = a['push_backs'] + limit
            a.setdefault('allowance_grants', {})[qid] = {'limit': a['allowance'], 'answer_revision': revision}
        elif a and qid in a.get('allowance_grants', {}):
            a['allowance_grants'][qid]['answer_revision'] = revision
    correction = f' This replaces answer revision {revision - 1}.' if revision > 1 else ''
    queue(data, 'fox', f'{qid} answered by {q["answered_by"]}: {text}.{correction} Run status and correct course, including any running Worker affected.',
          plan=q['plan'], question=qid, question_revision=question_revision(q), answer_revision=revision,
          answer_at=q['answered_at'])
    event(data, 'paxton.answer', question=qid, by=q['answered_by'], plan=q['plan'], revision=revision)
    forward_answer(data, q)
    return q


def report(project, data, session, summary, blocked=False, likely=None):
    worker = next((w for w in open_workers(data) if w['session'] == session), None)
    if worker is None:
        late_report(project, data, session, summary, blocked)
        raise relay.Conflict('Only an assigned open Worker may report')
    q = question_for(data, worker['question']) if worker.get('question') else None
    if q and (q.get('answer') or worker.get('recommendation_revision', 1) != recommendation_revision(q)):
        raise relay.Conflict('This recommendation is no longer current')
    current = worker['rounds'][-1]
    if current.get('reported_at'):
        raise relay.Conflict('This round already has a report; wait for feedback')
    if undelivered := take_instructions(data, worker, 'report-reply'):
        raise Undelivered('The report was not accepted: Fox sent instructions you had not received. Act on them, '
                          'update the result and report again.\n' + instruction_text(undelivered))
    if worker['coordinator'] == 'paxton' and not blocked and (type(likely) is not int or not 0 <= likely <= 100):
        raise ValueError('An expert report needs --likely 0-100')
    summary = relay.text(summary, 'summary')
    if worker.get('artifact_layout') == 1:
        try:
            path, digest = artifacts.snapshot(project.dir, worker['artifact'], len(worker['rounds']))
        except FileNotFoundError:
            if not blocked:
                raise relay.Conflict(f'Write the result file first: {worker["artifact"]}') from None
        else:
            current.update(artifact=path, sha256=digest)
    else:
        legacy_snapshot(project, worker, current, blocked)
    current.update(summary=summary, blocked=blocked, likely=likely, reported_at=time.time())
    acknowledge_instructions(data, worker)
    tree = data.get('worktrees', {}).get(worker.get('worktree'), {})
    missing = (f' Its commits are not yet in branch {tree["branch"]}: {tree["export_error"]}'
               if tree.get('export_error') else '')
    queue(data, worker['coordinator'], f'{worker["id"]} reported for {worker.get("action") or worker.get("question") or "consultation"}. Run agentop relay status {worker.get("action") or worker.get("question") or worker["id"]} --json and judge the evidence.{missing}', worker=worker['id'], round=len(worker['rounds']),
          **({'question': q['id'], 'plan': q['plan'], 'question_revision': question_revision(q),
              'recommendation_revision': recommendation_revision(q)} if q else {}))
    event(data, 'worker.report', worker=worker['id'], round=len(worker['rounds']), likely=likely, blocked=blocked)
    if worker['coordinator'] == 'paxton':
        worker.update(status='failed' if blocked else 'accepted', closed_at=time.time(),
                      **({'note': summary} if blocked else {'checked': 'Expert recommendation received'}))
        if q:
            q.update(score=None if blocked else likely, score_revision=recommendation_revision(q))
        settle(project, data)
    return {'worker': worker['id'], 'round': len(worker['rounds'])}


def late_report(project, data, session, summary, blocked):
    """Keep what a replaced attempt still reports, apart from the current attempt's report. Always raises for one."""
    old = next((w for w in data['workers'].values() if w['session'] == session and w.get('replaced_by')), None)
    if old is None:
        return
    kept = old.setdefault('late_reports', [])
    record = {'at': time.time(), 'round': len(old['rounds']), 'summary': relay.text(summary, 'summary'), 'blocked': blocked}
    try:
        record['artifact'], record['sha256'] = artifacts.snapshot(
            project.dir, old['artifact'], f'{len(old["rounds"])}_late{len(kept) + 1}')
    except (OSError, ValueError):
        pass
    kept.append(record)
    event(data, 'worker.late-report', worker=old['id'], action=old['action'], plan=old['plan'],
          replaced_by=old['replaced_by'], summary=record['summary'], artifact=record.get('artifact'))
    queue(data, old['coordinator'], f'Late report from {old["id"]}, which {old["replaced_by"]} replaced: '
          f'{record["summary"]} Result: {record.get("artifact") or "none"}. It is not the report of {old["replaced_by"]} '
          f'and closes nothing. {old["id"]} may still be running: check with `agentop relay fox inspect {old["id"]}`.')
    raise LateReport(f'{old["id"]} was replaced by {old["replaced_by"]}, so this was kept as a late report and is not '
                     'the current one. Stop working on this assignment')


def legacy_snapshot(project, worker, current, blocked):
    source = result_path(project, worker['artifact'])
    if not blocked and not source.is_file():
        raise relay.Conflict(f'Write the result file first: {worker["artifact"]}')
    if source.is_file():
        target = source.with_name(f'{source.stem}_round{len(worker["rounds"])}{source.suffix}')
        # results/ is Worker-writable: a planted link must not redirect this write.
        if target.is_symlink():
            raise relay.Conflict('This round snapshot path is a link. Inspect and remove it')
        if target.exists() and target.read_bytes() != source.read_bytes():
            raise relay.Conflict('This round snapshot already exists with different content')
        if not target.exists():
            with target.open('xb') as copy:
                copy.write(source.read_bytes())
        current.update(artifact=str(target.relative_to(project.dir.resolve())), sha256=hashlib.sha256(target.read_bytes()).hexdigest())


def result_path(project, path):
    base = project.dir.resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or '.project' in target.relative_to(base).parts:
        raise relay.Conflict('Results must stay inside the project and outside .project')
    return target


def live(worker):
    """Whether this attempt has a turn which can still receive an instruction."""
    return (worker['status'] == 'open' and not worker['rounds'][-1].get('reported_at')
            and worker.get('launch') not in ENDED_LAUNCHES)


def instructions(data, wid, number=None):
    return [m for m in data['messages'].values() if m.get('kind') == 'instruction' and m['worker'] == wid
            and (number is None or m['round'] == number)]


def instruct(data, worker, text, source, **scope):
    """An immutable instruction for the attempt's current round."""
    mid = queue(data, worker['session'], text, kind='instruction', source=source, worker=worker['id'],
                round=len(worker['rounds']), plan=worker['plan'], action=worker.get('action'), **scope)
    return mid


def take_instructions(data, worker, via):
    """Hand every instruction not yet submitted to the attempt over `via`. Nothing already submitted is resent."""
    found = [m for m in instructions(data, worker['id'], len(worker['rounds']))
             if m.get('disposition') == 'active' and m['state'] in ('held', 'queued')
             and m.get('submission') in ('pending', 'not_submitted')]
    for m in found:
        m.update(state='sent', submission='submitted', sent_at=time.time(), via=via)
        event(data, 'message.submitted', effect=m['id'], worker=worker['id'], source=via)
    return found


def instruction_text(messages):
    return '\n'.join(f'[instruction {m["id"]}] {m["text"]}' for m in messages)


def acknowledge_instructions(data, worker):
    """A report accepted after an instruction was handed over is the evidence that the attempt received it."""
    for m in instructions(data, worker['id'], len(worker['rounds'])):
        # One replaced by a later revision was still received.
        if m.get('via') and m.get('submission') in ('submitted', 'attempted'):
            receipt = {'kind': 'report-after-delivery', 'worker': worker['id'], 'round': len(worker['rounds']),
                       'via': m['via']}
            m.update(state='sent', submission='acknowledged', receipt=receipt)
            event(data, 'message.acknowledged', effect=m['id'], receipt=receipt)


def steer(project, data, action, text, *, worker=None, plan_id=None):
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('During close, sign off or give up; do not steer')
    if plan_id and plan_id != data['current_plan']:
        raise relay.Conflict(f'{plan_id} is not the running plan {data["current_plan"]}')
    w = worker_for(data, action)
    if worker and worker != w['id']:
        raise relay.Conflict(f'{worker} is not the current attempt for {action}; it is {w["id"]}')
    if not live(w):
        raise relay.Conflict(f'{w["id"]} has no running turn. After a report use push-back or continue --checkpoint; '
                             'after an exit, give it up')
    mid = instruct(data, w, relay.text(text, 'text'), 'fox-steer')
    event(data, 'worker.steered', worker=w['id'], action=action, plan=w['plan'], round=len(w['rounds']), effect=mid)
    return {'worker': w['id'], 'round': len(w['rounds']), 'instruction': mid,
            'delivery': 'typed when the session is idle'}


def forwardable(data, q, worker):
    return (q['plan'] == worker['plan'] and q.get('action') == worker.get('action') and not q.get('close_as')
            and q.get('answered_by') == 'owner' and not cancelled(q))


def delivered_revisions(data, q, worker):
    return [m['answer_revision'] for m in instructions(data, worker['id'])
            if m.get('question') == q['id'] and m['state'] == 'sent']


def forward_decision(data, q, worker):
    revision = answer_revision(q)
    earlier = delivered_revisions(data, q, worker)
    if old := data['workers'].get(worker.get('replaces')):
        # The handoff carried these.
        earlier += [d['answer_revision'] for d in old['rounds'][-1]['sealed']['decisions']
                    if d['question'] == q['id'] and d['answer_revision'] < revision]
    correction = f' This replaces answer revision {max(earlier)}, which you received.' if earlier else ''
    text = (f'The owner decided {q["id"]} (answer revision {revision}) about {q["action"]}. Question: {q["question"]} '
            f'Answer: {q["answer"]}.{correction} Follow it.')
    mid = instruct(data, worker, text, 'owner-answer', question=q['id'], question_revision=question_revision(q),
                   answer_revision=revision, answer_at=q['answered_at'])
    event(data, 'decision.forwarded', question=q['id'], plan=q['plan'], action=q['action'], worker=worker['id'],
          round=len(worker['rounds']), answer_revision=revision, effect=mid)


def forward_answer(data, q):
    if q['plan'] != data['current_plan']:
        return
    for w in open_workers(data, 'fox'):
        if not forwardable(data, q, w):
            continue
        if live(w):
            forward_decision(data, q, w)
        else:
            event(data, 'decision.held', question=q['id'], plan=q['plan'], action=q['action'], worker=w['id'],
                  answer_revision=answer_revision(q))


def undelivered_decisions(data, worker):
    """Owner answers given during this attempt whose latest revision it has not been handed."""
    return [q for q in data['questions'].values() if forwardable(data, q, worker)
            and q['answered_at'] >= worker.get('opened_at', 0)
            and answer_revision(q) not in delivered_revisions(data, q, worker)]


def open_round(data, w, message):
    """Start the next round of the same attempt with `message`, typed into its session."""
    w['rounds'].append({'round': len(w['rounds']) + 1, 'sent_at': time.time()})
    queue(data, w['session'], message, worker=w['id'], round=len(w['rounds']), plan=w['plan'])
    for q in undelivered_decisions(data, w):
        forward_decision(data, q, w)


def charge_push_back(data, action, limit):
    a = actions(plan(data))[action]
    a['push_backs'] += 1
    if a['push_backs'] == max(limit, a['allowance']):
        event(data, 'fox.push-back-limit', action=action, plan=data['current_plan'])


def push_back(project, data, action, text, kind, *, fresh=False, evidence=None):
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('During close, sign off or give up; do not push back')
    w = worker_for(data, action)
    r = w['rounds'][-1]
    # Only a replacement's first round is launched from its stored handoff.
    if fresh and w.get('replaces') and len(w['rounds']) == 1 and not r.get('reported_at'):
        return retry_launch(project, data, action)
    if not r.get('reported_at'):
        raise relay.Conflict('No report is waiting for review')
    a = actions(plan(data))[action]
    limit = settings(project)['push_backs']
    if a['push_backs'] >= max(limit, a['allowance']):
        raise relay.Conflict(f'{action} reached {limit} push-backs. Ask Paxton with fox confirm --action {action} whether continuing is worth it')
    text = relay.text(text, kind or 'gap or better')
    if fresh:
        return replace_worker(project, data, w, text, kind, limit, evidence)
    budget.admit(data, w)
    r.update(feedback=text, feedback_kind=kind)
    judged = len(w['rounds'])
    charge_push_back(data, action, limit)
    open_round(data, w, f'Fox pushes back ({kind}): {text}\nImprove the same assignment, update {w["artifact"]}, and report again.')
    event(data, 'fox.push-back', action=action, worker=w['id'], round=judged, feedback_kind=kind)
    return {'worker': w['id'], 'round': len(w['rounds'])}


def checkpoint(project, data, action, note=None):
    """Record progress on an attempt; after its report, continue it without charging a push-back."""
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('During close, sign off or give up; do not continue')
    w = worker_for(data, action)
    r = w['rounds'][-1]
    record = {'at': time.time(), 'note': relay.text(note, 'note') if note is not None else None}
    scope = {'worker': w['id'], 'action': action, 'plan': w['plan'], 'round': len(w['rounds'])}
    if not r.get('reported_at'):
        r.setdefault('checkpoints', []).append(record)
        event(data, 'worker.checkpointed', new_round=False, **scope)
        return {'worker': w['id'], 'round': len(w['rounds']), 'new_round': False,
                'next': 'Recorded only. Use steer to instruct the running turn.'}
    budget.admit(data, w)
    r.setdefault('checkpoints', []).append(record)
    r.update(feedback_kind='checkpoint', feedback=record['note'])
    message = ('Fox recorded a checkpoint and continues the same assignment; this is not a push-back.'
               + (f' Next: {record["note"]}' if record['note'] else '')
               + f'\nContinue, update {w["artifact"]}, and report again.')
    open_round(data, w, message)
    event(data, 'worker.checkpointed', new_round=True, **scope)
    return {'worker': w['id'], 'round': len(w['rounds']), 'new_round': True}


def seal_round(project, data, w, feedback, kind):
    r = w['rounds'][-1]
    if r.get('artifact'):
        path = result_path(project, r['artifact'])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != r['sha256']:
            raise relay.Conflict(f'The reviewed result {r["artifact"]} changed or is missing; it cannot be sealed. Inspect it')
    decisions = [{'question': q['id'], 'revision': question_revision(q), 'answer_revision': answer_revision(q),
                  'by': q['answered_by'], 'owner_only': q['owner_only'], 'question_text': q['question'],
                  'answer': q['answer']}
                 for q in data['questions'].values()
                 if q['plan'] == w['plan'] and q.get('action') == w['action'] and q.get('answer')
                 and not q.get('close_as') and not cancelled(q)]
    return {'at': time.time(), 'artifact': r.get('artifact'), 'sha256': r.get('sha256'), 'feedback': feedback,
            'feedback_kind': kind, 'decisions': decisions,
            'instructions': [m['id'] for m in instructions(data, w['id'])]}


def lineage_of(data, w):
    chain = [w]
    while chain[0].get('replaces'):
        chain.insert(0, data['workers'][chain[0]['replaces']])
    return chain


def handoff_text(data, chain):
    old = chain[-1]
    r = old['rounds'][-1]
    sealed = r['sealed']
    lines = [f'\nThis is a fresh replacement for {old["id"]}. You do not have its conversation; work from this handoff.',
             f'Its reviewed result is {sealed["artifact"]} (sha256 {sealed["sha256"]}).' if sealed['artifact']
             else 'It reported blocked without a result file.',
             f'Its report: {r["summary"]}', 'Deliverables already in the project stay; build on them.']
    return '\n'.join(lines + handoff_history(data, chain))


def handoff_history(data, chain):
    """What a fresh attempt must know of the earlier ones' rounds: feedback, instructions and decisions."""
    lines = []
    for past in chain:
        for item in past['rounds']:
            if item.get('feedback_kind') in ('gap', 'better'):
                lines.append(f'Push-back on {past["id"]} round {item["round"]} ({item["feedback_kind"]}): {item["feedback"]}')
            elif item.get('feedback_kind') == 'checkpoint' and item.get('feedback'):
                lines.append(f'Checkpoint on {past["id"]} round {item["round"]}: {item["feedback"]}')
        lines.extend(f'Instruction to {past["id"]}: {m["text"]}' for m in instructions(data, past['id'])
                     if m['source'] == 'fox-steer')
    lines.extend(f'Decision {d["question"]} (answer revision {d["answer_revision"]}, by {d["by"]}): '
                 f'{d["question_text"]} Answer: {d["answer"]}' for d in chain[-1]['rounds'][-1]['sealed']['decisions'])
    return lines


def replacement_selection(project, data, old, evidence=None, avoid=None):
    """The provider which carries `old`'s work on: the same one, unless the policy excludes it now.

    An approval to use an excluded provider was for `old` alone. `avoid` is a tool at its limit, which is left too.
    """
    policy = providers.current(project, data)
    refused = providers.refusal(policy, old['tool'])
    if not refused and avoid != old['tool']:
        return {'tool': old['tool'], 'model': old['model'], 'why': f'fresh replacement of {old["id"]}'}
    if policy.problem:
        raise refused
    asked = recommend.asked(data, old)
    selection = choose(data, model=asked['model'], tier=asked['tier'], evidence=evidence, policy=policy,
                       no_subagents=old.get('no_subagents'), avoid=avoid)
    left = 'is excluded by the project policy' if refused else 'reached its usage limit'
    why = f'fresh replacement of {old["id"]}, whose {old["tool"]} {left}; '
    selection['why'] = why + selection['why']
    selection['basis']['choice']['sentence'] = why + selection['basis']['choice']['sentence']
    return selection


def replace_worker(project, data, old, feedback, kind, limit, evidence=None):
    """Seal the reviewed round, close its attempt and record one linked replacement to launch."""
    r = old['rounds'][-1]
    action = old['action']
    sealed = seal_round(project, data, old, feedback, kind)
    r.update(feedback=feedback, feedback_kind=kind, sealed=sealed)
    chain = lineage_of(data, old)
    selection = replacement_selection(project, data, old, evidence)
    lineage = {'replaces': old['id'], 'generation': len(chain) + 1}
    old.update(status='replaced', closed_at=time.time(), note='Replaced by a fresh attempt')
    worker, prompt = new_worker(project, data, 'fox', old['brief'], selection, action=action, lineage=lineage,
                                no_subagents=old.get('no_subagents', False), inherit=old.get('worktree'))
    record_basis(data, worker, selection.get('basis'))
    old['replaced_by'] = worker['id']
    worker['replacement'] = {'state': 'pending', 'of': old['id'], 'requested_at': time.time(),
                             'prompt': prompt + handoff_text(data, chain)}
    for m in instructions(data, old['id']):
        if m['state'] not in ('sent', 'dropped'):
            supersede_message(data, m, f'{old["id"]} was replaced by {worker["id"]}')
    charge_push_back(data, action, limit)
    event(data, 'fox.push-back', action=action, worker=old['id'], round=len(old['rounds']), feedback_kind=kind, fresh=True)
    event(data, 'worker.replaced', action=action, plan=old['plan'], worker=old['id'], replacement=worker['id'])
    return {'worker': worker['id'], 'replaces': old['id'], 'round': 1, 'artifact': worker['artifact'],
            'replacement': 'pending: it launches once the old attempt has stopped'}


def attempt_stopped(data, w):
    return bool(w.get('stopped'))


def advance_replacements(data):
    """Launch each pending replacement whose old attempt is confirmed stopped."""
    if data['run_state'] in ('closing', 'closed'):
        return
    for w in open_workers(data, 'fox'):
        pending = w.get('replacement', {})
        if pending.get('state') != 'pending' or not attempt_stopped(data, data['workers'][pending['of']]):
            continue
        pending.update(state='launched', launched_at=time.time())
        w['launch'] = 'queued'
        w['rounds'][-1]['sent_at'] = time.time()
        queue(data, w['session'], pending['prompt'], worker=w['id'], round=len(w['rounds']), plan=w['plan'])
        # Delivery follows insertion order: the assignment goes ahead of what arrived while it waited.
        for m in instructions(data, w['id']):
            data['messages'][m['id']] = data['messages'].pop(m['id'])
        event(data, 'worker.replacement-launched', worker=w['id'], replaces=pending['of'], action=w['action'])


def retry_command(w):
    """The command which retries this attempt's launch, or None where there is none."""
    return f'agentop relay fox relaunch {w["action"]}' if w.get('action') and w['coordinator'] == 'fox' else None


def launch_view(w):
    """A launch which did not start, as status shows it: how certain, why, the evidence, and the retry."""
    failure = w.get('launch_failure')
    if not isinstance(failure, dict):
        # Saved before launches kept their reason and evidence.
        failure = {'reason': 'unknown', 'confirmed': w.get('launch') == 'denied', 'message': w.get('error'),
                   'why': 'Recorded without evidence. A relaunch checks the session first.', 'evidence': {}}
    evidence = failure.get('evidence') or {}
    return {'launch': w.get('launch'), 'certain': bool(failure.get('confirmed')), 'reason': failure.get('reason'),
            'message': failure.get('message'), 'why': failure.get('why'), 'retry': retry_command(w),
            **{k: evidence[k] for k in ('stage', 'seconds', 'running', 'slow', 'exit_status', 'remedies', 'screen')
               if evidence.get(k) not in (None, [], {})}}


def retryable(data, w):
    """Why this attempt's launch cannot be retried now, or None when it can. Automatic replacement can ask it too."""
    if data['run_state'] == 'paused':
        return 'Relay is paused: resume before retrying a launch'
    if data['run_state'] != 'running':
        return 'During close, give up; do not retry a launch'
    if w['status'] != 'open' or w['rounds'][-1].get('reported_at'):
        return f'{w["id"]} has a report or is closed. Review it instead'
    if w.get('replacement', {}).get('state') == 'pending':
        return f'{w["id"]} is already pending: it launches once {w["replaces"]} has stopped'
    if 'stopping' in ((w.get('operator_stop') or {}).get('outcome'), (w.get('budget_stop') or {}).get('outcome')):
        return f'{w["id"]} is being stopped'
    state = w.get('launch')
    if state in ('queued', 'starting', 'replacement-pending'):
        return f'{w["id"]} is already launching'
    if state not in RETRYABLE_LAUNCHES:
        return f'{w["id"]} has no report and did not fail to start. Wait, steer it, or give it up'
    return None


def retry_launch(project, data, action, settled=None):
    """Launch an attempt which did not start again: same Worker, brief, worktree and lineage, no push-back.

    `settled(project, w)` ends what is left of the earlier launch, raising Conflict while it could still start,
    and returns 'adopted' when its tool has appeared after all.
    """
    if settled is None:
        from .delivery import launch_settled as settled
    w = worker_for(data, action)
    if why := retryable(data, w):
        raise relay.Conflict(why)
    providers.require_worker(project, data, w)
    budget.admit(data, w)
    previous = w.get('launch')
    if settled(project, w) == 'adopted':
        from . import delivery

        delivery.adopt_late(project, data, w)
        if w.get('launch') == 'started':
            return {'worker': w['id'], 'action': action, 'launch': 'started', 'adopted': True}
        raise relay.Conflict(f'{w["session"]} runs, but not as {w["id"]}; inspect it')
    w.setdefault('launch_attempts', []).append({'at': time.time(), 'launch': previous,
                                                'failure': w.pop('launch_failure', None)})
    w.pop('error', None)
    w['stopped'] = False
    if w.get('replaces'):
        for m in data['messages'].values():
            if m.get('worker') == w['id'] and m['target'] == w['session'] and m.get('kind') != 'instruction':
                supersede_message(data, m, f'{w["id"]} is launched again')
        w['launch'] = 'replacement-pending'
        w['replacement'].update(state='pending')
        event(data, 'worker.replacement-retried', worker=w['id'], replaces=w['replaces'], action=w['action'])
        return {'worker': w['id'], 'replaces': w['replaces'], 'round': len(w['rounds']), 'replacement': 'pending'}
    for m in list(data['messages'].values()):
        # An assignment typed into the earlier launch's shell reached no agent: the new launch gets it again.
        if (m.get('worker') == w['id'] and m['target'] == w['session'] and m.get('kind') != 'instruction'
                and m.get('disposition') == 'active' and m['state'] != 'queued'):
            supersede_message(data, m, f'{w["id"]} is launched again')
            queue(data, m['target'], m['text'], **{k: m[k] for k in _SCOPE if k in m})
    w['launch'] = 'queued'
    event(data, 'worker.launch-retried', worker=w['id'], action=action, attempt=len(w['launch_attempts']) + 1,
          previous=previous)
    return {'worker': w['id'], 'action': action, 'launch': 'queued', 'attempt': len(w['launch_attempts']) + 1}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def revisions(data):
    """Tokens for the facts a question can rest on: the plan's shape, each action and what is ready."""
    current = plan(data)
    if not current:
        return {'plan': None, 'eligibility': None, 'actions': {}}
    pid = current['id']
    refs = actions(current)
    attempts = {w.get('action'): w['id'] for w in open_workers(data, 'fox') if w['plan'] == pid}
    ready = [aid for aid, a in refs.items()
             if a['status'] == 'pending' and all(refs[d]['status'] == 'done' for d in a['depends_on'])]
    found = {aid: f'action:{pid}/{aid}:' + digest([a['title'], a['goal'], a['acceptance'], a['depends_on'], a['status'],
                                                   [refs[d]['status'] for d in a['depends_on']], attempts.get(aid)])
             for aid, a in refs.items()}
    return {'plan': f'plan:{pid}:' + digest([plan_revision(current), sorted(refs), data.get('queued_plan')]),
            'eligibility': f'eligibility:{pid}:' + digest([data['run_state'], data.get('queued_plan'), sorted(ready)]),
            'actions': found}


def current_token(tokens, token):
    kind, _, rest = token.partition(':')
    if kind == 'action':
        return tokens['actions'].get(rest.partition(':')[0].partition('/')[2])
    return tokens.get(kind) if kind in ('plan', 'eligibility') else None


def check_revisions(data, given, action):
    tokens = revisions(data)
    for token in given:
        current = current_token(tokens, token)
        if token.startswith('action:') and action and token.partition('/')[2].partition(':')[0] != action:
            raise relay.Conflict(f'{token} is not the revision of {action}')
        if current != token:
            raise relay.Conflict(f'Stale revision {token}; the current one is {current or "absent"}. '
                                 'Run status, reconsider the question, then ask again')


def parse_predicate(data, value):
    match = PREDICATE.fullmatch(value.strip())
    ids = [v.strip() for v in match[2].split(',')] if match else []
    if not ids or not all(re.fullmatch(r'M[1-9][0-9]*A[1-9][0-9]*', v) for v in ids):
        raise ValueError('--obsolete-if accepts actions_exist(plan=P1, ids=[M1A2,M1A3])')
    if match[1] != data['current_plan']:
        raise relay.Conflict(f'The predicate must name the running plan {data["current_plan"]}')
    return {'kind': 'actions_exist', 'plan': match[1], 'ids': ids}


def describe(predicate):
    return f'{predicate["kind"]}(plan={predicate["plan"]}, ids=[{",".join(predicate["ids"])}])'


def predicate_holds(data, predicate):
    # An unknown kind proves nothing.
    return (predicate.get('kind') == 'actions_exist' and predicate['plan'] == data['current_plan']
            and set(predicate['ids']) <= actions(plan(data)).keys())


def review_questions(data):
    """Retire unanswered questions their own typed condition disproves; flag those whose snapshot moved.

    Question and recommendation text are never read.
    """
    if data['run_state'] == 'closed':
        return
    tokens = None
    for q in list(data['questions'].values()):
        if q.get('answer') or cancelled(q) or q.get('plan') != data['current_plan']:
            continue
        predicate = q.get('obsolete_if')
        if predicate and predicate_holds(data, predicate):
            q['obsolete'] = {'at': time.time(), 'predicate': predicate,
                             'plan_revision': plan_revision(plan(data))}
            cancel_question(data, q, f'Obsolete: {describe(predicate)} holds')
            event(data, 'question.obsolete', question=q['id'], plan=q['plan'], predicate=predicate,
                  plan_revision=q['obsolete']['plan_revision'])
            queue(data, 'fox', f'{q["id"]} is obsolete because {describe(predicate)} holds. It needs no answer. '
                  'Run status and continue.', plan=q['plan'])
            continue
        snapshot = q.get('snapshot', {}).get('tokens')
        if not snapshot or q.get('stale'):
            continue
        tokens = tokens or revisions(data)
        changed = [t for t in snapshot if current_token(tokens, t) != t]
        if changed:
            q['stale'] = {'at': time.time(), 'changed': changed}
            event(data, 'question.stale', question=q['id'], plan=q['plan'], changed=changed)
            queue(data, 'fox', f'{q["id"]} is stale: what it was asked about changed. Run status, then refresh it with '
                  f'fox confirm --supersedes {q["id"]} --if-revision TOKEN, or ask Paxton to withdraw it.',
                  plan=q['plan'], question=q['id'], question_revision=question_revision(q))


def request_clear(data):
    fox = data['roles'].get('fox', {})
    sid = fox.get('session')
    data['clear_requested'] = {'id': uuid.uuid4().hex, 'at': time.time(), 'session': sid,
                               'generation': fox.get('generation', sid)}


def _settle_fox(project, data):
    settle(project, data)
    if not open_workers(data, 'fox') and data['run_state'] != 'closed' and not data.get('clear_requested'):
        request_clear(data)


def _fox_result(data, action):
    return {'action': action, 'open_workers': len(open_workers(data, 'fox')),
            'next': 'End your turn now; the after-turn helper will continue from durable records.' if data.get('clear_requested') else 'Judge reports and execute eligible actions.'}


def _accept_worker(data, worker, evidence, reason, actor_session):
    fact = event(data, 'worker.accepted', plan=worker['plan'], action=worker['action'], worker=worker['id'],
                 reason=reason, evidence=evidence, actor='fox', actor_session=actor_session, authorization=None)
    worker.update(status='accepted', closed_at=fact['at'], checked=evidence, acceptance_decision=fact)


def _close_action(data, action, outcome, evidence, actor_session, *, worker=None, question=None):
    fact = event(data, 'action.closed', plan=data['current_plan'], action=action['id'], outcome=outcome,
                 reason='signoff' if worker else 'authorized', evidence=evidence, actor='fox',
                 actor_session=actor_session, worker=worker, authorization=question['id'] if question else None,
                 answer_revision=answer_revision(question) if question else None)
    action.update(status=outcome, closure=fact)
    return fact


def accept_worker(project, data, wid, checked, *, actor_session=None):
    worker = data['workers'].get(wid)
    if not worker or worker['coordinator'] != 'fox':
        raise relay.Conflict(f'No Fox Worker {wid}')
    checked = relay.text(checked, 'checked')
    action = worker['action']
    decision = worker.get('acceptance_decision', {})
    if decision.get('reason') == 'accepted-partial' and decision['evidence'] == checked:
        return {**_fox_result(data, action), 'worker': wid, 'acceptance': decision, 'replayed': True}
    target = actions(plan(data)).get(action)
    if (data['run_state'] not in ('running', 'paused') or worker['plan'] != data['current_plan']
            or worker['status'] != 'open' or not target or target['status'] != 'working'):
        raise relay.Conflict(f'{wid} is not an open Worker for a working action in the active plan')
    if not worker['rounds'][-1].get('reported_at'):
        raise relay.Conflict('Accepting a Worker requires a report and your checks')
    _accept_worker(data, worker, checked, 'accepted-partial', actor_session)
    target['status'] = 'pending'
    metrics.capture_new(data, action)
    _settle_fox(project, data)
    return {**_fox_result(data, action), 'worker': wid, 'acceptance': worker['acceptance_decision']}


def close_action(project, data, aid, outcome, evidence, authorization, *, actor_session=None):
    if outcome not in TERMINAL_ACTIONS:
        raise ValueError('Closure outcome must be done or skipped')
    evidence = relay.text(evidence, 'evidence')
    refs = actions(plan(data))
    action = refs.get(aid)
    if not action:
        raise relay.Conflict(f'No current action {aid}')
    q = question_for(data, authorization)
    if (q.get('action') != aid or q.get('close_as') != outcome
            or q.get('answer') != f'approve {outcome}' or q.get('answered_by') not in ('owner', 'paxton', 'timeout')):
        raise relay.Conflict(f'{authorization} must explicitly authorize closing {aid} as {outcome}')
    closure = action.get('closure', {})
    if (closure.get('authorization') == authorization and closure['outcome'] == outcome
            and closure['evidence'] == evidence):
        return {**_fox_result(data, aid), 'closure': closure, 'replayed': True}
    if data['run_state'] not in ('running', 'paused'):
        raise relay.Conflict('Action closure requires an active plan')
    if any(w['plan'] == data['current_plan'] and w.get('action') == aid for w in open_workers(data, 'fox')):
        raise relay.Conflict(f'{aid} has an open Worker')
    if action['status'] != 'pending':
        raise relay.Conflict(f'{aid} is {action["status"]}; only a pending action can be closed')
    if outcome == 'done' and any(refs[dep]['status'] != 'done' for dep in action['depends_on']):
        raise relay.Conflict(f'{aid} cannot close as done while prerequisites are unmet')
    if q.get('stale') and q['answered_by'] != 'owner':
        raise relay.Conflict(f'{authorization} is stale. Request the closure again')
    fact = _close_action(data, action, outcome, evidence, actor_session, question=q)
    metrics.capture_new(data, aid)
    _settle_fox(project, data)
    return {**_fox_result(data, aid), 'closure': fact}


def finish(project, data, action, text, signoff, *, actor_session=None):
    w = worker_for(data, action)
    if signoff and not w['rounds'][-1].get('reported_at'):
        raise relay.Conflict('Signoff needs a report and your checks against every criterion')
    text = relay.text(text, 'checked' if signoff else 'learned')
    unseen = [q['id'] for q in undelivered_decisions(data, w)]
    target = actions(plan(data))[action]
    if signoff:
        _accept_worker(data, w, text, 'signoff', actor_session)
        _close_action(data, target, 'done', text, actor_session, worker=w['id'])
    else:
        w.update(status='failed', closed_at=time.time(), note=text)
        target['status'] = 'pending'
    metrics.capture_new(data, action)
    event(data, 'fox.signoff' if signoff else 'fox.give-up', action=action, worker=w['id'], evidence=text,
          **({'undelivered_decisions': unseen} if unseen else {}))
    _settle_fox(project, data)
    return {**_fox_result(data, action), **({'undelivered_decisions': unseen} if unseen else {})}


def control(project, data, kind, reason=None):
    if data['run_state'] == 'closed':
        raise relay.Conflict('This project is closed')
    if kind == 'pause':
        if data['run_state'] != 'running':
            raise relay.Conflict('Only a running plan can pause')
        data['run_state'] = 'paused'
    elif kind == 'resume':
        if data['run_state'] not in ('paused', 'idle') or not plan(data):
            raise relay.Conflict('There is no paused plan to resume')
        data['run_state'] = 'running'
    else:
        data['close_reason'] = relay.text(reason, 'reason')
        data['run_state'] = 'closing'
        data['queued_plan'] = None
    event(data, f'paxton.{kind}', reason=reason)
    if kind != 'pause':
        queue(data, 'fox', f'Paxton requested {kind}. Read status; respect the run controls.')
    settle(project, data)
    return {'run_state': data['run_state']}


_BRIEF_DROPS = ('brief', 'rounds', 'launch_identity', 'process_mark', 'goal', 'acceptance', 'checked', 'selection', 'replacement',
                'health_notice')
_ANSWERED_KEEPS = ('id', 'plan', 'action', 'owner_only', 'score', 'answer', 'answered_by', 'answered_at',
                   'close_as', 'answer_revision')


def _brief_worker(worker):
    """Summarize a finished Worker while retaining retry notes and the latest report."""
    rounds = worker.get('rounds') or []
    last = rounds[-1] if rounds else {}
    return {**{k: v for k, v in worker.items() if k not in _BRIEF_DROPS}, 'rounds_count': len(rounds),
            'last_summary': last.get('summary'), 'last_artifact': last.get('artifact')}


def current_role(project, data, here):
    return next((r for r, entry in data['roles'].items()
                 if here and here[:2] == (entry.get('session'), project.name)), None)


def overview(project, data, here=None, identity=None, history=False):
    from . import recovery

    role = current_role(project, data, here)
    current = data.get('current_plan')
    refs = actions(plan(data))
    unfinished = {i for i, a in refs.items() if a['status'] not in TERMINAL_ACTIONS}
    all_workers = list(data['workers'].values())
    all_questions = list(data['questions'].values())
    if history:
        workers, questions = all_workers, all_questions
    else:
        active_questions = [q for q in all_questions if not cancelled(q)]
        open_questions = {q['id'] for q in active_questions if not q.get('answer')}
        workers = [w if w['status'] == 'open' else _brief_worker(w) for w in all_workers
                   if w['status'] == 'open' or (current and w.get('plan') == current and w.get('action') in unfinished)
                   or w.get('question') in open_questions]
        questions = [q if not q.get('answer') else {k: q.get(k) for k in _ANSWERED_KEEPS}
                     for q in active_questions if not q.get('answer') or (current and q.get('plan') == current)]
    result = {'project': project.name, 'folder': str(project.dir), 'current_role': role,
              'roles': {r: {**project.settings[r], **data['roles'].get(r, {}), 'effective_model': project.settings[r].get('model') or 'Configured default'} for r in relay.ROLE_NAMES},
              'decision_clock': {'runs_during_pause': True, 'runs_during_plan_drain': True,
                                 'owner_only_exempt': True, 'infers_owner_availability': False},
              'provider_policy': providers.view(project, data),
              'run_state': data['run_state'], 'settings': settings(project), 'plan': plan(data), 'queued_plan': data.get('queued_plan'),
              'open_workers': len(open_workers(data, 'fox')), 'open_consultations': len(open_workers(data, 'paxton')), 'tasks': workers, 'decisions': questions,
              'waiting_reports': [w['id'] for w in open_workers(data) if w['rounds'][-1].get('reported_at')],
              'launch_failures': {w['id']: launch_view(w) for w in open_workers(data)
                                  if w.get('launch') in RETRYABLE_LAUNCHES},
              'eligible': eligible(data), 'history_only': False,
              'worktrees': [t for t in data.get('worktrees', {}).values() if history or t['state'] != 'removed'],
              'scripts': [s for s in data.get('scripts', {}).values() if history or s['plan'] == current][-20:],
              'live_output': {w['id']: f'agentop relay worker tail {w["id"]} --project {project.name}'
                              for w in open_workers(data)}}
    if queued := data.get('queued_plan'):
        result['queued'] = data['plans'][queued]
    result['blocked_by_skipped'] = {
        aid: blocked for aid in refs if aid in unfinished
        if (blocked := [dep for dep in refs[aid]['depends_on'] if refs[dep]['status'] == 'skipped'])
    }
    if history:
        result['action_closures'] = [e for e in data['events'] if e['kind'] == 'action.closed']
    else:
        result['history_omitted'] = {'tasks': len(all_workers) - len(workers), 'decisions': len(all_questions) - len(questions),
                                     'see': 'status ID for one record in full; status --history for every plan'}
    if identity:
        found = actions(plan(data)).get(identity) or data['questions'].get(identity) or data['workers'].get(identity) or data['messages'].get(identity) or data.get('scripts', {}).get(identity)
        if not found:
            raise relay.Conflict(f'No current action, question, Worker or delivery effect {identity}')
        result['record'] = found
        # Action IDs repeat across plans.
        result['workers'] = [w for w in all_workers
                             if (w.get('action') == identity and w.get('plan') == current)
                             or w.get('question') == identity or w['id'] == identity]
    result['revisions'] = revisions(data)
    result['instructions'] = [m for w in workers if w['status'] == 'open' or history
                              for m in instructions(data, w['id'])]
    result['usage'] = meter.report(data)
    result['recovery'] = recovery.view(project, data)
    result['lineage'] = lineage_report(data, history)
    result['budgets'] = budget.report(data)
    track = track_reference(project, data)
    result['next_direction_track'] = track
    result['next_direction_track_pinned'] = bool(data.get('next_direction_track'))
    result['discussion'] = {
        'current': f'track/{current[1:]}/{DISCUSSION}' if current else None,
        'next_direction': f'{track}/{DISCUSSION}'}
    result['next'] = ('End this turn; the helper will continue Fox.' if data.get('clear_requested') else
                      f'Review {result["waiting_reports"]}; execute eligible actions {result["eligible"]}; pursue unresolved questions.')
    return result


def lineage_report(data, history):
    """Replaced attempts with their totals: push-backs, and usage overall and per round."""
    found = []
    for w in data['workers'].values():
        if not w.get('replaces') or w.get('replaced_by') or not (history or w['plan'] == data['current_plan']):
            continue
        chain = lineage_of(data, w)
        ids = [v['id'] for v in chain]
        rows = [r for r in meter.rows(data) if r['assignment'] and r['assignment']['attempt'] in ids]
        found.append({'plan': w['plan'], 'action': w['action'], 'attempts': ids,
                      'push_backs': actions(data['plans'][w['plan']])[w['action']]['push_backs'],
                      'usage': meter.summarize(rows),
                      'rounds': [{'attempt': v['id'], 'round': r['round'], **meter.summarize(
                          [x for x in rows if x['assignment']['attempt'] == v['id'] and x['assignment']['round'] == r['round']])}
                          for v in chain for r in v['rounds']]})
    return found


def _direction(pid, direction):
    return f'# {pid}\n\n## Direction\n\n{direction}\n'


def _plan_document(pid, milestones):
    lines = [f'# {pid} plan\n']
    for m in milestones:
        lines.append(f'\n## {m["id"]}: {m["title"]}\n')
        for a in m['actions']:
            lines.append(f'\n### {a["id"]}: {a["title"]} [{a["status"]}]\n\n{a["goal"]}\n')
            lines.extend(f'- {c}\n' for c in a['acceptance'])
    return ''.join(lines)


def _executions(pid, entries):
    return '\n\n'.join(f'## {heading}\n\n```json\n{json.dumps(quotes.record(record), indent=2)}\n```' for heading, record in entries)


def render(project, data, memory=None):
    """Write each plan's documents. With `memory`, only those whose inputs or file changed since it saw them."""
    workers = {}
    for w in data['workers'].values():
        workers.setdefault(w['plan'], []).append(w)
    memory = {} if memory is None else memory
    for pid, p in data['plans'].items():
        folder = project.dir / 'track' / pid[1:]
        folder.mkdir(parents=True, exist_ok=True)
        role_instructions.discussion(folder)
        entries = [[f'{w["id"]} {w["action"]}', w] for w in workers.get(pid, ())]
        entries.extend([f'{a["id"]} closed as {a["status"]}', a['closure']]
                       for a in actions(p).values() if a.get('closure', {}).get('authorization'))
        for name, inputs, build in (('DIRECTION.md', p['direction'], _direction),
                                    ('PLAN.md', p['milestones'], _plan_document),
                                    ('EXECUTIONS.md', entries, _executions)):
            path = folder / name
            seen = memory.get(path)
            if seen and seen[1] and seen[0] == inputs and seen[1] == telemetry.file_stamp(path):
                continue
            stamp = write_text(path, build(pid, inputs))
            memory[path] = snapshot.copy(inputs), stamp


def write_text(path, text):
    """Replace a generated document whole, as the Progress Viewer reads it without the lock. Returns its stamp."""
    stamp = telemetry.file_stamp(path)
    if stamp and path.read_text() == text:
        return stamp
    # A linked document stays a link.
    target = Path(os.path.realpath(path))
    # Not mkstemp, which would make the document private whatever the umask.
    tmp = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        with tmp.open('x') as stream:
            stream.write(text)
        if target.exists():
            tmp.chmod(target.stat().st_mode & 0o7777)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return telemetry.file_stamp(path)
