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


def read_lines(path, offset=None, *, raw=False, window=False):
    """(complete lines, next offset[, window start]). Only ever opened for reading."""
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
    shown = [proc.printable(line) if raw else render(line) for line in lines]
    return (shown, start + end, start) if window else (shown, start + end)


LIVE = ('reserved', 'launching', 'running')


def label(data, wid, number, r):
    """What a view of round `number` is: its round, the Worker's state, and whether the stream is still live."""
    worker = data['workers'][wid]
    return {'worker': wid, 'round': number, 'current_round': len(worker['rounds']), 'state': r['state'],
            'worker_status': worker['status'], 'source': 'live stream' if r['state'] in LIVE else 'recorded snapshot'}


def header(view):
    return (f'== {view["worker"]} round {view["round"]} of {view["current_round"]} '
            f'[{view["source"]}; round {view["state"]}; Worker {view["worker_status"]}] ==')


def tail(data, wid, count=40, *, raw=False):
    number, r, path = output_path(data, wid)
    lines, offset, start = read_lines(path, raw=raw, window=True)
    view = label(data, wid, number, r)
    warnings = []
    if number < view['current_round']:
        warnings.append(f'round {view["current_round"]} has no provider output yet; '
                        f'this is the output of earlier round {number}')
    shown = lines[-count:] if count else lines
    if start or len(shown) < len(lines):
        warnings.append(f'truncated: only the last {len(shown)} lines of round {number} are shown')
    return {**view, 'path': str(path), 'read_only': True, 'warnings': warnings, 'lines': shown}, offset


def follow(project_name, wid, offset, emit, *, raw=False, number=None, warn=None):
    """Stream a round until it is over, labelled. A newer round with output replaces it; loss is announced."""
    warn = warn or (lambda text: emit(f'WARNING: {text}'))
    shown, _, path = output_path(relay.load(project_name), wid)
    if number is not None and number != shown:
        offset = 0
    number = shown
    while True:
        data = relay.load(project_name)
        worker = data['workers'][wid]
        r = budget.rounds(data)[worker['rounds'][number - 1]['reservation']]
        try:
            size = path.stat().st_size
            if size < offset:
                warn(f'round {number} output shrank or was replaced; continuing from its new end, '
                     'earlier lines may be missing')
                offset = size
            lines, offset = read_lines(path, offset, raw=raw)
        except OSError as exc:
            warn(f'lost the output stream of round {number} ({exc.strerror or exc}); '
                 f'nothing more can be shown. Round state: {r["state"]}')
            return
        for line in lines:
            emit(line)
        try:
            newest, newer, newer_path = output_path(data, wid)
        except relay.Conflict:
            newest = number
        if newest != number:
            emit(f'== round {number} is over ({r["state"]}) ==')
            number, path, offset = newest, newer_path, 0
            emit(header(label(data, wid, number, newer)))
            continue
        # A later round still starting may yet produce output: wait for it instead of ending on an old one.
        later = [budget.rounds(data).get(x.get('reservation'), {}).get('state') for x in worker['rounds'][number:]]
        if r['state'] not in LIVE and not lines and not any(state in LIVE for state in later):
            emit(f'== round {number} is over ({r["state"]}); Worker {worker["status"]} ==')
            return
        time.sleep(0.5)
