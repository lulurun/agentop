"""Operator controls over a running Worker: a verified, bounded stop and a read-only view of its output."""

import json
import os
import signal
import time

import psutil

from agentop import ops
from agentop.core import OpsError, SessionNotFound, Sessions

from . import budget, controlled, meter, proc, relay

TAIL_BYTES = 1024 * 1024
ESCALATE_SECONDS = proc.GRACE_SECONDS + 5


def request_stop(data, wid, reason, by):
    """Record the intent under the state lock. Returns the stop record; `target` still needs stopping."""
    worker = data['workers'].get(wid)
    if not worker or worker['coordinator'] != 'fox':
        raise relay.Conflict(f'No Fox Worker {wid}')
    reason = relay.text(reason, 'reason')
    record = {'reason': reason, 'requested_at': time.time(), 'by': by, 'round': len(worker['rounds']),
              'outcome': None, 'target': None}
    if not worker.get('controlled'):
        record['target'] = {'session': worker['session'], **worker.get('launch_identity', {})}
    else:
        r = budget.rounds(data).get(worker['rounds'][-1].get('reservation'))
        if not r or r['state'] == 'rejected' or (r['state'] in ('settled', 'ambiguous')
                                                and not r.get('termination_unknown')):
            record['outcome'] = 'not-running'
        elif not r.get('identity'):
            budget.stop_request(data, r, f'operator stop: {reason}', None)
            budget.settle(data, r, complete=False, rejected=True)
            controlled.drop_delivery(data, r)
            worker.update(launch='operator-stopped', stopped=True)
            record['outcome'] = 'not-started'
        else:
            budget.stop_request(data, r, f'operator stop: {reason}', None)
            record['target'] = dict(r['identity'])
    worker['operator_stop'] = record
    meter.event(data, 'worker.operator-stop', worker=wid, reason=reason, by=by, outcome=record['outcome'],
                identity=record['target'])
    return record


def ownership(identity):
    """'ours', 'gone', or 'reused' when the recorded pid now names another process."""
    if not identity or 'pid' not in identity:
        return 'unknown'
    try:
        if controlled.protected_identity(identity['pid']) != identity:
            return 'reused'
        return 'gone' if psutil.Process(identity['pid']).status() == psutil.STATUS_ZOMBIE else 'ours'
    except (psutil.Error, OSError):
        return 'gone'


def stop_process(identity):
    """TERM the supervisor, which shuts its tree down; KILL its group if it has not ended in time."""
    owner = ownership(identity)
    if owner in ('reused', 'unknown'):
        return 'identity-mismatch' if owner == 'reused' else 'unknown'
    if owner == 'ours':
        try:
            fd = os.pidfd_open(identity['pid'])
        except ProcessLookupError:
            fd = None
        if fd is not None:
            try:
                # Checked again with the descriptor held: it cannot come to name another process.
                if ownership(identity) == 'ours':
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
    elif not controlled.group_alive(identity):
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
        if ownership(identity) != 'ours' and (ownership(identity) == 'reused' or not controlled.group_alive(identity)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def stop_session(project_name, target, tool):
    """A tmux Worker recorded before protection: stop only the exact session it was started as."""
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


def finish_stop(data, wid, record, outcome):
    worker = data['workers'][wid]
    record.update(outcome=outcome, observed_at=time.time())
    worker['operator_stop'] = record
    if not worker.get('controlled') and outcome in ('terminated', 'not-running'):
        worker.update(stopped=True, launch='operator-stopped')
    meter.event(data, 'worker.operator-stopped', worker=wid, outcome=outcome)


def output_path(data, wid):
    """The provider output of the Worker's latest round which has any."""
    worker = data['workers'].get(wid)
    if not worker:
        raise relay.Conflict(f'No Worker {wid}')
    for number in range(len(worker['rounds']), 0, -1):
        rid = worker['rounds'][number - 1].get('reservation')
        r = budget.rounds(data).get(rid)
        if r and controlled.stream_path(rid).is_file():
            return number, r, controlled.stream_path(rid)
    raise relay.Conflict(f'{wid} has no provider output yet')


def render(line):
    """One provider event as a short, control-free line; the raw text when it is not one."""
    try:
        item = json.loads(line)
        kind = item['type']
        if kind.startswith('item.'):
            body = item.get('item', {})
            text = body.get('text') or body.get('command') or body.get('message') or ''
            status = f' (exit {body["exit_code"]})' if body.get('exit_code') is not None else ''
            line = f'{kind} {body.get("type", "")}: {text}{status}'
        elif kind == 'turn.failed':
            line = f'{kind}: {item.get("error", {}).get("message", "")}'
        elif kind == 'result':
            line = f'{kind}: {item.get("subtype", "")} {item.get("terminal_reason", "")}'.rstrip()
        elif kind == 'command_lifecycle':
            line = f'input {item.get("state", "")}'
        elif item.get('isReplay'):
            line = 'user: (input receipt)'
        elif kind in ('assistant', 'user'):
            parts = item.get('message', {}).get('content', [])
            shown = [p.get('text') or p.get('name') and f'{p["name"]} {json.dumps(p.get("input", {}))}'
                     or p.get('type', '') for p in parts if isinstance(p, dict)]
            line = f'{kind}: {" | ".join(map(str, shown))}'
        else:
            line = kind
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return proc.printable(line)[:500]


def read_lines(path, offset=None, *, raw=False):
    """(complete lines, next offset). Only ever opened for reading."""
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        start = max(0, size - TAIL_BYTES) if offset is None else offset
        stream.seek(start)
        chunk = stream.read(TAIL_BYTES)
    end = chunk.rfind(b'\n') + 1
    if not end and len(chunk) == TAIL_BYTES:
        end = len(chunk)  # One line longer than the window is shown cut.
    lines = chunk[:end].decode(errors='replace').split('\n')[:-1]
    if offset is None and start:
        lines = lines[1:]
    return [proc.printable(line) if raw else render(line) for line in lines], start + end


def tail(data, wid, count=40, *, raw=False):
    number, r, path = output_path(data, wid)
    lines, offset = read_lines(path, raw=raw)
    return {'worker': wid, 'round': number, 'state': r['state'], 'path': str(path), 'read_only': True,
            'lines': lines[-count:] if count else lines}, offset


def follow(project_name, wid, offset, emit, *, raw=False):
    """Stream the round shown until it is over."""
    number, _, path = output_path(relay.load(project_name), wid)
    while True:
        data = relay.load(project_name)
        r = budget.rounds(data)[data['workers'][wid]['rounds'][number - 1]['reservation']]
        live = r['state'] in ('reserved', 'launching', 'running')
        lines, offset = read_lines(path, offset, raw=raw)
        for line in lines:
            emit(line)
        if not live and not lines:
            return
        time.sleep(0.5)
