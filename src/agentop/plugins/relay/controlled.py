"""Linux supervision for one fresh Codex exec turn per reserved Relay round."""

import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from agentop import harnesses, paths
from agentop.core import Projects

from . import budget, meter, relay, telemetry

ENV = 'AGENTOP_RELAY_CONTROLLED_ROUND'
POLL_SECONDS = 0.10


def stream_path(rid):
    folder = paths.state_dir() / 'relay-usage' / rid
    return folder / 'provider.jsonl'


def launch(project, rid):
    # The supervisor may outlive the CLI which dispatched it.
    process = subprocess.Popen([sys.executable, '-m', __name__, project, rid], start_new_session=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    threading.Thread(target=process.wait, daemon=True).start()


def protected_identity(pid):
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return {'pid': pid, 'started': psutil.Process(pid).create_time(), 'boot': boot}


def signal_supervisor(r, *, stop=False):
    known = r.get('identity')
    if not known:
        return 'unknown'
    pid = known['pid']
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return 'gone'
    try:
        if protected_identity(pid) != known or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return 'gone'
        if stop:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        return 'running'
    except (ProcessLookupError, psutil.NoSuchProcess):
        return 'gone'
    finally:
        os.close(fd)


def group_alive(identity):
    sid = identity['pid']
    if Path('/proc/sys/kernel/random/boot_id').read_text().strip() != identity['boot']:
        return False
    for process in psutil.process_iter(['pid', 'status']):
        try:
            if process.info['status'] != psutil.STATUS_ZOMBIE and os.getsid(process.pid) == sid:
                return True
        except (ProcessLookupError, PermissionError, psutil.NoSuchProcess):
            continue
    return False


def consume(data, r):
    if r['state'] == 'rejected' or not r.get('identity'):
        return
    tool = 'codex'
    scope = telemetry.account_scope(tool, harnesses.get_agent(tool).transcripts_root())
    path = stream_path(r['id'])
    if not path.exists():
        return
    worker = data['workers'][r['worker']]
    sid = r['id']
    epoch = meter.anchor(data, sid, tool, 'worker' if worker['coordinator'] == 'fox' else 'consult',
                         r['plan'], at=r['started_at'], action=r['action'], attempt=r['worker'])
    epoch.update(controlled=True, round=r['round'])
    latest = r.get('last_usage_at')
    with path.open('rb') as file:
        file.seek(r.get('stream_offset', 0))
        while (line := file.readline()).endswith(b'\n'):
            r['stream_offset'] = file.tell()
            try:
                item = json.loads(line)
            except ValueError:
                r['stream_unknown'] = True
                continue
            if not isinstance(item, dict):
                r['stream_unknown'] = True
                continue
            kind = item.get('type')
            if kind == 'thread.started':
                thread = item.get('thread_id')
                if not isinstance(thread, str) or not telemetry.THREAD.fullmatch(thread) or (
                        r.get('thread') and thread != r['thread']):
                    r['stream_unknown'] = True
                    continue
                r.update(thread=thread, account_scope=scope)
                if thread not in epoch['threads']:
                    epoch['threads'].append(thread)
                epoch.setdefault('thread_scopes', {}).setdefault(thread, scope)
            elif kind == 'turn.completed' and r.get('thread'):
                values = meter.tokens(tool, item.get('usage') or {})
                assigned = {'plan': r['plan'], 'action': r['action'], 'attempt': r['worker'],
                            'round': r['round'], 'role': epoch['role'], 'session': worker['session']}
                meter.record(data, tool=tool, scope=scope, thread=r['thread'], request=f'exec:{sid}',
                             at=time.time(), turn=None, effect=r.get('effect'), values=values, source='native',
                             covers_turn=True, assignment=assigned)
                r['native_complete'] = values['noncached'] is not None
                latest = time.time()
            elif kind == 'turn.failed':
                r['stream_unknown'] = True
    if latest is not None:
        r['last_usage_at'] = latest


def reconcile(project, data):
    for r in list(data.get('budget_reservations', {}).values()):
        if r['state'] == 'rejected':
            continue
        consume(data, r)
        w = data['workers'][r['worker']]
        if r['state'] in ('settled', 'ambiguous'):
            if r.get('termination_unknown') and not group_alive(r['identity']):
                r['termination_unknown'] = False
                w['stopped'] = True
                budget.stop_observed(data, r)
            continue
        now = time.time()
        if r['state'] == 'reserved' and w['status'] != 'open':
            budget.settle(data, r, complete=False, rejected=True)
            continue
        if r['state'] == 'launching' and not r.get('identity'):
            # A launcher can disappear before the supervisor claim. Record the timeout
            # and keep the reservation. A delayed supervisor will see the stop request.
            if now >= r['launching_at'] + r['stale_seconds']:
                budget.stop_request(data, r, 'supervisor identity was never established', None)
            continue
        if r.get('identity'):
            rows = [row for row in meter.effective_rows(data) if row['assignment']
                    and (row['assignment']['attempt'], row['assignment']['round']) == (w['id'], r['round'])]
            newest = max((row['at'] or 0 for row in rows if row['tokens']['noncached'] is not None), default=0)
            if newest > r.get('last_rollout_at', 0):
                r.update(last_rollout_at=newest, last_usage_at=min(newest, now))
        reason, crossing = budget.violation(data, r, now)
        if r.get('stream_unknown'):
            reason, crossing = 'unknown provider stream coverage', None
        if w['status'] == 'failed' and 'provider_exit' not in r:
            reason, crossing = 'Worker closed', None
        if reason and (r.get('identity') or r['state'] == 'reserved'):
            budget.stop_request(data, r, reason, crossing)
        if r['state'] == 'reserved' and r.get('stop'):
            budget.settle(data, r, complete=False, rejected=True)
            w['launch'] = 'budget-stopped'
        elif r.get('identity'):
            status = signal_supervisor(r)
            if status == 'gone':
                consume(data, r)
                complete = bool(r.get('native_complete') and not r.get('stream_unknown')
                                and r.get('provider_exit') == 0 and not r.get('stop'))
                group_gone = not group_alive(r['identity'])
                complete = complete and group_gone
                budget.settle(data, r, complete=complete, stopped=group_gone)
                if not group_gone:
                    r['termination_unknown'] = True
                w['launch'] = 'budget-stopped' if 'stop' in r else 'controlled-exited'
                if not w['rounds'][-1].get('reported_at'):
                    w['error'] = r.get('stop', {}).get('reason', 'Controlled Worker exited without a report')
                w['stopped'] = group_gone


def apply_stops(data):
    for r in data.get('budget_reservations', {}).values():
        if r['state'] == 'running' and r.get('stop') and r.get('identity'):
            signal_supervisor(r, stop=True)


def dispatch(project, data, message):
    worker = data['workers'][message['worker']]
    rid = worker['rounds'][-1].get('reservation')
    r = data.get('budget_reservations', {}).get(rid)
    if r is None or r['state'] != 'reserved' or r.get('stop'):
        return
    r.update(state='launching', launching_at=time.time(), effect=message['id'])
    message.update(state='sending', submission='attempted', sending_at=r['launching_at'])
    relay.save(project.name, data)
    try:
        launch(project.name, rid)
    except OSError as exc:
        r['launch_error'] = str(exc)
        budget.settle(data, r, complete=False, rejected=True)
        message.update(state='dropped', submission='not_submitted', error=str(exc))


def argv(worker):
    command = ['codex', 'exec', '--json', '--skip-git-repo-check', '--ignore-user-config',
               '--ignore-rules', '--sandbox', 'workspace-write', '-c', 'features.multi_agent=false']
    if worker['model']:
        command.extend(('--model', worker['model']))
    return [*command, '-']


def run(project, rid):
    if not re.fullmatch(r'[0-9a-f]{32}', rid) or os.getsid(0) != os.getpid():
        return

    def kill_group(*_):
        os.killpg(os.getpgrp(), signal.SIGKILL)

    signal.signal(signal.SIGTERM, kill_group)
    credential = secrets.token_hex(32)
    with relay.locked(project.name):
        data = relay.load(project.name)
        r = budget.reservations(data).get(rid)
        if not r or r['state'] != 'launching' or r.get('identity'):
            return
        if r.get('stop'):
            budget.settle(data, r, complete=False, rejected=True)
            relay.save(project.name, data)
            return
        worker = data['workers'][r['worker']]
        message = data['messages'][r['effect']]
        reason, crossing = budget.violation(data, r, time.time())
        if (reason or worker['status'] != 'open' or message.get('disposition') == 'superseded'
                or worker['rounds'][-1].get('reservation') != rid):
            budget.stop_request(data, r, reason or 'admission scope expired', crossing)
            budget.settle(data, r, complete=False, rejected=True)
            relay.save(project.name, data)
            return
        r.update(state='running', started_at=time.time(), identity=protected_identity(os.getpid()),
                 credential=hashlib.sha256(credential.encode()).hexdigest())
        relay.save(project.name, data)
        prompt = f'[relay message {message["id"]}]\n{message["text"]}'
    try:
        env = {**os.environ, ENV: f'{project.name}:{rid}:{credential}'}
        env.pop('TMUX', None)
        marker = stream_path(rid)
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as output:
            try:
                process = subprocess.Popen(argv(worker), cwd=project.dir, env=env, stdin=subprocess.PIPE,
                                           stdout=output, stderr=subprocess.DEVNULL)
            except OSError as exc:
                with relay.locked(project.name):
                    data = relay.load(project.name)
                    r = budget.reservations(data)[rid]
                    r['launch_error'] = str(exc)
                    budget.settle(data, r, complete=False, rejected=True)
                    relay.save(project.name, data)
                return
        # A large prompt must not block the telemetry and stop loop on a full pipe.
        def submit():
            try:
                process.stdin.write(prompt.encode())
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        threading.Thread(target=submit, daemon=True).start()
        while True:
            code = process.poll()
            with relay.locked(project.name):
                data = relay.load(project.name)
                r = budget.reservations(data)[rid]
                m = data['messages'][r['effect']]
                if m['state'] == 'sending':
                    m.update(state='sent', submission='submitted', sent_at=time.time())
                if code is not None:
                    r['provider_exit'] = code
                consume(data, r)
                # The service scans rollouts and scope coverage. This watcher also
                # scans its own during a service outage and stops on stale usage.
                refresh_turn(data, r)
                reason, crossing = budget.violation(data, r, time.time())
                if r.get('stream_unknown') or r.get('descendant_stale'):
                    reason, crossing = 'unknown provider or descendant stream coverage', None
                if reason:
                    budget.stop_request(data, r, reason, crossing)
                relay.save(project.name, data)
                if r.get('stop') or code is not None:
                    break
            time.sleep(POLL_SECONDS)
    finally:
        # Only this group was created by Relay for this turn. Its leader is still
        # alive here, so the ID cannot have been recycled to an unrelated group.
        kill_group()


def refresh_turn(data, r):
    thread = r.get('thread')
    if thread is None:
        return
    telemetry.collect_provider(data, 'codex', {thread})
    rows = [v for v in meter.effective_rows(data) if v['assignment'] and v['assignment']['session'] == r['id']
            and v['tokens']['noncached'] is not None]
    latest = max((v['at'] or 0 for v in rows), default=0)
    now = time.time()
    if latest > r.get('last_rollout_at', 0):
        r.update(last_rollout_at=latest, last_usage_at=min(now, latest))
    ledger = meter.state(data)
    scope = r.get('account_scope')
    sources = [value for value in ledger['coverage'].values() if value.get('account_scope') == scope]
    children = meter.descendants(sources, {thread})
    observed = {sample['thread'] for sample in meter.effective_rows(data)
                if sample['thread'] in children and sample['account_scope'] == scope
                and sample['tokens']['noncached'] is not None}
    r['descendant_stale'] = any(now - (ledger['threads'][meter.identity('codex', scope, child)].get('born')
                                      or r['started_at']) >= r['stale_seconds'] for child in children - observed)


def reporter(data, project, value):
    try:
        name, rid, credential = value.split(':')
    except ValueError:
        raise relay.Conflict('Invalid controlled Worker report identity') from None
    r = data.get('budget_reservations', {}).get(rid, {})
    digest = hashlib.sha256(credential.encode()).hexdigest()
    if name != project or r.get('state') != 'running' or not secrets.compare_digest(r.get('credential', ''), digest):
        raise relay.Conflict('This controlled Worker report identity is stale or invalid')
    w = data['workers'][r['worker']]
    if w['rounds'][-1].get('reservation') != rid:
        raise relay.Conflict('This controlled Worker round has been replaced')
    return w['session']


def main():
    project = Projects.find(sys.argv[1])
    if project and project.owner == 'relay':
        run(project, sys.argv[2])


if __name__ == '__main__':
    main()
