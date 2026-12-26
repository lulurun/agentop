"""Budget configuration, admission and stop-after-observation over the metered usage of Worker sessions."""

import time

from . import errors, meter, worker_launch

MODES = ('observation-only', 'stop-after-observation', 'strict')
OBSERVE = MODES[0]
CONTROL = MODES[1]


class AdmissionDenied(errors.Conflict):
    """An admission rejection with a durable audit record."""

    def __init__(self, plan, action, reason):
        super().__init__(reason)
        self.plan, self.action = plan, action


def config(value):
    if not isinstance(value, dict) or set(value) - {'mode', 'limit'}:
        raise ValueError('Budget requires limit and accepts mode')
    limit, mode = value.get('limit'), value.get('mode', CONTROL)
    if type(limit) is not int or limit < 1 or mode not in MODES:
        raise ValueError('Budget needs a positive token limit and a valid mode')
    return {'limit': limit, 'mode': mode}


def scope_key(plan, action=None):
    return f'{plan}/{action}' if action else plan


def revision(data, pid, aid, value):
    p = data['plans'].get(pid)
    if not p or pid not in (data.get('current_plan'), data.get('queued_plan')):
        raise errors.Conflict('Choose the current or queued plan for a budget revision')
    if aid and not find_action(p, aid):
        raise errors.Conflict(f'{aid} is not in {pid}')
    parsed = config(value) if value else None
    key = scope_key(pid, aid)
    history = data.setdefault('budget_revisions', {}).setdefault(key, [])
    item = {'revision': len(history) + 1, 'at': time.time(), 'budget': parsed}
    history.append(item)
    meter.event(data, 'budget.revised', plan=pid, action=aid, **item)
    return {'scope': key, **item}


def find_action(plan, aid):
    return next((a for m in plan.get('milestones', []) for a in m['actions'] if a['id'] == aid), {})


def scopes(data, pid, aid):
    plan = data['plans'].get(pid, {})
    revisions = data.get('budget_revisions', {})
    for key, obj in [(pid, plan), (scope_key(pid, aid), find_action(plan, aid))] if aid else [(pid, plan)]:
        history = revisions.get(key, [])
        value = history[-1]['budget'] if history else obj.get('budget')
        if value:
            yield key, {'limit': value['limit'], 'mode': value.get('mode', CONTROL)}


def coverage(data, pid, aid=None):
    ledger = data.get('usage_v1', {})
    rows = []
    for row in meter.rows(data):
        a = row['assignment']
        if a and a['plan'] == pid and (aid is None or a['action'] == aid):
            rows.append(row)
    measured = sum(r['tokens']['noncached'] for r in rows if r['tokens']['noncached'] is not None)
    unknown = sum(r['tokens']['noncached'] is None for r in rows)
    sessions = [e for e in ledger.get('epochs', {}).values()
                if (aid is None or e['action'] == aid) and any(p['plan'] == pid for p in e['plans'])]
    all_sources = ledger.get('coverage', {})
    observed_rows = {r['assignment']['session'] for r in rows}
    for e in sessions:
        threads = set(e['threads'])
        profile = e.get('thread_scopes', {})
        sources = [s for s in all_sources.values()
                   if s.get('thread') in threads and s.get('account_scope') == profile.get(s['thread'])]
        matching = [s for s in all_sources.values() if s.get('account_scope') in profile.values()]
        children = meter.descendants(matching, threads)
        incomplete = any(s.get('thread') in children and s['status'] != 'observed' for s in matching)
        if (incomplete or e['session'] not in observed_rows or not sources
              or any(s['status'] != 'observed' for s in sources)
              or all_sources.get(e['session'], {}).get('status') == 'local_profile_changed'):
            unknown += 1
    return measured, unknown


def exhausted(data, pid, aid):
    """The first enforcing scope over `pid`/`aid` whose observed usage reached its limit, as a crossing."""
    for key, policy in scopes(data, pid, aid):
        if policy['mode'] != CONTROL:
            continue
        used, unknown = coverage(data, pid, aid if '/' in key else None)
        if used >= policy['limit']:
            return {'scope': key, 'observed': used, 'unknown': unknown, 'limit': policy['limit'],
                    'overshoot_lower_bound': used - policy['limit']}
    return None


def admit(data, w):
    """Refuse a new Worker round in a scope whose observed usage is already at its limit."""
    pid, aid = w['plan'], w.get('action')
    for _, policy in scopes(data, pid, aid):
        if policy['mode'] == 'strict':
            raise AdmissionDenied(pid, aid, 'Strict budgets need provider request bounds, which no supported CLI '
                                  'offers. Use stop-after-observation or observation-only.')
    if crossing := exhausted(data, pid, aid):
        raise AdmissionDenied(pid, aid, f'{crossing["scope"]} is exhausted: {crossing["observed"]} of '
                              f'{crossing["limit"]} noncached tokens observed. Inspect metrics or revise the budget.')


def stoppable(data):
    return [w for w in data['workers'].values()
            if w['status'] == 'open' and not w.get('budget_stop') and not w.get('stopped')]


def deciding_sessions(data):
    """Sessions, ended ones included, whose usage can count in a scope that would stop a Worker now."""
    enforced = {(w['plan'], w.get('action') if '/' in key else None) for w in stoppable(data)
                for key, policy in scopes(data, w['plan'], w.get('action')) if policy['mode'] == CONTROL}
    if not enforced:
        return set()
    # Coordinators and consultations have no action of their own, but a message can assign their usage to one.
    epochs = data.get('usage_v1', {}).get('epochs', {})
    found = {sid for sid, e in epochs.items()
             if any((p['plan'], action) in enforced for p in e['plans'] for action in (None, e['action']))
             or (e['action'] is None and any(p['plan'] == pid for p in e['plans'] for pid, _ in enforced))}
    plans = {pid for pid, _ in enforced}
    return found | {m['session'] for m in data['messages'].values() if m.get('plan') in plans
                    and epochs.get(m.get('session'), {}).get('action', '') is None}


def to_stop(data):
    """Open Workers in an exhausted stop-after-observation scope which have not been stopped for it yet."""
    found = []
    for w in stoppable(data):
        if crossing := exhausted(data, w['plan'], w.get('action')):
            found.append((w, crossing))
    return found


def record_stop(data, w, crossing, outcome):
    stop = {**crossing, 'requested_at': time.time(), 'outcome': outcome, 'round': len(w['rounds'])}
    w['budget_stop'] = stop
    if outcome in ('terminated', 'not-running', 'not-started'):
        worker_launch.stop(w, 'budget')
    meter.event(data, 'budget.exhausted', worker=w['id'], plan=w['plan'], action=w.get('action'),
                reason=f'{crossing["scope"]} exhausted', crossing=crossing)
    meter.event(data, 'worker.stopped', worker=w['id'], reason='budget', **stop)


def report(data):
    result = []
    for pid, plan in data['plans'].items():
        keys = [None, *(a['id'] for m in plan['milestones'] for a in m['actions'])]
        for aid in keys:
            key = scope_key(pid, aid)
            selected = dict(scopes(data, pid, aid)).get(key)
            if not selected:
                continue
            measured, unknown = coverage(data, pid, aid)
            result.append({'plan': pid, 'action': aid, **selected, 'measured': measured, 'unknown': unknown})
    return {'scopes': result, 'revisions': data.get('budget_revisions', {}),
            'capabilities': capabilities()}


def capabilities():
    """Enforcement is a stop of the Worker's session once the service observes the limit reached."""
    return {'interactive': CONTROL, 'strict': 'refused'}
