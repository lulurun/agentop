"""Pursuit metrics and deduplicated usage from Fox's primary transcript."""

from __future__ import annotations

import time

from agentop.core import OpsError, Sessions
from agentop.harnesses import session_files
from agentop.harnesses.usage import FIELDS

from . import budget, meter

COMMAND = 'agentop relay metrics'


def capture_new(data, action):
    sid = data['roles'].get('fox', {}).get('session')
    if not sid:
        return
    try:
        session = Sessions.get(sid)
        status, rows = session_files.request_usage(session.tool, session.conversation_id)
    except (OpsError, OSError, ValueError):
        return
    ledger = data['fox_usage']
    started = data['plans'][data['current_plan']]['created_at']
    now = time.time()
    for row in rows:
        key = f'{session.conversation_id}:{row["id"]}'
        at = row.get('at')
        if at is None or not started <= at <= now:
            continue
        if row['kind'] == 'cumulative_interval' and not started <= (row.get('interval_started_at') or 0) <= at:
            row = {**row, **dict.fromkeys(FIELDS), 'kind': 'unavailable'}
        if key in ledger:
            previous = ledger[key]['sample']
            merged = {**previous, **row}
            for field in FIELDS:
                if merged[field] is None:
                    merged[field] = previous[field]
            if merged['kind'] == 'unavailable' and previous['kind'] != 'unavailable':
                merged['kind'] = previous['kind']
            ledger[key].update(telemetry=status, sample=merged)
            continue
        ledger[key] = {'plan': data['current_plan'], 'action': action, 'session': sid,
                       'telemetry': status, 'sample': row}


def new_report(project, data, *, current_role=None):
    workers = list(data['workers'].values())
    rounds = [r for w in workers for r in w['rounds']]
    accepted = [w for w in workers if w['coordinator'] == 'fox' and w['status'] == 'accepted']
    partial = sum(w.get('acceptance_decision', {}).get('reason') == 'accepted-partial' for w in accepted)
    signed = [w for w in accepted if w.get('acceptance_decision', {}).get('reason') != 'accepted-partial']
    workerless = [e for e in data['events'] if e['kind'] == 'action.closed' and e.get('authorization')]
    pushed = {w['id']: any(r.get('feedback_kind') in ('gap', 'better') for r in w['rounds']) for w in workers}

    def first_round(worker):
        # A replacement or a checkpoint is judged by the push-backs behind it, not by its round count.
        while worker:
            if pushed[worker['id']]:
                return False
            worker = data['workers'].get(worker.get('replaces'))
        return True

    questions = list(data['questions'].values())
    return {'project': project.name, 'current_role': current_role,
            'push_backs': {k: sum(r.get('feedback_kind') == k for r in rounds) for k in ('gap', 'better')},
            'push_backs_per_action': [{'plan': p['id'], 'action': a['id'], 'count': a['push_backs']}
                                     for p in data['plans'].values() for m in p['milestones'] for a in m['actions']],
            'first_round_signoffs': sum(map(first_round, signed)), 'signoffs': len(signed),
            'first_round_rate': _ratio(sum(map(first_round, signed)), len(signed)),
            'accepted_partial': partial,
            'workerless_closures': {outcome: sum(e['outcome'] == outcome for e in workerless)
                                    for outcome in ('done', 'skipped')},
            'give_ups': sum(w['status'] == 'failed' and w['coordinator'] == 'fox' for w in workers),
            'limits_reached': sum(e['kind'] == 'fox.push-back-limit' for e in data['events']),
            'questions': len(questions), 'decisions': questions,
            'answers': {by: sum(a['by'] == by for q in questions for a in q['answers']) for by in ('owner', 'paxton', 'timeout')},
            'scores': [r['likely'] for r in rounds if r.get('likely') is not None],
            'owner_replacements': sum(q.get('answered_by') == 'owner' and len(q['answers']) > 1 for q in questions),
            'clears': data.get('clear_counts', {'done': 0, 'skipped': 0}),
            'usage': meter.report(data, provenance=True), 'budgets': budget.report(data),
            'legacy_usage_formula': 'fox-transcript/cache-read-and-write-subtracted/v0',
            'measured_usage': summarize([v['sample'] for v in data['fox_usage'].values()]),
            'tokens_per_action': [{'plan': p['id'], 'action': a['id'], 'usage': summarize([
                v['sample'] for v in data['fox_usage'].values() if v['plan'] == p['id'] and v['action'] == a['id']])}
                for p in data['plans'].values() for m in p['milestones'] for a in m['actions']],
            'rounds': rounds}


def summarize(rows):
    observed = {field: [row[field] for row in rows if row[field] is not None] for field in FIELDS}
    return {'tokens': {field: sum(values) if values else None for field, values in observed.items()},
            'coverage': {'samples': len(rows), 'request_samples': sum(row['kind'] == 'request' for row in rows),
                         'cumulative_intervals': sum(row['kind'] == 'cumulative_interval' for row in rows),
                         'unavailable_samples': sum(row['kind'] == 'unavailable' for row in rows),
                         'field_samples': {field: len(values) for field, values in observed.items()}}}


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None




def format_text(report):
    tokens = report['measured_usage']['tokens']
    shown = ', '.join(f'{k}: {v if v is not None else "unavailable"}' for k, v in tokens.items())
    return (f"Relay metrics for {report['project']}\n"
            f"Current role: {report['current_role'] or 'null'}\n"
            f"Signoffs: {report['signoffs']}; first round: {report['first_round_signoffs']}; give-ups: {report['give_ups']}\n"
            f"Partial acceptances: {report['accepted_partial']}; workerless closures: {report['workerless_closures']}\n"
            f"Push-backs: {report['push_backs']}; limits reached: {report['limits_reached']}\n"
            f"Questions: {report['questions']}; answers: {report['answers']}\n"
            f"Clears: {report['clears']}\nLegacy Fox tokens: {shown}\n"
            f"Normalized noncached tokens: {report['usage']['total']['tokens']['noncached']}")
