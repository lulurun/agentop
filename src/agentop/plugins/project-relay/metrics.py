"""Fox usage at action completion and historical reset diagnostics."""

from __future__ import annotations

import time
from collections import Counter
from math import nextafter

from agentop import transcripts
from agentop.agentclis.usage import FIELDS

RECOVERY_SETTLE = 1
TRANSCRIPT_GRACE = 30
COMMAND = 'agentop project-relay metrics'


def _slot(data, item):
    return data.setdefault('fox_metrics', {}).setdefault(item['event_id'], {})


def _capture(previous, tool, conversation, start, end, phase):
    if previous.get('conversation_id') != conversation or previous.get('tool') != tool:
        previous = {}
    status, rows = transcripts.request_usage(tool, conversation)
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


def action(data, item, end, phase, *, turn_start=None):
    origin = item['origin']
    identity = origin.get('identity') or {}
    slot = _slot(data, item)
    slot['configured_model'] = origin.get('configured_model')
    slot['action'] = _capture(slot.get('action', {}), identity.get('tool'), origin.get('conversation'),
                              identity.get('agent_started'), end, phase)
    slot['action']['turn_started_at'] = turn_start


def awaiting(data, item):
    slot = data.get('fox_metrics', {}).get(item['event_id'])
    return (item['kind'] == 'boundary' and item['restore_state'] == 'confirmed' and slot is not None
            and not slot.get('recovery', {}).get('finished'))


def needs_recovery(data):
    return any(awaiting(data, item) for item in data['deliveries'].values())


def recovery(data, item, hooks, *, current, now):
    slot = _slot(data, item)
    previous = slot.get('recovery', {})
    start, conversation = item['restored_at'], item['post_conversation']
    later = (row for row in hooks if row['at'] > start)
    limit = next((row for row in later if row['event'] in ('Stop', 'UserPromptSubmit', 'SessionStart')), None)
    stopped = bool(limit and limit['event'] == 'Stop' and limit.get('conversation') in (None, conversation))
    if stopped and now < limit['at'] + RECOVERY_SETTLE and current:
        return False
    if not limit and current and any(row['kind'] == 'request' and row['total_input_tokens'] is not None
                                     for row in previous.get('samples', ())):
        return False
    end = limit['at'] if limit else now
    # An unrelated start or prompt sets an exclusive boundary.
    if limit and not stopped:
        end = nextafter(end, start)
    phase = 'stop_verified' if stopped else 'interrupted' if limit or not current else 'waiting_for_stop'
    tool = (item['origin'].get('identity') or {}).get('tool')
    if not current and not stopped:
        end = min(end, previous.get('end_at', start))
        result = {**previous, 'phase': phase, 'telemetry': 'session_unverified', 'tool': tool,
                  'conversation_id': conversation, 'start_at': start, 'end_at': end,
                  'unplaced_samples': previous.get('unplaced_samples', 0),
                  'samples': [row for row in previous.get('samples', ()) if row['at'] <= end]}
    else:
        result = _capture(previous, tool, conversation, start, end, phase)
    if phase == 'waiting_for_stop' and not result['samples']:
        return False
    result['finished'] = phase == 'interrupted' or (stopped and (
        bool(result['samples']) or result['telemetry'] == 'unsupported_tool' or now >= end + TRANSCRIPT_GRACE))
    if result == previous:
        return False
    slot['recovery'] = result
    return True


def summarize(rows):
    observed = {field: [row[field] for row in rows if row[field] is not None] for field in FIELDS}
    return {'tokens': {field: sum(values) if values else None for field, values in observed.items()},
            'coverage': {'samples': len(rows), 'request_samples': sum(row['kind'] == 'request' for row in rows),
                         'cumulative_intervals': sum(row['kind'] == 'cumulative_interval' for row in rows),
                         'unavailable_samples': sum(row['kind'] == 'unavailable' for row in rows),
                         'field_samples': {field: len(values) for field, values in observed.items()}}}


def _context(rows, *, first=False):
    candidates = rows if first else reversed(rows)
    row = next((r for r in candidates if r['kind'] == 'request' and r['total_input_tokens'] is not None), None)
    if row is None:
        return None
    return {'kind': 'request_input', 'sample_id': row['id'], 'at': row['at'], 'model': row['model'],
            'input_tokens': row['total_input_tokens'], 'output_tokens': row['output_tokens']}


def _estimate(cycle, action, action_rows, recovery_rows, recovery_capture):
    pre, post = cycle['pre_clear_context'], cycle['first_post_restore_context']
    if not pre or not post:
        return None, 'missing_context_pair'
    if (not recovery_capture.get('finished') or recovery_capture['phase'] != 'stop_verified'
            or recovery_capture['telemetry'] != 'observed' or recovery_capture['unplaced_samples']
            or any(row['kind'] != 'request' or row['total_input_tokens'] is None
                   for row in recovery_capture['samples'])
            or len(recovery_rows) != len(recovery_capture['samples'])):
        return None, 'incomplete_recovery_input'
    if (action['telemetry'] != 'observed' or action['unplaced_samples'] or action['turn_started_at'] is None
            or action['samples'][-1]['id'] != pre['sample_id']
            or not action_rows or action_rows[-1]['id'] != pre['sample_id']):
        return None, 'incomplete_pre_clear_input'
    if not pre['model'] or any(row['model'] != pre['model'] for row in recovery_rows):
        return None, 'unknown_or_changed_model'
    overhead = cycle['recovery_usage']['tokens']['total_input_tokens']
    return {'method': 'one_request_retained_history', 'hypothetical_requests': 1,
            'measured_recovery_requests': len(recovery_rows),
            'hypothetical_no_clear_input_tokens': pre['input_tokens'],
            'measured_recovery_input_tokens': overhead,
            'potential_input_token_reduction': pre['input_tokens'] - overhead}, None


def _window(capture):
    return {key: value for key, value in capture.items() if key != 'samples'} or None


def _cycle(project, item, slot, rows):
    action, recovery_capture = slot.get('action', {}), slot.get('recovery', {})
    action_rows, recovery_rows = rows
    pre = None
    if action.get('phase') == 'pre_clear' and item['clear_state'] in ('sending', 'unknown', 'confirmed'):
        turn_start = action['turn_started_at']
        pre = _context([row for row in action['samples'] if turn_start is None or row['at'] >= turn_start])
    post = _context(recovery_rows, first=True)
    identity = item['origin'].get('identity') or {}
    observed_model = next((row['model'] for row in reversed(action_rows) if row['model']), None)
    cycle = {'project': project, 'revision': item['revision'], 'action': item['action'],
             'reset_id': item['event_id'], 'checkpoint_id': item['checkpoint_id'],
             'completion_event_id': item['outcome']['event_id'], 'trigger': item['outcome']['trigger'],
             'fox_session': item['origin']['session'], 'tool': identity.get('tool'),
             'model': observed_model or slot.get('configured_model') or (post and post['model']),
             'old_conversation_id': item.get('pre_conversation') or item['origin'].get('conversation'),
             'new_conversation_id': item.get('post_conversation'),
             'timestamps': {'checkpoint_anchor_at': item['origin']['at'], **{
                 key: item.get(key) for key in ('created_at', 'stop_at', 'clear_at', 'clear_verified_at',
                                               'post_session_start', 'restore_at', 'restored_at', 'retired_at')}},
             'clear_status': item['clear_state'], 'clear_proof': item.get('clear_proof'),
             'restoration_status': item['restore_state'], 'restoration_proof': item.get('restore_proof'),
             'delivery_status': item['delivery_state'],
             'error': _error(item), 'action_window': _window(action), 'recovery_window': _window(recovery_capture),
             'action_usage': summarize(action_rows), 'recovery_usage': summarize(recovery_rows),
             'measured_usage': summarize(action_rows + recovery_rows),
             'pre_clear_context': pre, 'first_post_restore_context': post,
             'observed_request_input_reduction': pre['input_tokens'] - post['input_tokens'] if pre and post else None}
    cycle['potential_no_clear_estimate'], cycle['estimate_unavailable_reason'] = _estimate(
        cycle, action, action_rows, recovery_rows, recovery_capture)
    return cycle


def _error(item):
    if not item.get('error'):
        return None
    if item['delivery_state'] == 'superseded':
        return 'clear_skipped' if item.get('clear_request') else 'retired'
    if item['restore_state'] in ('sending', 'blocked', 'unknown'):
        return 'restoration_unverified'
    if item['clear_state'] in ('sending', 'unknown'):
        return 'clear_unverified'
    return 'restoration_deferred' if item['clear_state'] == 'confirmed' else 'clear_deferred'


def report(project, data, *, revision=None, action=None):
    ledger = data.get('fox_metrics', {})
    items = sorted((item for item in data['deliveries'].values() if item['kind'] == 'boundary'),
                   key=lambda item: item['created_at'])
    owned = {item['event_id']: ([], []) for item in items}
    candidates = {}
    # Recovery owns attributable samples first. A clipped interval can still fit an action window.
    for phase, column in (('recovery', 1), ('action', 0)):
        for item in items:
            reset = item['event_id']
            for row in ledger.get(reset, {}).get(phase, {}).get('samples', ()):
                prior = candidates.get(row['id'])
                if prior is None or (prior[2]['kind'] == 'unavailable' and row['kind'] != 'unavailable'):
                    candidates[row['id']] = reset, column, row
    for reset, column, row in candidates.values():
        owned[reset][column].append(row)
    for windows in owned.values():
        for rows in windows:
            rows.sort(key=lambda row: row['at'])
    cycles, samples, recovery_samples = [], [], []
    estimated_sources = set()
    for item in items:
        reset = item['event_id']
        cycle = _cycle(project, item, ledger.get(reset, {}), owned[reset])
        if cycle['potential_no_clear_estimate'] is not None:
            source = (cycle['tool'], cycle['old_conversation_id'])
            if source in estimated_sources:
                cycle.update(potential_no_clear_estimate=None, estimate_unavailable_reason='retained_history_already_used')
            else:
                estimated_sources.add(source)
        if (revision and item['revision'] != revision) or (action and item['action'] != action):
            continue
        cycles.append(cycle)
        action_rows, recovery_rows = owned[reset]
        samples.extend(action_rows + recovery_rows)
        recovery_samples.extend(recovery_rows)
    clears = Counter(cycle['clear_status'] for cycle in cycles)
    restores = Counter(cycle['restoration_status'] for cycle in cycles)
    estimates = [cycle['potential_no_clear_estimate'] for cycle in cycles if cycle['potential_no_clear_estimate'] is not None]
    return {'project': project, 'schema_version': 1, 'measured_usage': summarize(samples),
            'recovery_usage': summarize(recovery_samples),
            'resets': {'cycles': len(cycles), 'clear_success': clears['confirmed'],
                       'clear_failed_or_unverified': sum(c['clear_status'] in ('failed', 'unknown') or (
                           c['clear_status'] == 'sending' and c['delivery_status'] == 'unknown') for c in cycles),
                       'restoration_success': restores['confirmed'],
                       'restoration_failed_or_unverified': sum(c['restoration_status'] in ('blocked', 'failed', 'unknown') or (
                           c['restoration_status'] == 'sending' and c['delivery_status'] == 'unknown') for c in cycles),
                       'clear_statuses': dict(clears), 'restoration_statuses': dict(restores)},
            'context_coverage': {'pre_clear_samples': sum(c['pre_clear_context'] is not None for c in cycles),
                                 'post_restore_samples': sum(c['first_post_restore_context'] is not None for c in cycles),
                                 'paired_samples': sum(c['observed_request_input_reduction'] is not None for c in cycles)},
            'potential_no_clear_estimate': {
                'method': 'one_request_retained_history', 'eligible_cycles': len(estimates),
                'confirmed_restorations': restores['confirmed'],
                'excluded_cycles_by_reason': dict(Counter(c['estimate_unavailable_reason'] for c in cycles
                                                          if c['estimate_unavailable_reason'])),
                'hypothetical_requests': len(estimates),
                'measured_recovery_requests': sum(e['measured_recovery_requests'] for e in estimates),
                'hypothetical_no_clear_input_tokens': sum(e['hypothetical_no_clear_input_tokens'] for e in estimates)
                if estimates else None,
                'measured_recovery_input_tokens': sum(e['measured_recovery_input_tokens'] for e in estimates)
                if estimates else None,
                'potential_input_token_reduction': sum(e['potential_input_token_reduction'] for e in estimates)
                if estimates else None},
            'cycles': cycles}


def _number(value):
    return f'{value:,}' if value is not None else 'unavailable'


def _usage_text(summary):
    fields = summary['coverage']['field_samples']
    samples = summary['coverage']['samples']
    labels = ('uncached in', 'cache-read in', 'cache-write in', 'output', 'total in')
    return ', '.join(f'{label} {_number(summary["tokens"][field])} ({fields[field]}/{samples} samples)'
                     for label, field in zip(labels, FIELDS))


def format_text(report):
    resets, context = report['resets'], report['context_coverage']
    estimate = report['potential_no_clear_estimate']
    lines = [
        f"Fox metrics for {report['project']}",
        f"Observed tokens: {_usage_text(report['measured_usage'])}",
        f"Observed recovery tokens (included above): {_usage_text(report['recovery_usage'])}",
        (f"Optional clears: {resets['clear_success']}/{resets['cycles']} completions with verified clear, "
         f"{resets['clear_failed_or_unverified']} failed or unverified"),
        (f"Historical restorations: {resets['restoration_success']} verified, "
         f"{resets['restoration_failed_or_unverified']} failed or unverified"),
        (f"Request-input coverage: {context['pre_clear_samples']} pre-clear, "
         f"{context['post_restore_samples']} first post-restore, {context['paired_samples']} paired"),
        (f"Potential no-clear input-token reduction (estimate): {_number(estimate['potential_input_token_reduction'])} "
         f"from {estimate['eligible_cycles']}/{estimate['confirmed_restorations']} verified restorations, "
         f"{estimate['hypothetical_requests']} hypothetical requests versus "
         f"{estimate['measured_recovery_requests']} observed recovery requests"),
    ]
    for cycle in report['cycles']:
        pre, post = cycle['pre_clear_context'] or {}, cycle['first_post_restore_context'] or {}
        estimated = cycle['potential_no_clear_estimate'] or {}
        lines.extend([
            '',
            (f"{cycle['revision']} {cycle['action']} ({cycle['reset_id']}) | "
             f"{cycle['fox_session'] or 'unknown Fox'} / {cycle['tool'] or 'unknown tool'} / {cycle['model'] or 'unknown model'}"),
            f"  Clear {cycle['clear_status']}, restoration {cycle['restoration_status']}"
            + (f" ({cycle['error'].replace('_', ' ')})" if cycle['error'] else ''),
            f"  Action: {_usage_text(cycle['action_usage'])}",
            f"  Recovery: {_usage_text(cycle['recovery_usage'])}",
            "  Telemetry windows: " + ", ".join(
                f"{label} {window['phase']} / {window['telemetry']}" if window else f"{label} unavailable"
                for label, window in (('action', cycle['action_window']), ('recovery', cycle['recovery_window']))),
            (f"  Observed request input: {_number(pre.get('input_tokens'))} pre-clear, "
             f"{_number(post.get('input_tokens'))} first post-restore, "
             f"{_number(cycle['observed_request_input_reduction'])} difference"),
            f"  Potential no-clear input-token reduction (estimate): "
            f"{_number(estimated.get('potential_input_token_reduction'))}"
            + (f" ({cycle['estimate_unavailable_reason'].replace('_', ' ')})" if not estimated else ''),
        ])
    return '\n'.join(lines)
