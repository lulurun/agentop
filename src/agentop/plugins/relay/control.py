"""Operator controls over a Worker session: a verified stop, and a read-only view of its native output."""

import time

from agentop import ops
from agentop.core import OpsError, SessionNotFound, Sessions, read_conversation

from . import errors, meter, proc, records, store, worker_launch

TAIL_CHARS = 500
POLL_SECONDS = 0.5


def request_stop(data, wid, reason, by):
    """Record the intent under the state lock. Returns the stop record; `target` still needs stopping."""
    worker = data['workers'].get(wid)
    if not worker:
        raise errors.Conflict(f'No Worker {wid}')
    reason = records.text(reason, 'reason')
    record = {'reason': reason, 'requested_at': time.time(), 'by': by, 'round': len(worker['rounds']),
              'outcome': None, 'target': None}
    if worker.get('launch') in ('queued', 'replacement-pending'):
        worker_launch.stop(worker, 'operator')
        record['outcome'] = 'not-started'
    elif worker.get('launch') == 'starting':
        # Its launcher stops what it starts, or starts nothing; until then the Worker is not stopped.
        record['outcome'] = 'stopping'
    else:
        record['target'] = {'session': worker['session'], **worker.get('launch_identity', {})}
    worker['operator_stop'] = record
    meter.event(data, 'worker.operator-stop', worker=wid, reason=reason, by=by, outcome=record['outcome'],
                identity=record['target'])
    return record


def stop_session(project_name, target, tool):
    """Stop only the exact session the Worker was started as."""
    try:
        session = Sessions.get(target['session'])
        if (session.pid, session.started_at, session.project, session.tool) != (
                target.get('pid'), target.get('started_at'), project_name, tool):
            return 'identity-mismatch'
        ops.stop_session(target['session'], project=project_name)
        return 'terminated'
    except SessionNotFound:
        return 'not-running'
    except (OpsError, OSError):
        return 'unknown'


def stop(project_name, worker, record):
    if not record['target']:
        return record['outcome']
    return stop_session(project_name, record['target'], worker['tool'])


def finish_stop(data, wid, record, outcome):
    worker = data['workers'][wid]
    record.update(outcome=outcome, observed_at=time.time())
    worker['operator_stop'] = record
    if outcome in ('terminated', 'not-running', 'not-started'):
        worker_launch.stop(worker, 'operator')
    meter.event(data, 'worker.operator-stopped', worker=wid, outcome=outcome)


def conversation_of(data, worker):
    """The Worker's own conversation ID: recorded at start, else the one its latest delivery reached."""
    if worker.get('conversation'):
        return worker['conversation']
    sent = [m.get('conversation') for m in data['messages'].values()
            if m.get('worker') == worker['id'] and m.get('target') == worker['session'] and m.get('conversation')]
    return sent[-1] if sent else None


def read_output(data, wid):
    """(messages, source) through the generic read of the Worker's session or its saved transcript."""
    worker = data['workers'].get(wid)
    if not worker:
        raise errors.Conflict(f'No Worker {wid}')
    try:
        session = Sessions.get(worker['session'])
        if session.project == worker['project'] and session.tool == worker['tool']:
            found = session.messages()
            if found is not None:
                return found, 'live session'
    except (OpsError, OSError):
        pass
    conversation = conversation_of(data, worker)
    if not conversation:
        raise errors.Conflict(f'{wid} has no output yet')
    return read_conversation(worker['tool'], conversation), 'saved transcript'


def render(message, *, raw=False):
    text = proc.printable(f'{message.role}: {message.text}')
    if raw or len(text) <= TAIL_CHARS:
        return text
    # A cut message says so, rather than passing for the whole of it.
    return f'{text[:TAIL_CHARS]} [cut: {len(text) - TAIL_CHARS} more characters; --raw shows the whole message]'


def label(worker, source):
    return {'worker': worker['id'], 'round': len(worker['rounds']), 'current_round': len(worker['rounds']),
            'state': worker.get('launch'), 'worker_status': worker['status'], 'source': source}


def header(view):
    return (f'== {view["worker"]} round {view["round"]} of {view["current_round"]} '
            f'[{view["source"]}; launch {view["state"]}; Worker {view["worker_status"]}] ==')


def tail(data, wid, count=40, *, raw=False):
    """A read of the recorded output: nothing is sent to the Worker. Returns (view, messages read)."""
    messages, source = read_output(data, wid)
    lines = [render(m, raw=raw) for m in messages]
    shown = lines[-count:] if count else lines
    warnings = [f'truncated: only the last {len(shown)} messages are shown'] if len(shown) < len(lines) else []
    view = label(data['workers'][wid], source)
    return {**view, 'read_only': True, 'warnings': warnings, 'lines': shown}, len(messages)


def follow(project_name, wid, offset, emit, *, raw=False, number=None, warn=None):
    """Print new messages until the Worker is closed or its session is gone; announce a replaced transcript."""
    warn = warn or (lambda text: emit(f'WARNING: {text}'))
    while True:
        data = store.load(project_name)
        worker = data['workers'][wid]
        try:
            messages, source = read_output(data, wid)
        except (errors.Conflict, OSError) as exc:
            warn(f'lost the output of {wid} ({exc}); nothing more can be shown')
            return
        if len(messages) < offset:
            warn(f'the transcript of {wid} shrank or was replaced; continuing from its new end, '
                 'earlier messages may be missing')
            offset = len(messages)
        for message in messages[offset:]:
            emit(render(message, raw=raw))
        offset = len(messages)
        if worker['status'] != 'open' or source != 'live session':
            emit(f'== {wid} output ends ({source}); Worker {worker["status"]} ==')
            return
        time.sleep(POLL_SECONDS)
