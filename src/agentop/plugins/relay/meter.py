"""Incremental provider usage and attribution for Relay."""

import hashlib
import json
import re
import time
import uuid
from collections import defaultdict

from zstandard import ZstdError

from agentop.harnesses import session_files
from agentop.harnesses.usage import count

FORMULA = 'input-minus-cache-read-plus-output/v1'
FIELDS = ('input', 'cache_read', 'cache_creation', 'output', 'noncached')
MARKER = re.compile(r'^\[relay message ([0-9a-f]+)\](?:\n|$)')
CODEX_FIELDS = {'input': 'input_tokens', 'cache_read': 'cached_input_tokens',
                'cache_creation': 'cache_write_input_tokens', 'output': 'output_tokens'}
CLAUDE_FIELDS = {'input': 'input_tokens', 'cache_read': 'cache_read_input_tokens',
                 'cache_creation': 'cache_creation_input_tokens', 'output': 'output_tokens'}


def identity(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def event(data, kind, **fields):
    data['events'].append({'id': uuid.uuid4().hex, 'at': time.time(), 'kind': kind, **fields})


def state(data):
    ledger = data.setdefault('usage_v1', {})
    for key in ('epochs', 'threads', 'streams', 'rows', 'coverage'):
        ledger.setdefault(key, {})
    return ledger


def anchor(data, session, tool, role, plan, *, at=None, action=None, attempt=None, thread=None):
    now = time.time() if at is None else at
    record = state(data)['epochs'].setdefault(session, {
        'session': session, 'tool': tool, 'role': role, 'action': action,
        'attempt': attempt, 'plans': [], 'threads': [], 'started_at': now,
    })
    if not record['plans'] or (record['plans'][-1]['plan'] != plan and now >= record['plans'][-1]['at']):
        record['plans'].append({'at': now, 'plan': plan})
    if thread and thread not in record['threads']:
        record['threads'].append(thread)
    return record


def mapping(value):
    return value if isinstance(value, dict) else {}


def tokens(tool, raw):
    raw = mapping(raw)
    fields = CODEX_FIELDS if tool == 'codex' else CLAUDE_FIELDS
    result = {field: count(raw.get(name)) for field, name in fields.items()}
    if tool == 'claude':
        inputs = [result[k] for k in ('input', 'cache_read', 'cache_creation')]
        result['input'] = sum(inputs) if None not in inputs else None
    return normalize(result)


def normalize(result):
    i, c, o = (result.get(k) for k in ('input', 'cache_read', 'output'))
    if i is not None and c is not None and c > i:
        result.update(input=None, cache_read=None)
    result['noncached'] = i - c + o if None not in (i, c, o) and c <= i else None
    return result


def codex_delta(cursor, total, last, at):
    previous = cursor.get('total')
    if (total and previous is not None and total == previous
            and any(count(last.get(v)) != 0 for v in ('input_tokens', 'cached_input_tokens', 'output_tokens'))):
        return None
    reset = previous and any(count(total.get(k)) is not None and count(v) is not None
                             and total[k] < v for k, v in previous.items())
    if not total:
        return normalize({k: count(last.get(v)) for k, v in CODEX_FIELDS.items()})
    cursor.update(total=total, total_at=at)
    if reset:
        return {k: None for k in FIELDS}
    result = {}
    for field, key in CODEX_FIELDS.items():
        n, l = count(total.get(key)), count(last.get(key))
        p = count((previous or {}).get(key))
        delta = n - p if None not in (n, p) else None
        if delta is None and n == l:
            delta = l
        result[field] = delta if l is None or delta == l else None
    return normalize(result)


def codex_meta(record):
    if record.get('type') != 'session_meta':
        return None
    p = mapping(record.get('payload'))
    sub = mapping(mapping(p.get('source')).get('subagent'))
    spawn = mapping(sub.get('thread_spawn'))
    return p.get('id'), {
        'parent': p.get('parent_thread_id') or spawn.get('parent_thread_id') or spawn.get('parentThreadId'),
        'parent_turn': p.get('parent_turn_id') or spawn.get('parent_turn_id'),
        'born': session_files.transcript_timestamp(record.get('timestamp') or p.get('timestamp')),
        'fork': p.get('subagent_history_start_ordinal'),
    }


def locate(data, tool, thread, meta, at, effect, turn, start=None, *, seen=()):
    if thread in seen:
        return None
    if meta.get('parent'):
        parent = meta['parent']
        info = data['usage_v1']['threads'].get(identity(tool, meta['scope'], parent), {})
        parent_turn = meta.get('parent_turn')
        effect = info.get('turn_effects', {}).get(parent_turn)
        return locate(data, tool, parent, {**info, 'scope': meta['scope']},
                      meta.get('born'), effect, parent_turn, seen=(*seen, thread))
    epochs = [e for e in state(data)['epochs'].values()
              if e['tool'] == tool and thread in e['threads'] and at is not None and e['started_at'] <= at
              and e.get('thread_scopes', {}).get(thread, meta['scope']) == meta['scope']
              and (e.get('ended_at') is None or at < e['ended_at'])]
    if not epochs:
        return None
    e = max(epochs, key=lambda v: v['started_at'])
    message = data['messages'].get(effect, {})
    if message.get('session') != e['session']:
        message = {}
    edges = [edge for edge in e['plans'] if edge['at'] <= at]
    if not edges:
        return None
    pid = message['plan'] if 'plan' in message else edges[-1]['plan']
    if start is not None and start < edges[-1]['at'] and not message:
        return None
    worker = data['workers'].get(e['attempt'], {})
    round_number = None
    if e.get('controlled'):
        round_number = e.get('round')
    elif worker:
        rounds = worker['rounds']
        if (message.get('worker') == e['attempt'] and message.get('target') == e['session']
                and (start is None or (message.get('sending_at') is not None and start >= message['sending_at']))):
            round_number = message.get('round')
        else:
            for candidate in rounds:
                if candidate.get('sent_at', float('inf')) <= at:
                    round_number = candidate['round']
            if round_number != 1 or (start is not None and start < rounds[0]['sent_at']):
                round_number = None
    action = e['action']
    if not worker and message:
        question = data['questions'].get(message.get('question'), {})
        if question.get('plan') == pid:
            action = question.get('action')
    return {'plan': pid, 'action': action, 'attempt': e['attempt'], 'role': e['role'],
            'round': round_number, 'session': e['session']}


def record(data, *, tool, scope, thread, request, at, turn, effect, values, source, start=None,
           covers_turn=False, assignment=None, aliases=()):
    ledger = state(data)
    meta = ledger['threads'].get(identity(tool, scope, thread), {})
    if at is not None and not meta.get('parent'):
        bindings = [e['started_at'] for e in ledger['epochs'].values()
                    if e['tool'] == tool and thread in e['threads']]
        if bindings and at < min(bindings):
            return
    key = identity(tool, scope, thread, request)
    previous = ledger['rows'].get(key)
    assignment = assignment or locate(data, tool, thread, {**meta, 'scope': scope}, at, effect, turn, start)
    row = {'id': key, 'tool': tool, 'account_scope': scope, 'thread': thread, 'request': request, 'at': at,
           'interval_start': start, 'turn': turn, 'effect': effect, 'tokens': values, 'source': source,
           'assignment': assignment, 'covers_turn': covers_turn, 'aliases': list(aliases)}
    if previous:
        if previous['source'] == 'native' and source != 'native':
            return
        row['assignment'] = previous['assignment'] or assignment
        row['at'] = previous['at'] if previous['at'] is not None else at
    if previous != row:
        ledger['rows'][key] = row
        event(data, 'usage.reconciled' if previous else 'usage.observed', usage=key, **(row['assignment'] or {}))


def marker(data, cursor, meta, text):
    match = MARKER.match(text) if isinstance(text, str) else None
    effect = match[1] if match else None
    message = data['messages'].get(effect, {})
    expected = message.get('payload_sha256')
    if not message.get('session') or (expected and hashlib.sha256(text.encode()).hexdigest() != expected):
        effect = None
    cursor['effect'] = effect
    if cursor.get('turn') and effect:
        meta.setdefault('turn_effects', {})[cursor['turn']] = effect


def codex_row(data, scope, thread, meta, cursor, ordinal, item):
    payload = mapping(item.get('payload'))
    kind = payload.get('type')
    at = session_files.transcript_timestamp(item.get('timestamp'))
    if kind in ('task_started', 'turn_started') or item.get('type') == 'turn_context':
        turn = payload.get('turn_id') or payload.get('id')
        if turn and turn != cursor.get('turn'):
            cursor.update(turn=turn, effect=meta.get('turn_effects', {}).get(turn))
    if kind == 'user_message':
        marker(data, cursor, meta, payload.get('message'))
    if kind != 'token_count':
        return
    info = payload.get('info')
    if not isinstance(info, dict):
        return
    total, last = (mapping(info.get(k)) for k in ('total_token_usage', 'last_token_usage'))
    inherited = meta.get('fork')
    start = cursor.get('total_at') if not last else None
    values = codex_delta(cursor, total, last, at)
    if (values is None or (type(inherited) is int and ordinal <= inherited)
            or (meta.get('born') is not None and at is not None and at < meta['born'])):
        return
    request = payload.get('request_id') or info.get('request_id')
    turn = payload.get('turn_id') or info.get('turn_id') or cursor.get('turn')
    effect = meta.get('turn_effects', {}).get(turn)
    if turn == cursor.get('turn'):
        effect = effect or cursor.get('effect')
    if not request and values['noncached'] == 0 and 'last_zero_turn' in cursor and turn == cursor['last_zero_turn']:
        return
    if values['noncached'] == 0:
        cursor['last_zero_turn'] = turn
    record(data, tool='codex', scope=scope, thread=thread, request=request or f'interval:{ordinal}', at=at,
           turn=turn, effect=effect, values=values, source='rollout', start=start)


def claude_row(data, scope, thread, meta, cursor, ordinal, item):
    kind = item.get('type')
    if kind == 'user' and not item.get('isSidechain'):
        msg = mapping(item.get('message'))
        content = msg.get('content')
        if isinstance(content, list):
            content = next((b.get('text') for b in content if isinstance(b, dict) and b.get('type') == 'text'), None)
            if content is None:
                return
        if isinstance(content, str):
            cursor['turn'] = item.get('promptId') or item.get('uuid')
            marker(data, cursor, meta, content)
    if kind != 'assistant':
        return
    msg = mapping(item.get('message'))
    if msg.get('model') == '<synthetic>':
        return
    at = session_files.transcript_timestamp(item.get('timestamp'))
    request = msg.get('id')
    parent_call = item.get('parent_tool_use_id') or item.get('parentToolUseId')
    agent = item.get('agentId') or parent_call
    ledger = state(data)
    if item.get('isSidechain') and agent and not meta.get('parent'):
        child = f'{thread}/agent-{agent}'
        meta = ledger['threads'].setdefault(identity('claude', scope, child), {
            'parent': thread, 'parent_turn': cursor.get('turn'), 'born': at,
        })
        thread = child
    if meta.get('parent'):
        if meta.get('born') is None:
            meta['born'] = at
        if parent_call:
            meta['parent_tool_use_id'] = parent_call
            parent = ledger.get('claude_tools', {}).get(identity(scope, parent_call))
            if parent and parent['thread'] != thread:
                meta.update(parent=parent['thread'], parent_turn=parent['turn'], born=parent['at'])
    contents = msg.get('content')
    for block in contents if isinstance(contents, list) else ():
        if isinstance(block, dict) and block.get('type') == 'tool_use' and block.get('id'):
            ledger.setdefault('claude_tools', {})[identity(scope, block['id'])] = {
                'thread': thread, 'turn': cursor.get('turn'), 'at': at,
            }
    raw = mapping(msg.get('usage'))
    provider_id = request if isinstance(request, str) and request else item.get('uuid') or f'interval:{ordinal}'
    stream = ledger['streams'].setdefault(identity('claude', scope, thread, provider_id), {})
    stream.update({k: v for k, v in raw.items() if count(v) is not None})
    turn = item.get('promptId') or cursor.get('turn')
    effect = meta.get('turn_effects', {}).get(turn)
    if turn == cursor.get('turn'):
        effect = effect or cursor.get('effect')
    record(data, tool='claude', scope=scope, thread=thread, request=provider_id, at=at,
           turn=turn, effect=effect, values=tokens('claude', stream), source='transcript')


def read_file(data, tool, scope, thread, path):
    ledger = state(data)
    key = identity(tool, scope, thread)
    meta = ledger['threads'][key]
    cursor = ledger['streams'].setdefault(key, {})
    parser = codex_row if tool == 'codex' else claude_row
    try:
        stat = path.stat()
        physical = [stat.st_dev, stat.st_ino]
        if session_files.transcript_compressed(path):
            if cursor.get('compressed') == [*physical, stat.st_size, stat.st_mtime_ns]:
                return 'observed'
            for ordinal, item in enumerate(session_files.transcript_records(path), 1):
                if ordinal > cursor.get('ordinal', 0):
                    parser(data, scope, thread, meta, cursor, ordinal, item)
                    cursor['ordinal'] = ordinal
            cursor['compressed'] = [*physical, stat.st_size, stat.st_mtime_ns]
            return 'observed'
        offset, ordinal = cursor.get('offset', 0), cursor.get('ordinal', 0)
        with path.open('rb') as file:
            if offset:
                # Validate the last consumed line after a move, copy, or log replacement.
                start = cursor['tail_offset']
                file.seek(start)
                if hashlib.sha256(file.read(offset - start)).hexdigest() != cursor['tail']:
                    return 'transcript_replaced'
            file.seek(offset)
            while (line := file.readline()).endswith(b'\n'):
                ordinal += 1
                try:
                    item = json.loads(line)
                except ValueError:
                    item = None
                    meta['malformed'] = True
                if isinstance(item, dict):
                    parser(data, scope, thread, meta, cursor, ordinal, item)
                cursor.update(offset=file.tell(), ordinal=ordinal, physical=physical, tail_offset=offset,
                              tail=hashlib.sha256(line).hexdigest())
                offset = cursor['offset']
    except (OSError, ValueError, ZstdError):
        return 'unreadable_transcript'
    if meta.get('malformed'):
        return 'malformed_transcript'
    return 'partial_transcript' if line else 'observed'


def reconcile(data):
    for row in list(state(data)['rows'].values()):
        if row['assignment'] and (row['assignment']['round'] is not None or row['assignment']['attempt'] is None):
            continue
        meta = state(data)['threads'].get(identity(row['tool'], row['account_scope'], row['thread']), {})
        effect = row['effect'] or meta.get('turn_effects', {}).get(row['turn'])
        resolved = locate(data, row['tool'], row['thread'], {**meta, 'scope': row['account_scope']},
                          row['at'], effect, row['turn'], row['interval_start'])
        if resolved and resolved != row['assignment']:
            row['assignment'] = resolved
            event(data, 'usage.reconciled', usage=row['id'], **resolved)


def effective_rows(data):
    rows = list(data.get('usage_v1', {}).get('rows', {}).values())
    # An exec total covers its thread up to when it was seen, not the rounds which resume it later.
    native_until = {}
    for r in rows:
        if r['source'] == 'native' and r['covers_turn'] and r['request'].startswith('exec:'):
            key = r['tool'], r['account_scope'], r['thread']
            native_until[key] = max(native_until.get(key, 0), r['at'])
    covered = {(r['tool'], r['account_scope'], r['thread'], r['turn']) for r in rows
               if r['source'] == 'native' and r['covers_turn'] and r['turn']}
    aliases = {identity(r['tool'], r['account_scope'], r['thread'], alias) for r in rows
               if r['source'] == 'native' for alias in r['aliases']}
    return [r for r in rows if r['source'] == 'native' or (r['id'] not in aliases
            and (r['tool'], r['account_scope'], r['thread'], r['turn']) not in covered
            and (r['at'] or 0) > native_until.get((r['tool'], r['account_scope'], r['thread']), -1))]


def descendants(sources, roots):
    tree = set(roots)
    while True:
        children = {s['thread'] for s in sources if s.get('parent') in tree} - tree
        if not children:
            return tree - set(roots)
        tree.update(children)


def summarize(rows):
    fields = {k: [r['tokens'][k] for r in rows if r['tokens'].get(k) is not None] for k in FIELDS}
    return {'tokens': {k: sum(v) if v else None for k, v in fields.items()},
            'coverage': {'samples': len(rows), 'measured': {k: len(v) for k, v in fields.items()},
                         'unknown': {k: len(rows) - len(v) for k, v in fields.items()}}}


def report(data, *, provenance=False):
    rows = effective_rows(data)
    plans = list(data['plans'].values())
    dimensions = {'plans': ('plan',), 'actions': ('plan', 'action'), 'roles': ('plan', 'role'),
                  'attempts': ('plan', 'action', 'attempt'), 'rounds': ('plan', 'action', 'attempt', 'round')}
    result = {'formula': FORMULA, 'total': summarize(rows), 'unallocated': [],
              'plan_only': [{'plan': p['id'], **summarize([
                  r for r in rows if r['assignment'] and r['assignment']['plan'] == p['id'] and r['assignment']['action'] is None
              ])} for p in plans],
              'sources': data.get('usage_v1', {}).get('coverage', {})}
    for r in rows:
        if not r['assignment'] or r['assignment']['plan'] is None or (
                r['assignment']['attempt'] is not None and r['assignment']['round'] is None):
            result['unallocated'].append(r['id'])
    workers = list(data['workers'].values())
    seeds = {
        'plans': [(p['id'],) for p in plans],
        'actions': [(p['id'], a['id']) for p in plans for m in p['milestones'] for a in m['actions']],
        'roles': [(p['id'], role) for p in plans for role in ('paxton', 'fox', 'worker', 'consult')],
        'attempts': [(w['plan'], w.get('action'), w['id']) for w in workers],
        'rounds': [(w['plan'], w.get('action'), w['id'], r['round']) for w in workers for r in w['rounds']],
    }
    for dimension, keys in dimensions.items():
        groups = defaultdict(list, {seed: [] for seed in seeds[dimension]})
        for row in rows:
            a = row['assignment']
            if a and all(a[k] is not None or (k == 'action' and dimension in ('attempts', 'rounds')) for k in keys):
                groups[tuple(a[k] for k in keys)].append(row)
        result[dimension] = [{**dict(zip(keys, key)), **summarize(group)} for key, group in groups.items()]
    result['provenance'] = {source: sum(r['source'] == source for r in rows)
                            for source in ('native', 'rollout', 'transcript')}
    if provenance:
        result['rows'] = rows
    return result
