"""The account of a project's records which status shows and the index keeps."""

from __future__ import annotations

from . import attempts, budget, errors, meter, plans, provider_policy, records
from .names import ROLE_NAMES
from .questions import revisions
from .role_instructions import DISCUSSION
from .track import track_reference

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
    role = current_role(project, data, here)
    current = data.get('current_plan')
    refs = records.actions(records.plan(data))
    unfinished = {i for i, a in refs.items() if a['status'] not in records.TERMINAL_ACTIONS}
    all_workers = list(data['workers'].values())
    all_questions = list(data['questions'].values())
    if history:
        workers, questions = all_workers, all_questions
    else:
        active_questions = [q for q in all_questions if not records.cancelled(q)]
        open_questions = {q['id'] for q in active_questions if not q.get('answer')}
        workers = [w if w['status'] == 'open' else _brief_worker(w) for w in all_workers
                   if w['status'] == 'open' or (current and w.get('plan') == current and w.get('action') in unfinished)
                   or w.get('question') in open_questions]
        questions = [q if not q.get('answer') else {k: q.get(k) for k in _ANSWERED_KEEPS}
                     for q in active_questions if not q.get('answer') or (current and q.get('plan') == current)]
    result = {'project': project.name, 'folder': str(project.dir), 'current_role': role,
              'roles': {r: {**project.settings[r], **data['roles'].get(r, {}), 'effective_model': project.settings[r].get('model') or 'Configured default'} for r in ROLE_NAMES},
              'decision_clock': {'runs_during_pause': True, 'runs_during_plan_drain': True,
                                 'owner_only_exempt': True, 'infers_owner_availability': False},
              'provider_policy': provider_policy.view(project, data),
              'run_state': data['run_state'], 'settings': records.settings(project), 'plan': records.plan(data), 'queued_plan': data.get('queued_plan'),
              'open_workers': len(records.open_workers(data, 'fox')), 'open_consultations': len(records.open_workers(data, 'paxton')), 'tasks': workers, 'decisions': questions,
              'waiting_reports': [w['id'] for w in records.open_workers(data) if w['rounds'][-1].get('reported_at')],
              'launch_failures': {w['id']: attempts.launch_view(w) for w in records.open_workers(data)
                                  if w.get('launch') in records.RETRYABLE_LAUNCHES},
              'eligible': plans.eligible(data), 'history_only': False,
              'worktrees': [t for t in data.get('worktrees', {}).values() if history or t['state'] != 'removed'],
              'scripts': [s for s in data.get('scripts', {}).values() if history or s['plan'] == current][-20:],
              'live_output': {w['id']: f'agentop relay worker tail {w["id"]} --project {project.name}'
                              for w in records.open_workers(data)}}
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
        found = records.actions(records.plan(data)).get(identity) or data['questions'].get(identity) or data['workers'].get(identity) or data['messages'].get(identity) or data.get('scripts', {}).get(identity)
        if not found:
            raise errors.Conflict(f'No current action, question, Worker or delivery effect {identity}')
        result['record'] = found
        # Action IDs repeat across plans.
        result['workers'] = [w for w in all_workers
                             if (w.get('action') == identity and w.get('plan') == current)
                             or w.get('question') == identity or w['id'] == identity]
    result['revisions'] = revisions(data)
    result['instructions'] = [m for w in workers if w['status'] == 'open' or history
                              for m in attempts.instructions(data, w['id'])]
    result['usage'] = meter.report(data)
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
        chain = attempts.lineage_of(data, w)
        ids = [v['id'] for v in chain]
        rows = [r for r in meter.rows(data) if r['assignment'] and r['assignment']['attempt'] in ids]
        found.append({'plan': w['plan'], 'action': w['action'], 'attempts': ids,
                      'push_backs': records.actions(data['plans'][w['plan']])[w['action']]['push_backs'],
                      'usage': meter.summarize(rows),
                      'rounds': [{'attempt': v['id'], 'round': r['round'], **meter.summarize(
                          [x for x in rows if x['assignment']['attempt'] == v['id'] and x['assignment']['round'] == r['round']])}
                          for v in chain for r in v['rounds']]})
    return found
