"""What Relay state must hold: a new state, its version and the checks of its fields. It reads no file."""

from __future__ import annotations

import re

from . import errors

STATE_SCHEMA = 2


def fresh(roles=None):
    return {'schema_version': STATE_SCHEMA, 'roles': roles or {}, 'plans': {}, 'current_plan': None,
            'queued_plan': None, 'run_state': 'idle', 'workers': {}, 'questions': {},
            'messages': {}, 'events': [], 'fox_usage': {}}


def check_schema(data: dict) -> None:
    if not isinstance(data, dict):
        raise errors.UnsupportedState('Relay state in .project/relay.json must be a JSON object')
    if data.get('schema_version') != STATE_SCHEMA:
        found = repr(data['schema_version']) if 'schema_version' in data else 'missing'
        raise errors.UnsupportedState(
            f'Unsupported Relay state schema in .project/relay.json (found {found}, expected {STATE_SCHEMA}). '
            'The file was left unchanged.'
        )


_REVISIONS = {
    'questions': ('revision', 'recommendation_revision', 'answer_revision', 'score_revision'),
    'workers': ('recommendation_revision',),
    'messages': ('question_revision', 'recommendation_revision', 'answer_revision', 'cancellation_revision'),
}
_SUBMISSIONS = ('pending', 'prepared', 'attempted', 'not_submitted', 'submitted', 'acknowledged', 'uncertain')


def check_optional_fields(data):
    pin = data.get('next_direction_track')
    if pin is not None and (not isinstance(pin, str) or not re.fullmatch(r'track/[1-9][0-9]*', pin)):
        raise errors.UnsupportedState('Invalid next_direction_track in Relay state. Inspect .project/relay.json')
    for section, fields in _REVISIONS.items():
        for record in data.get(section, {}).values():
            for field in fields:
                minimum = 0 if field == 'answer_revision' else 1
                if field in record and (type(record[field]) is not int or record[field] < minimum):
                    raise errors.UnsupportedState(f'Invalid {field} on Relay record {record.get("id")}')
    for question in data.get('questions', {}).values():
        predicate = question.get('obsolete_if')
        if predicate is not None and (not isinstance(predicate, dict) or not isinstance(predicate.get('ids'), list)
                                      or not isinstance(predicate.get('plan'), str)):
            raise errors.UnsupportedState(f'Invalid obsolete_if on Relay question {question.get("id")}')
        if not isinstance(question.get('snapshot', {}), dict):
            raise errors.UnsupportedState(f'Invalid snapshot on Relay question {question.get("id")}')
    for plan in data.get('plans', {}).values():
        if 'revision' in plan and (type(plan['revision']) is not int or plan['revision'] < 1):
            raise errors.UnsupportedState(f'Invalid revision on Relay plan {plan.get("id")}')
    if (any(data.get(key) for key in ('supervised', 'budget_reservations', 'grants', 'work_areas'))
            or any(w.get('controlled') or w.get('protection') for w in data.get('workers', {}).values())):
        raise errors.UnsupportedState('Relay state uses the removed headless or sandbox runtime.')
    for section in ('usage_v1', 'budget_revisions', 'worktrees', 'scripts'):
        if section in data and not isinstance(data[section], dict):
            raise errors.UnsupportedState(f'Invalid {section} in Relay state')
    for key in ('epochs', 'threads', 'streams', 'rows', 'coverage'):
        if not isinstance(data.get('usage_v1', {}).get(key, {}), dict):
            raise errors.UnsupportedState(f'Invalid usage_v1.{key} in Relay state')
    if any(not isinstance(r, list) or any(not isinstance(v, dict) or v.get('revision') != i
                                          for i, v in enumerate(r, 1))
           for r in data.get('budget_revisions', {}).values()):
        raise errors.UnsupportedState('Invalid budget revision history in Relay state')
    for message in data.get('messages', {}).values():
        if ('submission' in message and message['submission'] not in _SUBMISSIONS
                or 'disposition' in message and message['disposition'] not in ('active', 'superseded')):
            raise errors.UnsupportedState(f'Invalid delivery lifecycle on Relay effect {message.get("id")}')
