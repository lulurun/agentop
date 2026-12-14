"""Structured provider turns: versioned capabilities, input receipts, turn lifecycle and native interrupt.

Only provider events and the provider's own history move a turn; quiet time and screen text never do.
"""

import hashlib
import json
import os
import signal
import stat
import time
import uuid

import psutil

from .meter import event

VERSION = 1
# How long an interrupted provider has to say how its turn ended before its processes are terminated.
INTERRUPT_SECONDS = 2
HISTORY_LIMIT = 64 * 1024 * 1024
TERMINAL = ('completed', 'error', 'cancelled', 'disconnected')
_ORDER = {'submitted': 0, 'accepted': 1, 'busy': 2}
_INTERRUPTED = '[Request interrupted by user'

# 'native': a structured provider message. 'history': the provider's own saved conversation.
# 'process': a signal or exit status. 'screen': terminal text and timing. 'none': not available.
CAPABILITIES = {
    ('codex', 'exec'): {
        'level': 'native', 'identity': 'native thread; history turn', 'submit': 'stdin, one input per process',
        'receipt': 'history', 'start': 'native', 'terminal': 'native; history for an interrupt',
        'interrupt': 'process (SIGINT), confirmed by history', 'resume': 'native', 'reconnect': 'none',
        'replay': 'none', 'admission': 'none', 'children': 'history', 'usage': 'native and history',
    },
    ('claude', 'print'): {
        'level': 'native', 'identity': 'native session and input UUID', 'submit': 'stream-json input',
        'receipt': 'native', 'start': 'native', 'terminal': 'native', 'interrupt': 'native control request',
        'resume': 'native', 'reconnect': 'none', 'replay': 'native echo of a submitted input', 'admission': 'none',
        'children': 'history', 'usage': 'history',
    },
    **{(tool, 'interactive'): {
        'level': 'degraded', 'identity': 'history conversation', 'submit': 'screen paste', 'receipt': receipt,
        'start': start, 'terminal': start, 'interrupt': 'none', 'resume': 'native CLI resume', 'reconnect': 'none',
        'replay': 'none', 'admission': 'none', 'children': children, 'usage': usage,
    } for tool, receipt, start, children, usage in (
        ('codex', 'history', 'hooks and screen', 'history', 'history'),
        ('claude', 'history', 'hooks and screen', 'history', 'history'),
        ('antigravity', 'history, unverified', 'screen', 'none', 'none'),
    )},
}
HEADLESS_MODES = {'codex': 'exec', 'claude': 'print'}


def capabilities(tool, mode):
    found = CAPABILITIES.get((tool, mode))
    return {'version': VERSION, 'provider': tool, 'mode': mode,
            **(found or {'level': 'unsupported'})}


def input_id(rid, effect):
    """Stable for one round's input, so a recovered record names the same submission."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'agentop-relay:{rid}:{effect}'))


def begin(data, r, tool, prompt):
    """The durable intent, recorded before anything is written to the provider."""
    earlier = [v for v in _rounds(data) if v.get('worker') == r['worker'] and v['id'] != r['id'] and 'native' in v]
    r['native'] = {
        'capabilities': VERSION, 'provider': tool, 'mode': HEADLESS_MODES[tool], 'generation': len(earlier) + 1,
        'effect': r['effect'], 'input_id': input_id(r['id'], r['effect']),
        'input_sha256': hashlib.sha256(prompt.encode()).hexdigest(), 'thread': None, 'turn_id': None,
        'receipt': 'submitted', 'receipt_source': None, 'phase': 'submitted', 'terminal_source': None,
        'interrupt': None, 'result_seen': False, 'anomalies': [],
    }
    return r['native']


def _rounds(data):
    return [*data.get('supervised', {}).values(), *data.get('budget_reservations', {}).values()]


def frame(tool, prompt, identity):
    """The bytes which submit `prompt` on stdin."""
    if tool == 'codex':
        return prompt.encode()
    return (json.dumps({'type': 'user', 'uuid': identity, 'session_id': '', 'parent_tool_use_id': None,
                        'message': {'role': 'user', 'content': [{'type': 'text', 'text': prompt}]}}) + '\n').encode()


def interrupt_frame(rid):
    return (json.dumps({'type': 'control_request', 'request_id': f'relay-interrupt-{rid}',
                        'request': {'subtype': 'interrupt'}}) + '\n').encode()


def signal_interrupt(root_pid, launcher):
    """SIGINT to the provider itself: the direct children of the in-sandbox launcher."""
    try:
        descendants = psutil.Process(root_pid).children(recursive=True)
    except psutil.Error:
        return False
    sent = False
    for process in descendants:
        try:
            if process.name() == 'bwrap' or launcher not in process.cmdline():
                continue
            for child in process.children():
                os.kill(child.pid, signal.SIGINT)
                sent = True
        except (psutil.Error, ProcessLookupError, PermissionError):
            continue
    return sent


def request_interrupt(data, r, method):
    turn = r.get('native')
    if not turn or turn['interrupt'] or turn['phase'] in TERMINAL:
        return False
    turn['interrupt'] = {'requested_at': time.time(), 'method': method}
    _event(data, r, 'turn.interrupt-requested', method=method)
    return True


def _event(data, r, kind, **fields):
    turn = r['native']
    event(data, kind, reservation=r['id'], worker=r['worker'], round=r['round'], effect=turn['effect'],
          provider=turn['provider'], generation=turn['generation'], input_id=turn['input_id'],
          thread=turn['thread'], turn_id=turn['turn_id'], **fields)


def _anomaly(turn, text):
    if text not in turn['anomalies'] and len(turn['anomalies']) < 10:
        turn['anomalies'].append(text)


def _advance(data, r, phase):
    turn = r['native']
    if turn['phase'] in _ORDER and _ORDER[phase] > _ORDER[turn['phase']]:
        turn['phase'] = phase
        _event(data, r, f'turn.{"accepted" if phase == "accepted" else "started"}')


def _finish(data, r, phase, source):
    """The first terminal the provider reports stays; Relay's own inference yields to it."""
    turn = r['native']
    if turn['phase'] in TERMINAL:
        if turn['terminal_source'] != 'relay':
            if turn['phase'] != phase and source != 'relay':
                _anomaly(turn, f'{source} later reported {phase}')
            return
        if source == 'relay':
            return
    turn.update(phase=phase, terminal_source=source)
    kind = {'error': 'failed'}.get(phase, phase)
    _event(data, r, f'turn.{kind}', source=source,
           interrupted=bool(turn['interrupt']))


def acknowledge(data, r, source):
    """The provider holds this input. Recorded once, however many events say so."""
    turn = r['native']
    if turn['receipt'] == 'acknowledged':
        return
    turn.update(receipt='acknowledged', receipt_source=source)
    message = data['messages'].get(turn['effect'])
    if not message or message.get('submission') == 'acknowledged':
        return
    receipt = {'kind': f'provider-{source}', 'id': turn['input_id'], 'worker': r['worker'], 'round': r['round'],
               'thread': turn['thread'], 'turn_id': turn['turn_id']}
    message.update(state='sent', submission='acknowledged', receipt=receipt)
    message.setdefault('sent_at', time.time())
    event(data, 'message.acknowledged', effect=message['id'], receipt=receipt)


def observe(data, r, item):
    """Apply one provider stdout event. Safe to repeat and to receive out of order."""
    turn = r.get('native')
    if not turn:
        return
    kind = item.get('type')
    if turn['provider'] == 'codex':
        if kind == 'thread.started':
            turn['thread'] = turn['thread'] or item.get('thread_id')
            _advance(data, r, 'accepted')
        elif kind == 'turn.started' or isinstance(kind, str) and kind.startswith('item.'):
            _advance(data, r, 'busy')
        elif kind == 'turn.completed':
            _finish(data, r, 'completed', 'provider')
        elif kind == 'turn.failed':
            _finish(data, r, 'error', 'provider')
        elif kind == 'error':
            # Also used for retries the provider recovers from, so it ends nothing.
            _anomaly(turn, 'provider reported an error event')
        return
    identity = turn['input_id']
    if kind == 'system' and item.get('subtype') == 'init':
        turn['thread'] = turn['thread'] or item.get('session_id')
    elif kind == 'command_lifecycle' and item.get('command_uuid') == identity:
        if item.get('state') == 'queued':
            if turn['receipt'] == 'submitted':
                turn['receipt'] = 'accepted'
            _advance(data, r, 'accepted')
        elif item.get('state') == 'started':
            acknowledge(data, r, 'lifecycle')
            _advance(data, r, 'busy')
        # 'cancelled' follows API failures too, so only the result says how the turn ended.
    elif kind == 'user' and item.get('uuid') == identity and item.get('isReplay'):
        turn['thread'] = turn['thread'] or item.get('session_id')
        acknowledge(data, r, 'replay')
    elif kind == 'assistant':
        _advance(data, r, 'busy')
    elif kind == 'result':
        turn['result_seen'] = True
        answered = item.get('user_message_uuid')
        if answered and answered != identity:
            _anomaly(turn, 'a result for another input was ignored')
            return
        if answered:
            acknowledge(data, r, 'result')
        aborted = str(item.get('terminal_reason', '')).startswith('aborted')
        if aborted or turn['interrupt'] and item.get('subtype') == 'error_during_execution':
            _finish(data, r, 'cancelled', 'provider')
        else:
            _finish(data, r, 'error' if item.get('is_error') else 'completed', 'provider')


def _history_records(root, thread):
    """Records of the saved conversations below `root`, which the Worker can write: no link is followed."""
    # The Worker can replace its provider folders, but not the home they are mounted in.
    if root.is_symlink() or root.parent.is_symlink():
        return
    for folder, _, files in os.walk(root):
        for name in files:
            if not name.endswith('.jsonl') or thread and thread not in name:
                continue
            try:
                fd = os.open(os.path.join(folder, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > HISTORY_LIMIT:
                        continue
                    for line in stream:
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(item, dict):
                            yield item
            except OSError:
                continue


def _texts(content):
    if isinstance(content, str):
        return content
    return ''.join(b.get('text', '') for b in content if isinstance(b, dict)) if isinstance(content, list) else ''


def recover(data, r, root):
    """Rebuild the receipt and the terminal outcome from the provider's saved history."""
    turn = r.get('native')
    if not turn:
        return
    codex = turn['provider'] == 'codex'
    prompt = None
    for item in _history_records(root, turn['thread']):
        if codex:
            payload = item.get('payload') if item.get('type') == 'event_msg' else None
            if not isinstance(payload, dict):
                continue
            kind, found = payload.get('type'), payload.get('item')
            if kind == 'item_completed' and isinstance(found, dict) and found.get('type') == 'UserMessage':
                text = _texts(found.get('content'))
            elif kind == 'user_message':
                text = str(payload.get('message'))
            else:
                if turn['turn_id'] and payload.get('turn_id') == turn['turn_id']:
                    if kind == 'turn_aborted':
                        _finish(data, r, 'cancelled', 'history')
                    elif kind == 'task_complete':
                        _finish(data, r, 'error' if payload.get('error') else 'completed', 'history')
                continue
            if hashlib.sha256(text.encode()).hexdigest() == turn['input_sha256']:
                turn['turn_id'] = payload.get('turn_id') or turn['turn_id']
                acknowledge(data, r, 'history')
        elif item.get('type') == 'user':
            if item.get('uuid') == turn['input_id']:
                prompt = item.get('promptId')
                turn['turn_id'] = turn['turn_id'] or prompt
                acknowledge(data, r, 'history')
            elif (prompt and item.get('promptId') == prompt
                  and _texts((item.get('message') or {}).get('content')).startswith(_INTERRUPTED)):
                _finish(data, r, 'cancelled', 'history')


def settle(data, r, root):
    """The provider process is gone: recover what history proves and leave the rest unknown."""
    turn = r.get('native')
    if not turn:
        return
    if turn['receipt'] != 'acknowledged' or turn['phase'] not in TERMINAL or turn['terminal_source'] == 'relay':
        recover(data, r, root)
    if turn['phase'] not in TERMINAL:
        _finish(data, r, 'cancelled' if r.get('stop') else 'disconnected', 'relay')
    if turn['receipt'] != 'acknowledged' and turn['receipt'] != 'uncertain':
        turn['receipt'] = 'uncertain'
        message = data['messages'].get(turn['effect'])
        if message and message['state'] in ('sending', 'sent') and message.get('submission') != 'acknowledged':
            message.update(state='uncertain', submission='uncertain')
            event(data, 'message.uncertain', effect=message['id'], worker=r['worker'], round=r['round'])


def report(data, roles, history):
    """What each role and Worker transport can prove, and how every supervised turn stands."""
    workers = {}
    for r in _rounds(data):
        turn = r.get('native')
        worker = data['workers'].get(r['worker'])
        if turn and worker and (history or worker['status'] == 'open'):
            workers.setdefault(r['worker'], []).append({'round': r['round'], **turn})
    used = {(w['tool'], HEADLESS_MODES[w['tool']]) for w in data['workers'].values() if w.get('controlled')}
    used |= {(w['tool'], 'interactive') for w in data['workers'].values() if not w.get('controlled')}
    used |= {(entry['tool'], 'interactive') for entry in roles.values()}
    return {'version': VERSION,
            'roles': {name: capabilities(entry['tool'], 'interactive') for name, entry in roles.items()},
            'providers': [capabilities(*key) for key in sorted(used)],
            'turns': workers}
