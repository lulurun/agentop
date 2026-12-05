"""Pin Worker launches and reconcile durable terminal-task cleanup."""

from __future__ import annotations

import subprocess
import time
from contextlib import contextmanager
from dataclasses import asdict

import psutil

from agentop import ops
from agentop.core import records as registry
from agentop.core.control import foreground
from agentop.core.drivers.base import typing
from agentop.results import OpsError
from agentop.core.tmux import PasteError, Session, StopPane

from . import relay

RETRY_SECONDS = 15


def managed_identity(project, session):
    row = registry.load()['sessions'].get(session, {})
    return _managed_identity(project, row)


def _managed_identity(project, row):
    fields = ('tool', 'agent_pid', 'agent_started', 'created_at')
    if (row.get('project') == project and row.get('managed') and not row.get('readonly')
            and row.get('status') == 'running' and all(row.get(key) for key in fields)):
        return {key: row[key] for key in fields}
    return None


def _process(identity):
    try:
        process = psutil.Process(identity['agent_pid'])
        if (process.create_time() == identity['agent_started'] and process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE):
            return process
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        pass
    return None


def _belongs(process, pane):
    return pane.pane_pid in {process.pid, *(parent.pid for parent in process.parents())}


def _worker_alive(identity, pane):
    process = _process(identity)
    if process is not None:
        if not _belongs(process, pane):
            raise OpsError('The original Worker is no longer in its pinned pane')
        return True
    try:
        if psutil.Process(pane.pane_pid).children():
            raise OpsError('The Worker exited but its pane still has other processes')
    except psutil.NoSuchProcess:
        pass
    return False


def pin_launch(project, task, started):
    session = task['dispatch']['session']
    identity = managed_identity(project, session)
    if (started.name != session or identity is None or identity['tool'] != task['tool']
            or (started.pid, started.agent_started) != (identity['agent_pid'], identity['agent_started'])):
        return None
    try:
        process = _process(identity)
        pane = StopPane.active(session)
        if process is not None and pane is not None and _belongs(process, pane):
            return {'project': project, 'task_id': task['id'], 'session': session,
                    'process': identity, 'pane': asdict(pane)}
    except (OSError, psutil.Error):
        pass
    return None


def summary(item):
    fields = ('event_id', 'task_id', 'target', 'delivery_state', 'cleanup_outcome', 'error',
              'verified_at', 'process_exited', 'tmux_absent', 'stop_result')
    result = {key: item[key] for key in fields if key in item}
    if item['delivery_state'] == 'confirmed' and 'verified_at' not in item:
        result.update(delivery_state='unknown', cleanup_outcome='unknown', error='Legacy stop has no recorded exit proof')
    return result


def _observe(item, live, process, pane):
    present = item['target'] in live or pane.present()
    item.update(process_exited=process is None, tmux_absent=None if present is None else not present)
    if item['process_exited'] and item['tmux_absent']:
        outcome = 'stopped' if item.get('attempt_count') else 'already_exited'
        item.update(delivery_state='confirmed', cleanup_outcome=outcome, error=None, verified_at=time.time())
        return True
    return False


def _terminal_task(project, data, item, tasks):
    session = item['target']
    task = tasks.get(item.get('task_id'), {})
    if (session in relay.ROLE_NAMES or any(role.get('session') == session for role in data['roles'].values())
            or any(t['status'] == 'open' and t.get('dispatch', {}).get('session') == session for t in tasks.values())
            or task.get('status') not in ('accepted', 'failed') or task.get('dispatch', {}).get('session') != session
            or task.get('relay_event', {}).get('id') != item.get('decision_event')
            or len(task['rounds']) != item.get('round')):
        return False
    identity = item.get('identity')
    return not identity or (identity['project'], identity['task_id'], identity['session'], identity['process']['tool']) == (
        project, task['id'], session, task['tool'])


def _reconcile(project, data, item, tasks, live):
    def unresolved(outcome, error):
        item.update(delivery_state='unknown', cleanup_outcome=outcome, error=error)

    if not _terminal_task(project, data, item, tasks):
        unresolved('unknown', 'Terminal task identity is unverified or the session has an active assignment or role')
        return
    session = item['target']
    if live is None:
        unresolved('offline', 'Tmux inventory is unavailable; Worker exit is unverified')
        return
    identity = item.get('identity')
    if not identity:
        first = data['deliveries'].get(f"{item['task_id']}:brief:1")
        if (first and first['delivery_state'] in ('queued', 'superseded')
                and not (first.get('launch_started') or first.get('launched')) and session not in live):
            item.update(delivery_state='confirmed', cleanup_outcome='not_started', tmux_absent=True,
                        error=None, verified_at=time.time())
        else:
            unresolved('unknown', 'No pinned Worker launch identity; inspect the original session and task records')
        return
    process_identity = identity['process']
    pane = StopPane(**identity['pane'])
    process = _process(process_identity)
    if _observe(item, live, process, pane):
        return
    if session not in live:
        if item['tmux_absent'] is True:
            unresolved('offline', 'Worker tmux session is absent but the original process is still running')
        else:
            unresolved('unknown', 'The original tmux session was renamed or its exit cannot be verified')
        return
    if (managed_identity(project, session) != process_identity or StopPane.active(session) != pane
            or (process is not None and not _belongs(process, pane))):
        unresolved('unknown', 'The managed Worker process or tmux session changed or cannot be verified')
        return
    if time.time() < item.get('retry_at', 0):
        if item['cleanup_outcome'] != 'failed':
            unresolved('unknown', 'Worker stop attempt is unverified; awaiting reconciliation')
        return
    if not relay.enabled():
        return
    item.pop('stop_result', None)
    item.update(delivery_state='sending', cleanup_outcome='stopping', error=None,
                attempt_count=item.get('attempt_count', 0) + 1, retry_at=time.time() + RETRY_SECONDS)
    relay.save(project, data)

    @contextmanager
    def guard():
        with registry.locked_session(session) as record:
            if not relay.enabled() or _managed_identity(project, record) != process_identity:
                raise OpsError('Managed Worker identity changed before stop')
            current = _process(process_identity)
            if current is not None and not foreground(current):
                raise OpsError('The original Worker is no longer the foreground agent')
            yield

    try:
        with typing(session):
            result = ops.stop(session, [{'name': session, 'managed': True, 'tool': process_identity['tool']}],
                              pane=pane, agent_alive=lambda: _worker_alive(process_identity, pane), guard=guard)
        item['stop_result'] = asdict(result)
    except (OSError, OpsError, PasteError, psutil.Error, subprocess.SubprocessError) as exc:
        item['error'] = str(exc)
    current = Session.list_all()
    if current is None:
        unresolved('offline', 'Tmux inventory is unavailable after stop; Worker exit is unverified')
    elif not _observe(item, current, _process(process_identity), pane):
        unresolved('failed', item.get('error') or 'Stop did not verify exit of both the original process and tmux session')


def reconcile(project, data, tasks, live):
    for item in data['deliveries'].values():
        if not relay.enabled():
            break
        if item['kind'] != 'stop' or item['delivery_state'] in ('confirmed', 'superseded'):
            continue
        before = item.copy()
        try:
            _reconcile(project, data, item, tasks, live)
        except (OSError, psutil.Error, subprocess.SubprocessError) as exc:
            item.update(delivery_state='unknown', cleanup_outcome='unknown', error=str(exc))
        if item != before:
            relay.save(project, data)
