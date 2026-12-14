"""Operator controls over a Worker session: a verified stop, and a read-only view of its native output."""

import os
import signal
import time

import psutil

from agentop import ops
from agentop.core import OpsError, SessionNotFound, Sessions, read_conversation

from . import budget, hostos, meter, proc, relay

TAIL_CHARS = 500
ESCALATE_SECONDS = proc.GRACE_SECONDS + 5
POLL_SECONDS = 0.5


def request_stop(data, wid, reason, by):
    """Record the intent under the state lock. Returns the stop record; `target` still needs stopping."""
    worker = data['workers'].get(wid)
    if not worker:
        raise relay.Conflict(f'No Worker {wid}')
    reason = relay.text(reason, 'reason')
    record = {'reason': reason, 'requested_at': time.time(), 'by': by, 'round': len(worker['rounds']),
              'outcome': None, 'target': None}
    if not worker.get('controlled'):
        if worker.get('launch') in ('queued', 'replacement-pending'):
            worker.update(launch='operator-stopped', stopped=True)
            record['outcome'] = 'not-started'
        else:
            record['target'] = {'session': worker['session'], **worker.get('launch_identity', {})}
    else:
        r = legacy_round(data, worker)
        record['target'] = dict(r['identity']) if r else None
        record['outcome'] = None if r else 'not-running'
    worker['operator_stop'] = record
    meter.event(data, 'worker.operator-stop', worker=wid, reason=reason, by=by, outcome=record['outcome'],
                identity=record['target'])
    return record


def legacy_round(data, worker):
    """The running round of a Worker started by the removed headless runtime, if any."""
    rounds = budget.legacy_rounds(data)
    for item in reversed(worker['rounds']):
        r = rounds.get(item.get('reservation'))
        if r and r.get('identity') and (r['state'] == 'running' or r.get('termination_unknown')):
            return r
    return None


def identity_of(pid):
    return {'pid': pid, 'started': psutil.Process(pid).create_time(), 'boot': hostos.boot_id()}


def group_alive(identity):
    if hostos.boot_id() != identity['boot']:
        return False
    for process in psutil.process_iter(['pid', 'status']):
        try:
            if process.info['status'] != psutil.STATUS_ZOMBIE and os.getsid(process.pid) == identity['pid']:
                return True
        except (ProcessLookupError, PermissionError, psutil.NoSuchProcess):
            continue
    return False


def ownership(identity):
    """'ours', 'gone', or 'reused' when the recorded pid now names another process."""
    if not identity or 'pid' not in identity:
        return 'unknown'
    try:
        if identity_of(identity['pid']) != identity:
            return 'reused'
        return 'gone' if psutil.Process(identity['pid']).status() == psutil.STATUS_ZOMBIE else 'ours'
    except (psutil.Error, OSError):
        return 'gone'


def stop_process(identity):
    """TERM a recorded process group leader; KILL its group if it has not ended in time."""
    owner = ownership(identity)
    if owner in ('reused', 'unknown'):
        return 'identity-mismatch' if owner == 'reused' else 'unknown'
    if owner == 'ours':
        try:
            with hostos.held(identity['pid']) as send:
                # On Linux the held descriptor cannot come to name another process; elsewhere this re-check
                # narrows the reuse window to the signal itself.
                if ownership(identity) == 'ours':
                    send(signal.SIGTERM)
        except ProcessLookupError:
            pass
    elif not group_alive(identity):
        return 'not-running'
    if _ended(identity, ESCALATE_SECONDS):
        return 'terminated'
    if ownership(identity) == 'reused':
        return 'terminated'
    try:
        # Members of this session keep its ID from being reused.
        os.killpg(identity['pid'], signal.SIGKILL)
    except ProcessLookupError:
        pass
    return 'killed' if _ended(identity, ESCALATE_SECONDS) else 'still-running'


def _ended(identity, seconds):
    deadline = time.monotonic() + seconds
    while True:
        if ownership(identity) != 'ours' and (ownership(identity) == 'reused' or not group_alive(identity)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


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
    if worker.get('controlled'):
        return stop_process(record['target'])
    return stop_session(project_name, record['target'], worker['tool'])


def finish_stop(data, wid, record, outcome):
    worker = data['workers'][wid]
    record.update(outcome=outcome, observed_at=time.time())
    worker['operator_stop'] = record
    if outcome in ('terminated', 'killed', 'not-running', 'not-started'):
        worker['stopped'] = True
        if not worker.get('controlled') or worker.get('launch') != 'legacy-retired':
            worker['launch'] = 'operator-stopped'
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
        raise relay.Conflict(f'No Worker {wid}')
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
        raise relay.Conflict(f'{wid} has no output yet')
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
        data = relay.load(project_name)
        worker = data['workers'][wid]
        try:
            messages, source = read_output(data, wid)
        except (relay.Conflict, OSError) as exc:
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
