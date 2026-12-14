"""Budget configuration and hierarchical admission under the Relay state lock."""

import os
import shutil
import signal
import sys
import time
import uuid

from . import meter, relay

MODES = ('observation-only', 'stop-after-observation', 'strict')
OBSERVE = MODES[0]
CONTROL = MODES[1]


class AdmissionDenied(relay.Conflict):
    """An admission rejection with a durable audit record."""

    def __init__(self, plan, action, reason):
        super().__init__(reason)
        self.plan, self.action = plan, action


def config(value):
    if not isinstance(value, dict) or not value or set(value) - {'mode', 'limit', 'reserve', 'stale_seconds'}:
        raise ValueError('Budget requires limit and accepts mode, reserve and stale_seconds')
    limit = value.get('limit')
    reserve = value.get('reserve', limit)
    seconds = value.get('stale_seconds', 30)
    mode = value.get('mode', CONTROL)
    if (type(limit) is not int or limit < 1 or type(reserve) is not int or not 1 <= reserve <= limit
            or type(seconds) is not int or not 1 <= seconds <= 300 or mode not in MODES):
        raise ValueError('Budget needs 0 < reserve <= limit, stale_seconds from 1 to 300, and a valid mode')
    return {'limit': limit, 'reserve': reserve, 'stale_seconds': seconds, 'mode': mode}


def scope_key(plan, action=None):
    return f'{plan}/{action}' if action else plan


def revision(data, pid, aid, value):
    p = data['plans'].get(pid)
    if not p or pid not in (data.get('current_plan'), data.get('queued_plan')):
        raise relay.Conflict('Choose the current or queued plan for a budget revision')
    if aid and not find_action(p, aid):
        raise relay.Conflict(f'{aid} is not in {pid}')
    parsed = config(value) if value else None
    if parsed and parsed['mode'] != OBSERVE and any(
            w['plan'] == pid and (aid is None or w.get('action') == aid)
            and not w.get('controlled') and w['status'] == 'open' for w in data['workers'].values()):
        raise relay.Conflict('Drain open interactive Workers before enabling enforcement in this scope')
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
            yield key, config(value)


def reservations(data):
    return data.setdefault('budget_reservations', {})


SUPERVISED = ('codex', 'claude')


def supports(tool):
    """Stop-after-observation: a supervised headless turn whose usage the supervisor reads while it runs."""
    if (tool not in SUPERVISED or sys.platform != 'linux' or not hasattr(os, 'pidfd_open')
            or not hasattr(signal, 'pidfd_send_signal') or not shutil.which(tool)):
        return False
    try:
        fd = os.pidfd_open(os.getpid())
        try:
            signal.pidfd_send_signal(fd, 0)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def coverage(data, pid, aid=None):
    ledger = data.get('usage_v1', {})
    rows = []
    for row in meter.effective_rows(data):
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
        if e.get('controlled'):
            unknown += int(incomplete)
        elif (incomplete or e['session'] not in observed_rows or not sources
              or any(s['status'] != 'observed' for s in sources)
              or all_sources.get(e['session'], {}).get('status') == 'local_profile_changed'):
            unknown += 1
    return measured, unknown


def round_spend(data, reservation):
    values = [r['tokens']['noncached'] for r in meter.effective_rows(data) if r['assignment']
              and (r['assignment']['attempt'], r['assignment']['round']) == (reservation['worker'], reservation['round'])]
    return sum(v for v in values if v is not None), sum(v is None for v in values)


def outstanding(data, key, *, exclude=None):
    total = 0
    for r in data.get('budget_reservations', {}).values():
        if r['id'] == exclude or r['state'] in ('settled', 'rejected') or key not in r['amounts']:
            continue
        spent, _ = round_spend(data, r)
        total += max(0, r['amounts'][key] - spent)
    return total


def reserve(data, w, round_number):
    pid, aid = w['plan'], w.get('action')
    amounts, freshness = {}, []
    for key, policy in scopes(data, pid, aid):
        mode = policy['mode']
        if mode == OBSERVE:
            continue
        if mode == 'strict':
            raise AdmissionDenied(pid, aid, 'Strict budgets require provider request bounds and child admission. '
                                  'Use stop-after-observation on controlled Linux Codex or Claude, or observation-only.')
        if not supports(w['tool']):
            raise AdmissionDenied(pid, aid, f'{w["tool"]} is observation-only here. '
                                  'Use controlled Linux Codex or Claude, or revise the budget to observation-only.')
        action_scope = aid if '/' in key else None
        used, unknown = coverage(data, pid, action_scope)
        if unknown or any((r['state'] == 'ambiguous' or (r['state'] == 'launching' and r.get('stop')))
                          and key in r['amounts']
                          for r in data.get('budget_reservations', {}).values()):
            raise AdmissionDenied(pid, aid, f'{key} usage coverage is unknown. Reconcile provider records before dispatch.')
        for previous in data.get('workers', {}).values():
            if (previous['plan'] == pid and (action_scope is None or previous.get('action') == action_scope)
                    and not previous.get('controlled') and previous.get('launch') != 'queued'):
                raise AdmissionDenied(pid, aid, f'{key} has uncontrolled Worker exposure. '
                                      'Use a new budgeted scope or observation-only.')
        if used + outstanding(data, key) + policy['reserve'] > policy['limit']:
            raise AdmissionDenied(pid, aid, f'{key} has insufficient unreserved noncached-token capacity. '
                                  'Inspect metrics or revise the budget.')
        amounts[key] = policy['reserve']
        freshness.append(policy['stale_seconds'])
    if not amounts:
        if any(r.get('reservation') in data.get('budget_reservations', {}) for r in w.get('rounds', [])):
            raise AdmissionDenied(pid, aid, 'The enforcing budget was revoked. Give up and dispatch a new attempt.')
        return None
    rid = uuid.uuid4().hex
    reservations(data)[rid] = {
        'id': rid, 'project': w.get('project'), 'plan': pid, 'action': aid, 'worker': w['id'], 'round': round_number,
        'created_at': time.time(), 'state': 'reserved', 'amounts': amounts, 'stale_seconds': min(freshness),
    }
    meter.event(data, 'budget.reserved', reservation=rid, worker=w['id'], plan=pid, action=aid,
                round=round_number, amounts=amounts)
    return rid


def rounds(data):
    """Every supervised Worker round: budgeted reservations and unbudgeted rounds."""
    return {**data.get('supervised', {}), **data.get('budget_reservations', {})}


def supervise(data, w, round_number):
    """Record an unbudgeted protected round; it holds no capacity."""
    rid = uuid.uuid4().hex
    data.setdefault('supervised', {})[rid] = {
        'id': rid, 'project': w.get('project'), 'plan': w['plan'], 'action': w.get('action'), 'worker': w['id'],
        'round': round_number,
        'created_at': time.time(), 'state': 'reserved', 'amounts': {}, 'stale_seconds': 60,
    }
    return rid


def violation(data, r, now):
    if not r['amounts']:
        return None, None
    pid, aid = r['plan'], r['action']
    current = {k: p for k, p in scopes(data, pid, aid) if p['mode'] == CONTROL}
    enforced = {k: p for k, p in scopes(data, pid, aid) if p['mode'] != OBSERVE}
    if current.keys() != enforced.keys() or current.keys() != r['amounts'].keys():
        return 'enforcing budget changed or revoked', None
    spent, unknown = round_spend(data, r)
    if unknown:
        return 'unknown request usage', None
    for key, p in reversed(tuple(current.items())):
        used, unknown = coverage(data, pid, aid if '/' in key else None)
        if unknown:
            return 'unknown scope usage', None
        if used >= p['limit']:
            return f'{key} exhausted', {'scope': key, 'observed': used, 'limit': p['limit']}
        limit = min(p['reserve'], r['amounts'][key])
        if spent >= limit:
            return f'{key} reservation exhausted', {'scope': key, 'observed': spent, 'limit': limit}
        if any(other['id'] != r['id'] and key in other['amounts']
               and (other['state'] == 'ambiguous' or (other['state'] == 'launching' and other.get('stop')))
               for other in data.get('budget_reservations', {}).values()):
            return f'{key} has unresolved interrupted usage', None
        if used + outstanding(data, key) > p['limit']:
            return f'{key} capacity revoked', None
    if r.get('started_at') and now - r.get('last_usage_at', r['started_at']) >= min(
            r['stale_seconds'], *(p['stale_seconds'] for p in current.values())):
        return 'stale usage while Worker running', None
    return None, None


def stop_request(data, r, reason, crossing):
    if 'stop' in r:
        return
    now = time.time()
    stop = {'reason': reason, 'requested_at': now, 'threshold_observed_at': now if crossing else None,
            'coverage_after_stop': 'unseen_possible', 'overshoot_lower_bound': None}
    if crossing:
        stop.update(crossing, overshoot_lower_bound=max(0, crossing['observed'] - crossing['limit']))
    r['stop'] = stop
    if r['amounts']:
        meter.event(data, 'budget.exhausted', reservation=r['id'], worker=r['worker'], reason=reason,
                    crossing=crossing)
    meter.event(data, 'worker.stop-requested', reservation=r['id'], worker=r['worker'], **stop)


def settle(data, r, *, complete, rejected=False, stopped=False):
    if r['state'] in ('settled', 'rejected'):
        return
    r['state'] = 'rejected' if rejected else 'settled' if complete else 'ambiguous'
    r['terminal_at'] = time.time()
    spent, unknown = round_spend(data, r)
    if stopped:
        stop_observed(data, r)
    if r['amounts']:
        meter.event(data, 'budget.settled', reservation=r['id'], state=r['state'], measured=spent,
                    unknown=unknown, remaining=outstanding_for(r, spent))


def _overshoot(data, r, stop):
    if stop.get('limit') is not None:
        scope = stop['scope']
        measured, _ = coverage(data, r['plan'], r['action'] if '/' in scope else None)
        if 'reservation exhausted' in stop['reason']:
            measured, _ = round_spend(data, r)
        stop['overshoot_lower_bound'] = max(stop['overshoot_lower_bound'], measured - stop['limit'])


def stop_observed(data, r):
    if (stop := r.get('stop')) and 'observed_at' not in stop:
        at = time.time()
        stop.update(observed_at=at, latency_seconds=max(0, at - stop['requested_at']))
        stop['measured_at_stop'], stop['unknown_at_stop'] = round_spend(data, r)
        _overshoot(data, r, stop)
        meter.event(data, 'worker.stopped', reservation=r['id'], worker=r['worker'], **stop)


def late_usage(data, r):
    """Usage recorded after the stop was observed raises the overshoot bound; it is never dropped."""
    stop = r.get('stop')
    if not stop or 'observed_at' not in stop:
        return
    spent, unknown = round_spend(data, r)
    stop.setdefault('measured_at_stop', spent)
    stop.setdefault('unknown_at_stop', unknown)
    late, unseen = spent - stop['measured_at_stop'], unknown - stop['unknown_at_stop']
    if (late, unseen) == (stop.get('late_after_stop', 0), stop.get('unknown_after_stop', 0)):
        return
    stop.update(late_after_stop=late, unknown_after_stop=unseen)
    _overshoot(data, r, stop)
    meter.event(data, 'usage.late-after-stop', reservation=r['id'], worker=r['worker'], late=late, unknown=unseen,
                overshoot_lower_bound=stop['overshoot_lower_bound'])


def outstanding_for(r, spent):
    if r['state'] in ('settled', 'rejected'):
        return {}
    return {key: max(0, limit - spent) for key, limit in r['amounts'].items()}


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
            result.append({'plan': pid, 'action': aid, **selected, 'measured': measured, 'unknown': unknown,
                           'reserved': outstanding(data, key)})
    return {'scopes': result, 'revisions': data.get('budget_revisions', {}),
            'reservations': [{k: v for k, v in r.items() if k != 'credential'}
                             for r in data.get('budget_reservations', {}).values()],
            'capabilities': capabilities()}


def capabilities():
    return {'linux_codex_exec': CONTROL if supports('codex') else OBSERVE,
            'linux_claude_print': CONTROL if supports('claude') else OBSERVE,
            'interactive': OBSERVE, 'strict': 'refused'}
