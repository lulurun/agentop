"""Recorded Fox token usage by completed action."""

from __future__ import annotations

import time

from agentop.agentclis import session_files
from agentop.agentclis.usage import FIELDS

COMMAND = 'agentop project-relay metrics'


def _slot(data, item):
    return data.setdefault('fox_metrics', {}).setdefault(item['event_id'], {})


def _capture(previous, tool, conversation, start, end, phase):
    if previous.get('conversation_id') != conversation or previous.get('tool') != tool:
        previous = {}
    status, rows = session_files.request_usage(tool, conversation)
    samples = {row['id']: row for row in previous.get('samples', ())
               if start is not None and start <= row['at'] <= end}
    unplaced = previous.get('unplaced_samples', 0)
    if status == 'observed':
        unplaced = max(unplaced, sum(row['at'] is None for row in rows))
        for row in rows:
            if start is not None and row['at'] is not None and start <= row['at'] <= end:
                if row['kind'] == 'cumulative_interval':
                    interval_start = row['interval_started_at']
                    if interval_start is None or not start <= interval_start <= row['at']:
                        row = {**row, **dict.fromkeys(FIELDS), 'kind': 'unavailable'}
                samples[row['id']] = row
        if start is None:
            status = 'missing_start'
    result = {'phase': phase, 'telemetry': status, 'tool': tool, 'conversation_id': conversation,
              'start_at': start, 'end_at': end,
              'unplaced_samples': unplaced, 'samples': sorted(samples.values(), key=lambda row: row['at'])}
    comparable = {key: previous.get(key) for key in result}
    result['captured_at'] = previous.get('captured_at') if comparable == result else time.time()
    return result


def action(data, item):
    origin = item['origin']
    identity = origin.get('identity') or {}
    slot = _slot(data, item)
    slot['configured_model'] = origin.get('configured_model')
    slot['action'] = _capture(slot.get('action', {}), identity.get('tool'), origin.get('conversation'),
                              identity.get('agent_started'), origin['at'], 'action_completed')


def summarize(rows):
    observed = {field: [row[field] for row in rows if row[field] is not None] for field in FIELDS}
    return {'tokens': {field: sum(values) if values else None for field, values in observed.items()},
            'coverage': {'samples': len(rows), 'request_samples': sum(row['kind'] == 'request' for row in rows),
                         'cumulative_intervals': sum(row['kind'] == 'cumulative_interval' for row in rows),
                         'unavailable_samples': sum(row['kind'] == 'unavailable' for row in rows),
                         'field_samples': {field: len(values) for field, values in observed.items()}}}


def report(project, data, *, revision=None, action=None):
    ledger = data.get('fox_metrics', {})
    items = sorted((item for item in data['deliveries'].values() if item['kind'] == 'boundary'),
                   key=lambda item: item['created_at'])
    owned = {item['event_id']: [] for item in items}
    candidates = {}
    for item in items:
        eid = item['event_id']
        slot = ledger.get(eid, {})
        for phase in ('action', 'recovery'):
            for row in slot.get(phase, {}).get('samples', ()):
                prior = candidates.get(row['id'])
                if prior is None or (prior[1]['kind'] == 'unavailable' and row['kind'] != 'unavailable'):
                    candidates[row['id']] = eid, row
    for eid, row in candidates.values():
        owned[eid].append(row)
    actions, samples = [], []
    for item in items:
        if (revision and item['revision'] != revision) or (action and item['action'] != action):
            continue
        eid = item['event_id']
        slot = ledger.get(eid, {})
        identity = item['origin'].get('identity') or {}
        capture = slot.get('action', {})
        rows = owned[eid]
        actions.append({'revision': item['revision'], 'action': item['action'], 'checkpoint_id': item['checkpoint_id'],
                        'fox_session': item['origin']['session'], 'tool': identity.get('tool'),
                        'model': next((row['model'] for row in reversed(capture.get('samples', ()))
                                       if row.get('model')), slot.get('configured_model')),
                        'telemetry': capture.get('telemetry'), 'measured_usage': summarize(rows)})
        samples.extend(rows)
    return {'project': project, 'schema_version': 2, 'measured_usage': summarize(samples), 'actions': actions}


def _number(value):
    return f'{value:,}' if value is not None else 'unavailable'


def _usage_text(summary):
    fields = summary['coverage']['field_samples']
    samples = summary['coverage']['samples']
    labels = ('uncached in', 'cache-read in', 'cache-write in', 'output', 'total in')
    return ', '.join(f'{label} {_number(summary["tokens"][field])} ({fields[field]}/{samples} samples)'
                     for label, field in zip(labels, FIELDS))


def format_text(report):
    lines = [f"Fox metrics for {report['project']}",
             f"Observed tokens: {_usage_text(report['measured_usage'])}"]
    for action in report['actions']:
        lines.extend(['', (f"{action['revision']} {action['action']} | "
                      f"{action['fox_session'] or 'unknown Fox'} / "
                      f"{action['tool'] or 'unknown tool'} / {action['model'] or 'unknown model'}"),
                      f"  Observed tokens: {_usage_text(action['measured_usage'])}"])
    return '\n'.join(lines)
