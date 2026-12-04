"""Draft validation and revision adoption under the Relay project lock."""

from __future__ import annotations

import re
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter

from agentop.plugins.projects import pursuit, track

from . import relay


def generation(revision: str) -> int:
    return int(revision.split('R')[0][1:])


def actions(plan: dict | None) -> dict:
    return {a['id']: a for m in (plan or {}).get('milestones', ()) for a in m['actions']}


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ValueError(f"Expected fields {', '.join(required)} (optional: {', '.join(optional)})")
    return value


def normalize(document, base, history, *, new_direction=False):
    _fields(document, ('schema_version', 'direction', 'milestones'))
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        raise ValueError('schema_version must be 1')
    known = {m['id']: m for m in (base or {}).get('milestones', ())}
    previous = [m for plan in history for m in plan['milestones']]
    counters = {}
    for m in previous:
        counters[m['id']] = max(counters.get(m['id'], 0), *(int(a['id'].split('A')[1]) for a in m['actions']))
    next_m = max((int(m['id'][1:]) for m in previous), default=0)
    milestones, keys, seen = [], {}, set()

    def identity(raw, existing, generated):
        old = raw.get('id')
        if old is not None and (not isinstance(old, str) or old not in existing):
            raise ValueError(f'Unknown existing ID {old!r}')
        ref = generated if old is None or new_direction else old
        key = raw.get('key')
        if key is not None:
            if not isinstance(key, str) or not re.fullmatch(r'[\w-]+', key) or re.fullmatch(r'M\d+(A\d+)?', key) or key in keys:
                raise ValueError(f'Invalid or duplicate draft key {key!r}')
            keys[key] = ref
        if ref in seen or (new_direction and old is not None and old in keys):
            raise ValueError(f'Duplicate ID {old or ref}')
        if new_direction and old is not None:
            keys[old] = ref
        seen.add(ref)
        return ref

    for raw in relay._items(document['milestones'], 'milestones'):
        _fields(raw, ('title', 'actions'), ('id', 'key'))
        next_m += 1
        mid = identity(raw, known, f'M{next_m}')
        if raw.get('id') and not new_direction:
            next_m -= 1
        allowed = {a['id'] for a in known.get(raw.get('id'), {}).get('actions', ())}
        count = counters.get(mid, 0)
        entries = []
        for item in relay._items(raw['actions'], 'actions'):
            _fields(item, ('title', 'goal', 'acceptance'), ('id', 'key', 'depends_on', 'attempt_budget', 'exit_criterion'))
            count += 1
            aid = identity(item, allowed, f'{mid}A{count}')
            if item.get('id') and not new_direction:
                count -= 1
            action = {'id': aid, 'title': relay.text(item['title'], 'action title'),
                      'goal': relay.text(item['goal'], 'goal'),
                      'acceptance': [relay.text(x, 'criterion') for x in relay._items(item['acceptance'], 'acceptance')]}
            deps = item.get('depends_on', [])
            if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps):
                raise ValueError('depends_on must be a list of action references')
            if deps:
                action['depends_on'] = deps
            if 'attempt_budget' in item or 'exit_criterion' in item:
                budget = item.get('attempt_budget')
                if type(budget) is not int or budget < 1:
                    raise ValueError('attempt_budget must be a positive integer')
                action.update(attempt_budget=budget, exit_criterion=relay.text(item.get('exit_criterion'), 'exit criterion'))
            entries.append(action)
        milestones.append({'id': mid, 'title': relay.text(raw['title'], 'milestone title'), 'actions': entries})
    plan = {'schema_version': 1, 'direction': relay.text(document['direction'], 'direction'), 'milestones': milestones}
    all_actions = actions(plan)
    for action in all_actions.values():
        if 'depends_on' in action:
            deps = list(dict.fromkeys(keys.get(dep, dep) for dep in action['depends_on']))
            if any(dep not in all_actions for dep in deps):
                raise ValueError(f"Unknown dependency of {action['id']}")
            action['depends_on'] = deps
    try:
        TopologicalSorter({aid: a.get('depends_on', []) for aid, a in all_actions.items()}).prepare()
    except CycleError as exc:
        raise ValueError(f'Dependency cycle: {exc.args[1]}') from None
    return plan, keys


def affected(old, new):
    before, after = actions(old), actions(new)
    changed = {key for key in before if before[key] != after.get(key)}
    while True:
        dependencies = {key for key, a in before.items() if changed.intersection(a.get('depends_on', ())) }
        if dependencies <= changed:
            return sorted(changed)
        changed |= dependencies


def publish(data, document, expect, change, approval, stop):
    if data['run_state'] in ('closing', 'closed'):
        raise relay.Conflict('This run is closing or closed')
    current = data['approved_revision']
    if (current or 'none') != expect:
        raise relay.Conflict(f'Approved revision is {current or "none"}; save a draft against it')
    if data.get('queued_revision'):
        raise relay.Conflict(f"Reconcile queued revision {data['queued_revision']} before publishing again")
    if (current is None) != (change == 'initial'):
        raise relay.Conflict('Only the first publication uses initial')
    if stop and change not in ('revise', 'direction'):
        raise ValueError('--stop-affected needs revise or direction')
    old = data['plans'].get(current)
    n = generation(current) if current else data.get('initial_generation', 1)
    fresh = change == 'direction'
    history = [p for rev, p in data['plans'].items() if generation(rev) == n] if not fresh else []
    new, keys = normalize(document, old, history, new_direction=fresh)
    changed = list(actions(old)) if fresh else affected(old, new)
    if old and not fresh and new['direction'] != old['direction']:
        raise relay.Conflict('Changing the direction requires --change direction')
    if change == 'append':
        prior = old['milestones']
        incoming = new['milestones']
        if changed or len(incoming) < len(prior) or any(
            (m['id'], m['title'], m['actions']) != (k['id'], k['title'], k['actions'][:len(m['actions'])])
            for m, k in zip(prior, incoming)
        ) or len(actions(new)) == len(actions(old)):
            raise relay.Conflict('Append must preserve existing milestones and actions in order and add work')
    revision = f'P{n + fresh}R{1 if fresh else len(history) + 1}'
    new.update(revision=revision, approval=approval, change=change, affected_actions=changed, stop_affected=stop)
    data['plans'][revision] = new
    data.update(approved_revision=revision, queued_revision=revision)
    return {'published_revision': revision, 'affected_actions': changed, 'keys': keys, 'plan': new}


def adopt(project, data):
    rev = data.get('queued_revision')
    if not rev or data['run_state'] in ('closing', 'closed'):
        return
    plan = data['plans'][rev]
    open_tasks = pursuit.open_tasks(project)
    if any(t['action'] in plan['affected_actions'] for t in open_tasks):
        return
    n = generation(rev)
    if plan['stop_affected']:
        affected_tasks = {t['id'] for t in pursuit.load_tasks(project) if t['action'] in plan['affected_actions']
                          and t['direction'] == (n - 1 if plan['change'] == 'direction' else n)}
        if any(item['kind'] == 'stop' and item['task_id'] in affected_tasks and item['delivery_state'] != 'confirmed'
               for item in data['deliveries'].values()):
            return
    if 'projection' not in data:
        existing = track.load_plan(project, n) if track.plan_path(project, n).exists() else {'milestones': []}
        data['projection'] = _projection(existing, plan, n)
        relay.save(project, data)
    if track.generation(project) and track.generation(project) < n:
        old_n = track.generation(project)
        if old_n > data.get('migration', {}).get('legacy_generation', 0):
            track._finish_plan(project, old_n, track.load_plan(project, old_n), None, n)
    track.gen_dir(project, n).mkdir(parents=True, exist_ok=True)
    if not track.direction_path(project, n).exists():
        track._sole_write(track.direction_path(project, n), track._direction_file(n, plan['direction']))
    track.save_plan(project, data.pop('projection'), n)
    data.update(queued_revision=None, track_revision=rev)
    for decision in data['decisions'].values():
        if not decision.get('answer') and decision['revision'] != rev and (
            plan['change'] == 'direction' or decision['action'] in plan['affected_actions']
        ):
            decision['superseded'] = rev
    if data['run_state'] in ('running', 'paused', 'blocked'):
        data['executing_revision'] = rev
    if data['run_state'] == 'running' and not any(
            row['kind'] == 'instruction' and row.get('revision') == rev and row['delivery_state'] == 'queued'
            for row in data['deliveries'].values()):
        from . import recovery

        recovery.queue(data, f'{rev}:adopted', 'instruction', 'fox',
                       f'Revision {rev} is now executing. Review and pursue the eligible work.')
    relay.save(project, data)


def _projection(existing, incoming, n):
    old_m = {m['m']: m for m in existing['milestones']}
    milestones = []
    for milestone in incoming['milestones']:
        mid = int(milestone['id'][1:])
        old = old_m.pop(mid, {})
        old_a = {a['a']: a for a in old.get('actions', ())}
        rows = []
        reset = not old
        for action in milestone['actions']:
            aid = int(action['id'].split('A')[1])
            prior = deepcopy(old_a.pop(aid, {}))
            if not prior or action['id'] in incoming['affected_actions']:
                prior['status'] = 'planned'
                reset = True
            rows.append({'m': mid, 'a': aid, 'links': '', 'tail': '', 'notes': [], **prior,
                         'title': track._one_line(action['title'], 'Missing action title')})
        for row in old_a.values():
            rows.append({**row, 'status': 'dropped', 'tail': f"(retired in {incoming['revision']})"})
        milestones.append({'m': mid, 'body': [], **old, 'actions': rows,
                           'title': track._one_line(milestone['title'], 'Missing milestone title'),
                           'status': ('in progress' if any(a['status'] == 'in progress' for a in rows) else 'planned')
                           if reset else old['status']})
    for milestone in old_m.values():
        rows = [{**a, 'status': 'dropped', 'tail': f"(retired in {incoming['revision']})"} for a in milestone['actions']]
        milestones.append({**milestone, 'status': 'dropped', 'actions': rows})
    return {'head': existing.get('head', track._plan_file(n).splitlines()), 'milestones': milestones}
