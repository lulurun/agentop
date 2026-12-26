"""The rules of plans: what one may hold, how it may change, what can start, and when it is complete or replaced."""

from __future__ import annotations

import re
import time
import uuid
from graphlib import CycleError, TopologicalSorter

from . import budget, errors, meter, questions, records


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
            records.text(value[key], f'launch.{key}')
    return dict(value)


def launch_policy(data, aid, override=None):
    """What an execute of `aid` uses: plan defaults, then the action's, then the command. A default only tightens."""
    current = records.plan(data) or {}
    action = records.actions(records.plan(data)).get(aid, {})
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
    direction = records.text(document.get('direction'), 'direction')
    milestones, refs, keys = [], {}, {}
    titles = set()
    for i, raw in enumerate(document['milestones'], 1):
        mid = f'M{i}'
        milestone = {'id': mid, 'title': records.text(raw.get('title'), 'milestone title'), 'actions': []}
        for j, item in enumerate(records.items(raw.get('actions'), 'actions'), 1):
            aid = f'{mid}A{j}'
            title = records.text(item.get('title'), 'title')
            if title in titles:
                raise ValueError(f'Duplicate action title: {title}')
            titles.add(title)
            acceptance = [records.text(v, 'criterion') for v in records.items(item.get('acceptance'), 'acceptance')]
            deps = item.get('depends_on', [])
            if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
                raise ValueError('depends_on must be action references')
            action = {'id': aid, 'title': title, 'goal': records.text(item.get('goal'), 'goal'),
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


def settle(project, data):
    if records.open_workers(data, 'fox'):
        return
    if data['run_state'] == 'closing':
        data['run_state'] = 'closed'
        data.pop('clear_requested', None)
        records.end_consults(data, 'The project closed')
        for mid, message in data['messages'].items():
            if message['state'] not in ('sent', 'dropped'):
                message.setdefault('id', mid)
                records.supersede_message(data, message, 'The project closed')
        records.event(data, 'closed')
        return
    paused = data['run_state'] == 'paused'
    current = records.plan(data)
    if (current and data['run_state'] in ('running', 'paused')
            and all(a['status'] in records.TERMINAL_ACTIONS for a in records.actions(current).values())):
        data['run_state'] = 'complete'
        records.queue(data, 'paxton', f'{current["id"]} is complete. Read status, judge the whole against the direction, append missing work or tell the owner it is done.', plan=current['id'])
        records.event(data, 'plan.complete', plan=current['id'])
    if data.get('queued_plan'):
        pid = data.pop('queued_plan')
        data['queued_plan'] = None
        data.update(current_plan=pid, run_state='paused' if paused else 'running')
        for q in data['questions'].values():
            if q.get('plan') != pid and not records.cancelled(q):
                questions.cancel_question(data, q, f'{pid} replaced the plan', historical=True)
        records.queue(data, 'fox', f'Paxton approved {pid}. Read FOX_SKILL.md completely, run agentop relay status --json, and execute eligible actions.', plan=pid)
        started = records.event(data, 'plan.start', plan=pid)['at']
        for role, entry in data['roles'].items():
            existing = data.get('usage_v1', {}).get('epochs', {}).get(entry.get('session'))
            if existing:
                meter.anchor(data, existing['session'], existing['tool'], role, pid, at=started)


def editable_plan(data, pid=None):
    """The plan an append or edit applies to: the current one, or `pid` naming it or the queued one."""
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('The project is closing or closed')
    current, queued = data.get('current_plan'), data.get('queued_plan')
    if pid is None:
        if queued:
            raise errors.Conflict(f'{queued} is queued to replace {current}. Add --plan {queued} to change the queued plan')
        pid = current
    if pid not in data['plans']:
        raise errors.Conflict(f'No plan {pid}' if pid else 'There is no current plan')
    if queued and pid == current:
        raise errors.Conflict(f'{pid} is draining and {queued} replaces it. Use --plan {queued}')
    if pid not in (current, queued):
        raise errors.Conflict(f'{pid} is history. Choose the current or queued plan')
    return data['plans'][pid]


def dependencies(data, target, aid, references):
    refs = records.actions(target)
    found = list(dict.fromkeys(records.text(r, 'dependency') for r in references))
    for ref in found:
        if ref == aid:
            raise ValueError(f'{aid} cannot depend on itself')
        if ref not in refs:
            others = [pid for pid, p in data['plans'].items() if ref in records.actions(p)]
            hint = f'; it belongs to {", ".join(others)} and dependencies cannot cross plans' if others else ''
            raise ValueError(f'Unknown dependency {ref} in {target["id"]}{hint}')
    return found


def next_action_id(data, target, milestone):
    used = [*records.actions(target), *(e.get('action') for e in data['events'] if e.get('plan') == target['id'])]
    numbers = [int(m[1]) for a in used if a and (m := re.fullmatch(rf'{milestone["id"]}A([0-9]+)', a))]
    return f'{milestone["id"]}A{max(numbers, default=0) + 1}'


def title_taken(target, title, aid=None):
    if any(a['title'] == title and a['id'] != aid for a in records.actions(target).values()):
        raise errors.Conflict('An action with that title already exists')


def record_plan_change(data, target, kind, aid, actor_session, verb, **fields):
    target['revision'] = records.plan_revision(target) + 1
    records.event(data, kind, plan=target['id'], action=aid, revision=target['revision'], actor='paxton',
          actor_session=actor_session, **fields)
    # A queued plan's messages would be dropped as stale; its adoption message covers the change.
    if target['id'] == data['current_plan']:
        records.queue(data, 'fox', f'Paxton {verb} {aid}. Run agentop relay status and pursue eligible work.', plan=target['id'])


def append(project, data, milestone, title, goal, acceptance, after=(), *, plan_id=None, actor_session=None):
    target = editable_plan(data, plan_id)
    title = records.text(title, 'title')
    title_taken(target, title)
    group = next((m for m in target['milestones'] if m['id'] == milestone), None)
    if not group:
        raise errors.Conflict(f'No milestone {milestone} in {target["id"]}')
    aid = next_action_id(data, target, group)
    action = {'id': aid, 'title': title, 'goal': records.text(goal, 'goal'),
              'acceptance': [records.text(v, 'criterion') for v in acceptance],
              'depends_on': dependencies(data, target, aid, after),
              'status': 'pending', 'push_backs': 0, 'allowance': 0}
    check_acyclic({**records.actions(target), aid: action})
    group['actions'].append(action)
    if target['id'] == data['current_plan'] and data['run_state'] == 'complete':
        data['run_state'] = 'running'
    record_plan_change(data, target, 'action.appended', aid, actor_session, 'appended', previous=None,
                       changes={k: action[k] for k in ('title', 'goal', 'acceptance', 'depends_on')})
    questions.review_questions(data)
    return {'plan': target['id'], 'action': aid, 'revision': target['revision']}


def edit(project, data, aid, *, title=None, goal=None, acceptance=None, after=None, plan_id=None,
         actor_session=None):
    """Change a pending action; `after` replaces its dependencies and None leaves a field unchanged."""
    target = editable_plan(data, plan_id)
    refs = records.actions(target)
    action = refs.get(aid)
    if not action:
        raise errors.Conflict(f'No action {aid} in {target["id"]}')
    if any(w['plan'] == target['id'] and w.get('action') == aid for w in records.open_workers(data, 'fox')):
        raise errors.Conflict(f'{aid} has an open Worker; only a pending action can be edited')
    if action['status'] != 'pending':
        raise errors.Conflict(f'{aid} is {action["status"]}; only a pending action can be edited')
    if title is None and goal is None and acceptance is None and after is None:
        raise ValueError('Give --title, --goal, --accept, --after or --clear-after')
    changes = {}
    if title is not None:
        changes['title'] = records.text(title, 'title')
        title_taken(target, changes['title'], aid)
    if goal is not None:
        changes['goal'] = records.text(goal, 'goal')
    if acceptance is not None:
        changes['acceptance'] = [records.text(v, 'criterion') for v in records.items(acceptance, 'acceptance')]
    if after is not None:
        changes['depends_on'] = dependencies(data, target, aid, after)
    changes = {k: v for k, v in changes.items() if v != action[k]}
    if not changes:
        return {'plan': target['id'], 'action': aid, 'revision': records.plan_revision(target), 'unchanged': True}
    check_acyclic({**refs, aid: {**action, **changes}})
    previous = {k: action[k] for k in changes}
    action.update(changes)
    if changes.keys() - {'depends_on'}:
        # An approval to close covered the old wording.
        for q in list(data['questions'].values()):
            if q.get('plan') == target['id'] and q.get('action') == aid and q.get('close_as') and not records.cancelled(q):
                questions.cancel_question(data, q, f'{aid} was edited', historical=True)
    record_plan_change(data, target, 'action.edited', aid, actor_session, 'edited', previous=previous, changes=changes)
    questions.review_questions(data)
    return {'plan': target['id'], 'action': aid, 'revision': target['revision']}


def eligible(data):
    current = records.plan(data)
    if data['run_state'] != 'running' or data.get('queued_plan') or not current:
        return []
    refs = records.actions(current)
    held = {q.get('action') for q in data['questions'].values()
            if q.get('plan') == current['id'] and not q.get('answer') and not records.cancelled(q)}
    return [aid for aid, a in refs.items() if a['status'] == 'pending' and aid not in held
            and all(refs[d]['status'] == 'done' for d in a['depends_on'])]


def request_clear(data):
    fox = data['roles'].get('fox', {})
    sid = fox.get('session')
    data['clear_requested'] = {'id': uuid.uuid4().hex, 'at': time.time(), 'session': sid,
                               'generation': fox.get('generation', sid)}


def control(project, data, kind, reason=None):
    if data['run_state'] == 'closed':
        raise errors.Conflict('This project is closed')
    if kind == 'pause':
        if data['run_state'] != 'running':
            raise errors.Conflict('Only a running plan can pause')
        data['run_state'] = 'paused'
    elif kind == 'resume':
        if data['run_state'] not in ('paused', 'idle') or not records.plan(data):
            raise errors.Conflict('There is no paused plan to resume')
        data['run_state'] = 'running'
    else:
        data['close_reason'] = records.text(reason, 'reason')
        data['run_state'] = 'closing'
        data['queued_plan'] = None
    records.event(data, f'paxton.{kind}', reason=reason)
    if kind != 'pause':
        records.queue(data, 'fox', f'Paxton requested {kind}. Read status; respect the run controls.')
    settle(project, data)
    return {'run_state': data['run_state']}
