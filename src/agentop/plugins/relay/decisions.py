"""The owner's decisions in the app: a question in full, those settled lately, and recording an answer.

Every rule of who may answer and when stays questions.answer's (docs/0_13_01_relay.md 5.1).
"""

from __future__ import annotations

import json
import logging
import re

from agentop import paths
from agentop.core import OpsError, Projects

from . import delivery, documents, errors, questions, records, store
from .names import OWNER
from .wording import clip

LOG = logging.getLogger(__name__)
# Characters: of a question or recommendation shown in full, and of an answer taken.
FULL, ANSWER = 20_000, 8_000
SETTLED, CHECKS = 20, 5
REQUEST = re.compile(r'[A-Za-z0-9-]{8,64}')
# Fox gets an answer typed into its terminal, where these would act as keys.
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


class Refused(errors.Conflict):
    """Nothing of this request was recorded: `reason` for the app, and the question as it is now if it is still that one."""

    def __init__(self, reason, message, question=None):
        super().__init__(message)
        self.detail = {'reason': reason, 'message': message, 'question': question}


def service_id():
    """This installation's own ID, the same after a restart: another service can come to answer at the same address."""
    try:
        return json.loads((paths.data_dir() / 'service.json').read_text())['instance_id']
    except (OSError, ValueError, KeyError, TypeError):
        return None


def seen(q):
    """What an answer is given to. The texts never change without one of these."""
    return {'revision': records.question_revision(q), 'recommendation': records.recommendation_revision(q),
            'answers': records.answer_revision(q), 'stale': bool(q.get('stale'))}


def rule(q, run_state, plan, cfg):
    """What happens without an answer, and the earliest time the recommendation can be taken, if ever."""
    if run_state in ('closing', 'closed'):
        return 'closing', None
    if q.get('plan') != plan:
        return 'replaced', None
    if q['owner_only']:
        return 'owner', None
    if q.get('stale'):
        return 'stale', None
    passed = records.current_score(q) and q.get('score') is not None and q['score'] > cfg['decision_score']
    return 'taken' if passed else 'check', q['created_at'] + cfg['decision_timeout']


def state(q):
    # An answer outlives its plan: only one taken back counts as cancelled.
    if q.get('answer') and not q.get('superseded'):
        return 'answered'
    return 'cancelled' if records.cancelled(q) else 'waiting'


def settled_at(q):
    return (q.get('answered_at') if state(q) == 'answered' else q.get('cancelled_at')) or 0


def checks(data, q):
    """The experts asked about it, newest first: which recommendation each one saw, and what score it gave that."""
    scores = {r.get('revision'): r.get('score') for r in q.get('recommendations', [])}
    scores[records.recommendation_revision(q)] = q.get('score') if records.current_score(q) else None
    found = []
    for w in data['workers'].values():
        if w.get('question') != q['id']:
            continue
        revision = w.get('recommendation_revision', 1)
        checked = w['status'] == 'accepted'
        found.append({'worker': w['id'], 'tool': w['tool'], 'model': w.get('model'), 'recommendation': revision,
                      'state': 'checking' if w['status'] == 'open' else 'checked' if checked else 'ended',
                      'score': scores.get(revision) if checked else None, 'at': w.get('closed_at')})
    return found[::-1]


def checker(found, q):
    """Whose score the current recommendation has."""
    current = records.recommendation_revision(q)
    return next((c for c in found if c['recommendation'] == current and c['state'] == 'checked'), None)


def facts(tokens):
    """What each revision token stands for (questions.revisions), in words."""
    names = {'plan': 'the plan', 'eligibility': 'which actions can start'}
    return [rest.partition(':')[0].partition('/')[2] if kind == 'action' else names.get(kind, kind)
            for kind, _, rest in (t.partition(':') for t in tokens)]


def outcome(q):
    """Who settled it, when and how."""
    answered, cancelled = q.get('answer'), state(q) == 'cancelled'
    return {
        'state': state(q),
        'answer': {'text': str(answered)[:FULL], 'by': q.get('answered_by'), 'at': q.get('answered_at'),
                   'revision': records.answer_revision(q)} if answered else None,
        'cancelled': {'at': q.get('cancelled_at'), 'reason': clip(q.get('cancellation_reason')),
                      'replaced_by': q.get('replaced_by')} if cancelled else None,
    }


def yours(q, request):
    """Whether the request with this ID recorded an answer, and whether that is still the one that counts."""
    given = [a.get('request') for a in q.get('answers', [])]
    if not request or request not in given:
        return None
    return 'current' if given[-1] == request else 'replaced'


def view(project, data, q, request=None):
    """One question in full, with what it is about and what names it in an answer."""
    cfg, found = records.settings(project), checks(data, q)
    what, at = rule(q, data['run_state'], data['current_plan'], cfg)
    action = records.actions(data['plans'].get(q.get('plan'))).get(q.get('action'))
    question, recommend = str(q.get('question') or ''), str(q.get('recommend') or '')
    return {
        'service': service_id(), 'project': project.name, 'created_at': project.created_at,
        'id': q['id'], 'asked_at': q['created_at'], 'seen': seen(q), 'plan': q.get('plan'),
        'action': action and {'id': action['id'], 'title': clip(action.get('title')), 'status': action['status']},
        'question': question[:FULL], 'recommend': recommend[:FULL], 'cut': max(len(question), len(recommend)) > FULL,
        'owner_only': bool(q['owner_only']), 'close_as': q.get('close_as'), 'supersedes': q.get('supersedes'),
        'rule': what, 'at': at, 'queued_plan': data.get('queued_plan'), 'needed': cfg['decision_score'],
        'changed': facts((q.get('stale') or {}).get('changed') or []),
        'checks': found[:CHECKS],
        'workers': [w['id'] for w in records.open_workers(data, 'fox') if q.get('action')
                    and w.get('action') == q['action'] and w['plan'] == q.get('plan')],
        **outcome(q), 'yours': yours(q, request),
    }


def load(project):
    try:
        return store.load(project.name, view='overview')
    except errors.UnsupportedState:
        raise
    except ValueError as exc:
        raise OSError(f'Cannot read {project.name} Relay state: {exc}') from exc


def read(project, qid, request=None):
    data = load(project)
    q = data['questions'].get(qid)
    if q is None:
        raise Refused('question', f'{project.name} no longer has this {qid}')
    return view(project, data, q, request)


def settled(project):
    """The questions answered or cancelled last, newest first, in short."""
    rows = sorted((q for q in load(project)['questions'].values() if state(q) != 'waiting'), key=settled_at, reverse=True)
    found = []
    for q in rows[:SETTLED]:
        ended = outcome(q)
        if ended['answer']:
            ended['answer']['text'] = clip(ended['answer']['text'])
        found.append({'id': q['id'], 'action': q.get('action'), 'question': clip(q.get('question')),
                      'owner_only': bool(q['owner_only']), **ended})
    return {'project': project.name, 'created_at': project.created_at, 'questions': found, 'more': max(0, len(rows) - SETTLED)}


def changes(before, now):
    said = [text for key, text in (('revision', 'the question'), ('recommendation', 'its recommendation')) if before[key] != now[key]]
    if before['stale'] != now['stale']:
        said.append('what it was asked about')
    return ' and '.join(said) or 'its answer'


def record(name, qid, given):
    """Record the owner's answer to exactly the question it was written for, once, or raise Refused."""
    text = None if given['answer'] is None else given['answer'].replace('\r\n', '\n').strip()
    if (text is None) != given['accept']:
        raise ValueError('Give an answer, or accept the recommendation')
    if text is not None and (not text or len(text) > ANSWER):
        raise ValueError(f'An answer has 1 to {ANSWER} characters')
    if text and CONTROL.search(text):
        raise ValueError('The answer holds control characters, which a terminal would act on. Remove them')
    if not REQUEST.fullmatch(given['request']):
        raise ValueError('The request needs an ID of its own')
    with store.locked(name):
        if given['service'] != service_id():
            raise Refused('service', 'Another agentop service answers at this address now')
        # Read again here: the name may have gone to another project while this waited for the lock.
        project = Projects.find(name)
        if project is None or project.owner != OWNER or project.created_at != given['created_at']:
            raise Refused('project', f'{name} is not the project this question was asked in: that one is gone')
        data = store.load(name)
        questions.review_questions(data)
        store.save(name, data)
        q = data['questions'].get(qid)
        if q is None or q['created_at'] != given['asked_at']:
            raise Refused('question', f'{name} no longer has this {qid}')
        if yours(q, given['request']):
            return {'repeated': True, 'question': view(project, data, q, given['request'])}

        def refuse(reason, message):
            raise Refused(reason, message, view(project, data, q))

        if state(q) == 'answered':
            refuse('answered', f'{qid} already has an answer')
        if records.cancelled(q):
            refuse('cancelled', f'{qid} was cancelled: {clip(q.get("cancellation_reason")) or "no reason was recorded"}')
        what, _ = rule(q, data['run_state'], data['current_plan'], records.settings(project))
        if what == 'closing':
            refuse('closing', 'The project is closing or closed, so no answer is taken')
        if what == 'replaced':
            refuse('cancelled', f'{qid} belongs to {q.get("plan")}, which is no longer the current plan')
        if seen(q) != given['seen']:
            refuse('changed', f'{changes(given["seen"], seen(q)).capitalize()} changed since you saw it')
        questions.answer(project, data, qid, q['recommend'] if given['accept'] else text, 'owner')
        q['answers'][-1]['request'] = given['request']
        records.queue(data, 'paxton', f'The owner answered {qid} in the app: {q["answer"]}. It is recorded and goes to Fox. '
                     'Do not ask for it again.', plan=q['plan'], question=qid, question_revision=records.question_revision(q),
                     answer_revision=records.answer_revision(q), answer_at=q['answered_at'])
        questions.review_questions(data)
        store.save(name, data)
        result = {'repeated': False, 'question': view(project, data, q, given['request'])}
        try:
            documents.render(project, data)
        except (OSError, ValueError) as exc:
            # Recorded all the same, and the owner is told so; the service's next pass writes the documents.
            LOG.warning('Cannot write the documents of %s: %s', name, exc)
    try:
        delivery.kick(name)
    except (OpsError, OSError) as exc:
        LOG.info('The service loop delivers the answer to %s of %s: %s', qid, name, exc)
    return result
