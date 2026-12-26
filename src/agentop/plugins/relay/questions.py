"""The rules of questions and answers: who may decide what and when, and what ends or outdates a question."""

from __future__ import annotations

import re
import time

from . import attempts, errors, records
from .names import ROLE_NAMES

PREDICATE = re.compile(r'actions_exist\(\s*plan=(P[1-9][0-9]*)\s*,\s*ids=\[([^\]]*)\]\s*\)')


def question_for(data, qid):
    q = data['questions'].get(qid)
    if not q or records.cancelled(q) or q.get('plan') != data['current_plan']:
        raise errors.Conflict(f'No current question {qid}')
    return q


def cancel_question(data, q, reason, *, replacement=None, historical=False):
    qid = q['id']
    if q.get('score') is not None:
        q['cancelled_score'] = {'score': q['score'], 'recommendation_revision': q.get('score_revision', 1)}
    q.update(cancelled_at=time.time(), cancellation_reason=reason, score=None,
             revision=records.question_revision(q) + 1)
    if not historical or not q.get('answer'):
        q['superseded'] = True
    if replacement:
        q['replaced_by'] = replacement
    records.end_consults(data, reason, lambda w: w['question'] == qid)
    revoke_allowance(data, q)
    for message in list(data['messages'].values()):
        if message.get('question') != qid or message.get('correction_for'):
            continue
        records.supersede_message(data, message, reason)
        if message['state'] in ('sent', 'sending', 'uncertain') and message.get('submission') != 'prepared':
            target = message['target']
            if target in ROLE_NAMES:
                records.queue(data, target,
                      f'{qid} ({q["plan"]}, {q.get("action") or "plan decision"}) was cancelled: {reason}. '
                      f'Disregard Relay message {message["id"]} and review the current decision.',
                      correction_for=message['id'], cancelled_question=qid, cancellation_revision=q['revision'])
            else:
                # The coordinator owns corrections for its Workers, including ones already stopped.
                worker = data['workers'].get(message.get('worker'))
                if worker:
                    records.queue(data, worker['coordinator'],
                          f'{qid} ({q["plan"]}, {q.get("action") or "plan decision"}) was cancelled: {reason}. '
                          f'Review {worker["id"]} and disregard instructions from Relay message {message["id"]}.',
                          correction_for=message['id'], cancelled_question=qid, cancellation_revision=q['revision'])
    records.event(data, 'question.cancelled', question=qid, plan=q['plan'], revision=q['revision'],
          reason=reason, replaced_by=replacement)


def revoke_allowance(data, q):
    if q.get('close_as'):
        return
    action = records.actions(data['plans'].get(q['plan'])).get(q.get('action'))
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
        raise errors.Conflict('The project is closed')
    q = question_for(data, qid)
    cancel_question(data, q, records.text(reason, 'reason'))
    return q


def confirm(project, data, question, recommend, action=None, owner_only=False, *, supersedes=None, close_as=None,
            if_revision=None, obsolete_if=None):
    if not records.plan(data) or data['run_state'] in ('closed', 'closing'):
        raise errors.Conflict('No active plan for a question')
    review_questions(data)
    old = question_for(data, supersedes) if supersedes else None
    if old:
        if action is None:
            action = old.get('action')
        if action != old.get('action'):
            raise errors.Conflict('A replacement must apply to the same action')
        owner_only = owner_only or old['owner_only']
        if close_as is None:
            close_as = old.get('close_as')
    target = records.actions(records.plan(data)).get(action)
    if action and not target:
        raise errors.Conflict(f'No action {action}')
    if close_as is not None:
        if close_as not in records.TERMINAL_ACTIONS:
            raise ValueError('Closure outcome must be done or skipped')
        if (not target or target['status'] not in ('pending', 'working')
                or data['run_state'] not in ('running', 'paused')):
            raise errors.Conflict('Closure confirmation requires an unfinished action in the active plan')
    tokens = list(dict.fromkeys(if_revision or ()))
    check_revisions(data, tokens, action)
    predicate = parse_predicate(data, obsolete_if) if obsolete_if else None
    if predicate is None and old and old['plan'] == data['current_plan']:
        predicate = old.get('obsolete_if')
    if predicate and predicate_holds(data, predicate):
        raise errors.Conflict(f'{describe(predicate)} already holds, so there is nothing to ask. Run status and re-read the plan')
    qid = f'Q{len(data["questions"]) + 1}'
    q = {'id': qid, 'plan': data['current_plan'], 'action': action,
         'question': records.text(question, 'question'), 'recommend': records.text(recommend, 'recommendation'),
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
    records.queue(data, 'paxton', f'Fox asks {qid}: {question}\nRecommendation: {recommend}{closure}\nAsk the owner right away with a recommendation, then run paxton consult {qid} to check it.',
          plan=q['plan'], question=qid, question_open=True, question_revision=q['revision'])
    records.event(data, 'fox.confirm', question=qid, action=action, plan=q['plan'], supersedes=supersedes,
          **({'close_as': close_as} if close_as else {}))
    return q


def answer(project, data, qid, text, by, *, timeout=False):
    review_questions(data)
    q = question_for(data, qid)
    if data['run_state'] in ('closing', 'closed'):
        raise errors.Conflict('The project is closing or closed')
    if by != 'owner':
        cfg = records.settings(project)
        if q.get('stale'):
            raise errors.Conflict(f'{qid} is stale: its plan snapshot changed. Refresh it with confirm --supersedes or withdraw it')
        if q['owner_only'] or q['score'] is None or q['score'] <= cfg['decision_score'] or not records.current_score(q):
            raise errors.Conflict('This recommendation must wait for the owner or a passing expert score')
        if time.time() < q['created_at'] + cfg['decision_timeout']:
            raise errors.Conflict('The owner still has time to answer')
        if text != q['recommend']:
            raise errors.Conflict('Only the checked recommendation may go ahead without the owner')
        if q.get('answered_by') == 'owner':
            raise errors.Conflict('The owner answer wins')
    revision = records.answer_revision(q) + 1
    q.update(answer=records.text(text, 'answer'), answered_by='timeout' if timeout else by,
             answered_at=time.time(), answer_revision=revision)
    q['answers'].append({'text': text, 'by': q['answered_by'], 'at': q['answered_at'], 'revision': revision,
                         'recommendation_revision': records.recommendation_revision(q),
                         **({'stale': True} if q.get('stale') else {})})
    for message in data['messages'].values():
        if message.get('question') == qid and (message.get('question_open') or 'answer_at' in message):
            records.supersede_message(data, message, f'{qid} answer revision {revision}')
    records.end_consults(data, f'{qid} was answered', lambda w: w['question'] == qid)
    if q.get('action') and not q.get('close_as'):
        a = records.actions(data['plans'].get(q['plan'])).get(q['action'])
        limit = records.settings(project)['push_backs']
        if a and a['push_backs'] >= max(limit, a['allowance']):
            a.setdefault('legacy_allowance_floor', a['allowance'] if 'allowance_grants' not in a else 0)
            a['allowance'] = a['push_backs'] + limit
            a.setdefault('allowance_grants', {})[qid] = {'limit': a['allowance'], 'answer_revision': revision}
        elif a and qid in a.get('allowance_grants', {}):
            a['allowance_grants'][qid]['answer_revision'] = revision
    correction = f' This replaces answer revision {revision - 1}.' if revision > 1 else ''
    records.queue(data, 'fox', f'{qid} answered by {q["answered_by"]}: {text}.{correction} Run status and correct course, including any running Worker affected.',
          plan=q['plan'], question=qid, question_revision=records.question_revision(q), answer_revision=revision,
          answer_at=q['answered_at'])
    records.event(data, 'paxton.answer', question=qid, by=q['answered_by'], plan=q['plan'], revision=revision)
    attempts.forward_answer(data, q)
    return q


def revisions(data):
    """Tokens for the facts a question can rest on: the plan's shape, each action and what is ready."""
    current = records.plan(data)
    if not current:
        return {'plan': None, 'eligibility': None, 'actions': {}}
    pid = current['id']
    refs = records.actions(current)
    attempts = {w.get('action'): w['id'] for w in records.open_workers(data, 'fox') if w['plan'] == pid}
    ready = [aid for aid, a in refs.items()
             if a['status'] == 'pending' and all(refs[d]['status'] == 'done' for d in a['depends_on'])]
    found = {aid: f'action:{pid}/{aid}:' + records.digest([a['title'], a['goal'], a['acceptance'], a['depends_on'], a['status'],
                                                   [refs[d]['status'] for d in a['depends_on']], attempts.get(aid)])
             for aid, a in refs.items()}
    return {'plan': f'plan:{pid}:' + records.digest([records.plan_revision(current), sorted(refs), data.get('queued_plan')]),
            'eligibility': f'eligibility:{pid}:' + records.digest([data['run_state'], data.get('queued_plan'), sorted(ready)]),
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
            raise errors.Conflict(f'{token} is not the revision of {action}')
        if current != token:
            raise errors.Conflict(f'Stale revision {token}; the current one is {current or "absent"}. '
                                 'Run status, reconsider the question, then ask again')


def parse_predicate(data, value):
    match = PREDICATE.fullmatch(value.strip())
    ids = [v.strip() for v in match[2].split(',')] if match else []
    if not ids or not all(re.fullmatch(r'M[1-9][0-9]*A[1-9][0-9]*', v) for v in ids):
        raise ValueError('--obsolete-if accepts actions_exist(plan=P1, ids=[M1A2,M1A3])')
    if match[1] != data['current_plan']:
        raise errors.Conflict(f'The predicate must name the running plan {data["current_plan"]}')
    return {'kind': 'actions_exist', 'plan': match[1], 'ids': ids}


def describe(predicate):
    return f'{predicate["kind"]}(plan={predicate["plan"]}, ids=[{",".join(predicate["ids"])}])'


def predicate_holds(data, predicate):
    # An unknown kind proves nothing.
    return (predicate.get('kind') == 'actions_exist' and predicate['plan'] == data['current_plan']
            and set(predicate['ids']) <= records.actions(records.plan(data)).keys())


def review_questions(data):
    """Retire unanswered questions their own typed condition disproves; flag those whose snapshot moved.

    Question and recommendation text are never read.
    """
    if data['run_state'] == 'closed':
        return
    tokens = None
    for q in list(data['questions'].values()):
        if q.get('answer') or records.cancelled(q) or q.get('plan') != data['current_plan']:
            continue
        predicate = q.get('obsolete_if')
        if predicate and predicate_holds(data, predicate):
            q['obsolete'] = {'at': time.time(), 'predicate': predicate,
                             'plan_revision': records.plan_revision(records.plan(data))}
            cancel_question(data, q, f'Obsolete: {describe(predicate)} holds')
            records.event(data, 'question.obsolete', question=q['id'], plan=q['plan'], predicate=predicate,
                  plan_revision=q['obsolete']['plan_revision'])
            records.queue(data, 'fox', f'{q["id"]} is obsolete because {describe(predicate)} holds. It needs no answer. '
                  'Run status and continue.', plan=q['plan'])
            continue
        snapshot = q.get('snapshot', {}).get('tokens')
        if not snapshot or q.get('stale'):
            continue
        tokens = tokens or revisions(data)
        changed = [t for t in snapshot if current_token(tokens, t) != t]
        if changed:
            q['stale'] = {'at': time.time(), 'changed': changed}
            records.event(data, 'question.stale', question=q['id'], plan=q['plan'], changed=changed)
            records.queue(data, 'fox', f'{q["id"]} is stale: what it was asked about changed. Run status, then refresh it with '
                  f'fox confirm --supersedes {q["id"]} --if-revision TOKEN, or ask Paxton to withdraw it.',
                  plan=q['plan'], question=q['id'], question_revision=records.question_revision(q))
