"""The words of Relay's records: events, messages, and what a plan, an action, a question or a Worker says of itself."""

from __future__ import annotations

import hashlib
import json
import time
import uuid

from . import errors, quotes

DEFAULTS = {'decision_timeout': 3600, 'decision_score': 70, 'push_backs': 5, 'auto_recovery': True}
TERMINAL_ACTIONS = ('done', 'skipped')
# A Worker attempt in one of these states has no turn which could still receive an instruction.
ENDED_LAUNCHES = ('budget-stopped', 'operator-stopped', 'denied', 'uncertain', 'failed', 'withdrawn')
# A launch in one of these states did not start; `fox relaunch` retries it (retry_launch).
RETRYABLE_LAUNCHES = ('failed', 'uncertain', 'denied')


def text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} needs nonempty text")
    return value.strip()


def items(value, field: str) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} needs a nonempty list")
    return value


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


def plan_revision(target):
    return target.get('revision', 1)


def worker_for(data, action):
    found = [w for w in open_workers(data) if w.get('action') == action and w['plan'] == data['current_plan']]
    if not found:
        raise errors.Conflict(f'No open Worker for {action}')
    return found[0]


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


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]
