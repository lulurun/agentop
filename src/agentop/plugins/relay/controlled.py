"""Linux supervision for one protected, headless provider turn per Relay Worker round."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

from agentop import paths
from agentop.core import OpsError, Projects

from . import (
    broker,
    budget,
    confine,
    engine,
    gitops,
    grants,
    inside,
    meter,
    native,
    proc,
    relay,
    telemetry,
    worktrees,
)

POLL_SECONDS = 0.10
# Time for a provider to end its turn after the Worker is closed, before it is stopped.
CLOSE_SECONDS = 15
CLAUDE_TOOLS = 'Bash,Read,Edit,Write,Glob,Grep'
# Neither provider loads the guidance of a repository below the folder it starts in.
GUIDANCE = ('Follow the repository guidance: AGENTS.md and CLAUDE.md in {folder}. Before changing files in a folder '
            'below it which has its own, read and follow that one too.')
NESTED_LIMIT = 30


def stream_path(rid):
    folder = paths.state_dir() / 'relay-usage' / rid
    return folder / 'provider.jsonl'


def worker_home(project, wid):
    """The attempt's private HOME, which keeps its conversation for later rounds."""
    return paths.state_dir() / 'protected' / project / wid / 'home'


def provider_root(tool, home):
    return home / '.codex' if tool == 'codex' else home / '.claude' / 'projects'


def create_home(project, wid):
    home = worker_home(project, wid)
    # Only a new home is filled: an existing one is Worker-writable and may hold links.
    if not home.exists():
        home.mkdir(mode=0o700, parents=True)
        (home / '.codex').mkdir(mode=0o700)
        (home / '.claude').mkdir(mode=0o700)
    return home


def nested_guidance(folder, roots):
    """Guidance files of the repositories in the work areas, for the Worker to read before changing them."""
    found = []
    for root in roots:
        # The project's own guidance is loaded already; an attached work area's is not.
        folders = [] if root == folder else [root]
        folders += sorted(root.glob('*')) + sorted(root.glob('*/*'))
        for directory in folders:
            parts = directory.relative_to(root).parts
            if any(part.startswith('.') or part == confine.TREES for part in parts) or directory.is_symlink():
                continue
            path = next((directory / name for name in ('CLAUDE.md', 'AGENTS.md')
                         if (directory / name).is_file()), None)
            # A Worker can name folders, and the name goes into later prompts.
            if path and re.fullmatch(r'[\w./@+ -]+', str(path)):
                found.append(str(path))
    return found


def guidance(folder, roots):
    text = GUIDANCE.format(folder=folder)
    nested = nested_guidance(folder, roots)
    if nested:
        listed = ', '.join(nested[:NESTED_LIMIT])
        more = ', and others like them' if len(nested) > NESTED_LIMIT else ''
        text += (f' Nested guidance files, each applying to its folder: {listed}{more}. Before you create or change '
                 'a file in one of those folders, read its guidance file and follow it.')
    return text


def claude_memory(folder, home, run_folder):
    """The mounts which give a Claude Worker the project's guidance.

    Print mode reads project memory only together with project settings and hooks, so a read-only user memory
    imports it instead. The import resolves inside the sandbox.
    """
    target = next((folder / name for name in ('CLAUDE.md', 'AGENTS.md') if (folder / name).is_file()), None)
    if target is None:
        return [], []
    config = home / '.claude'
    if config.is_symlink() or not config.is_dir():
        raise ValueError(f'{config} is not a folder. Inspect the Worker\'s private home')
    if (config / 'CLAUDE.md').is_symlink():
        (config / 'CLAUDE.md').unlink()
    source = run_folder / 'CLAUDE.md'
    source.write_text('@' + str(target).replace(' ', '\\ ') + '\n')
    inside_config = f'{confine.HOME_INSIDE}/.claude'
    # The folder is mounted on itself so it cannot be renamed to get the memory file out of the way.
    return [(config, inside_config)], [(source, f'{inside_config}/CLAUDE.md')]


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


def closed(w):
    """Whether a Worker must no longer be running: given up, or closed for longer than a turn needs to end."""
    return w['status'] == 'failed' or w['status'] != 'open' and time.time() - w.get('closed_at', 0) >= CLOSE_SECONDS


def consume(data, r):
    if r['state'] == 'rejected' or not r.get('identity'):
        return
    path = stream_path(r['id'])
    if not path.exists():
        return
    worker = data['workers'][r['worker']]
    tool = worker['tool']
    root = provider_root(tool, worker_home(r['project'], worker['id']))
    scope = telemetry.account_scope(tool, root)
    sid = r['id']
    epoch = meter.anchor(data, sid, tool, 'worker' if worker['coordinator'] == 'fox' else 'consult',
                         r['plan'], at=r['started_at'], action=r['action'], attempt=r['worker'])
    epoch.update(controlled=True, round=r['round'], profile=str(root))
    latest = r.get('last_usage_at')
    offset = r.get('stream_offset', 0)

    def bind(thread):
        if not isinstance(thread, str) or not telemetry.THREAD.fullmatch(thread) or (
                r.get('thread') and thread != r['thread']):
            r['stream_unknown'] = True
            return
        r.update(thread=thread, account_scope=scope)
        if thread not in epoch['threads']:
            epoch['threads'].append(thread)
        epoch.setdefault('thread_scopes', {}).setdefault(thread, scope)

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
            native.observe(data, r, item)
            kind = item.get('type')
            if kind == 'thread.started':
                bind(item.get('thread_id'))
            elif tool == 'claude' and kind == 'system' and item.get('subtype') == 'init':
                bind(item.get('session_id'))
            elif tool == 'claude' and kind == 'result':
                # Claude's usage is read from its transcript, which names each request.
                r['native_complete'] = not item.get('is_error')
                latest = time.time()
            elif kind == 'turn.completed' and r.get('thread'):
                values = meter.tokens(tool, item.get('usage') or {})
                if not r.get('resumed'):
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
    # A provider without an input echo proves receipt only through its saved conversation.
    if tool == 'codex' and r.get('stream_offset', 0) != offset and r.get('native', {}).get('receipt') != 'acknowledged':
        native.recover(data, r, root)


def settle_turn(data, r):
    if 'native' in r:
        worker = data['workers'][r['worker']]
        root = provider_root(worker['tool'], worker_home(r['project'], worker['id']))
        native.settle(data, r, root)


def reconcile(project, data):
    grants.expire(data)
    for r in list(budget.rounds(data).values()):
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
            if now >= r['launching_at'] + r['stale_seconds'] and not r['amounts']:
                lost_launch(data, r, w)
                continue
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
        if r.get('stream_unknown') and r['amounts']:
            reason, crossing = 'unknown provider stream coverage', None
        if closed(w) and 'provider_exit' not in r:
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
                settle_turn(data, r)
                complete = bool(r.get('native_complete') and not r.get('stream_unknown')
                                and r.get('provider_exit') == 0 and not r.get('stop'))
                group_gone = not group_alive(r['identity'])
                complete = complete and group_gone
                budget.settle(data, r, complete=complete, stopped=group_gone)
                if not group_gone:
                    r['termination_unknown'] = True
                operator = w.get('operator_stop', {}).get('round') == r['round']
                w['launch'] = 'controlled-exited' if 'stop' not in r else 'operator-stopped' if operator else 'budget-stopped'
                if w['status'] == 'open' and not w['rounds'][-1].get('reported_at'):
                    w['error'] = r.get('stop', {}).get('reason', 'Controlled Worker exited without a report')
                    engine.queue(data, w['coordinator'], f'{w["id"]} exited without a report: {w["error"]}. '
                                 'Inspect its record and give it up before dispatching again.',
                                 worker=w['id'], round=len(w['rounds']))
                w['stopped'] = group_gone


def lost_launch(data, r, w):
    """No supervisor claimed the launch, and none can once it is rejected under the state lock."""
    reason = 'its launch was interrupted before a supervisor started'
    budget.settle(data, r, complete=False, rejected=True)
    w.update(launch='denied', error=reason, stopped=True)
    drop_delivery(data, r)
    meter.event(data, 'worker.launch-denied', worker=w['id'], tool=w['tool'], reason=reason)
    if w['status'] == 'open':
        engine.queue(data, w['coordinator'], f'{w["id"]} was not started: {reason}. Give it up, then dispatch again.',
                     worker=w['id'], round=len(w['rounds']))


def drop_delivery(data, r):
    if (message := data['messages'].get(r.get('effect'))) and message['state'] == 'sending':
        message.update(state='dropped', submission='not_submitted')
    for m in data['messages'].values():
        if m.get('carried_by') == r['id'] and m['state'] == 'sending':
            m.update(state='held', submission='not_submitted')


def apply_stops(data):
    for r in budget.rounds(data).values():
        if r['state'] == 'running' and r.get('stop') and r.get('identity'):
            signal_supervisor(r, stop=True)


def dispatch(project, data, message):
    worker = data['workers'][message['worker']]
    rid = worker['rounds'][-1].get('reservation')
    r = budget.rounds(data).get(rid)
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
        worker.update(launch='denied', error=str(exc), stopped=True)
        engine.queue(data, worker['coordinator'], f'{worker["id"]} was not started: {exc}. Retry a replacement with '
                     'push-back --fresh, or give it up.', worker=worker['id'], round=len(worker['rounds']))


def in_repository(cwd, roots):
    """Whether Codex will find a Git repository from `cwd`, as far as the sandbox can see."""
    return any((folder / '.git').exists() for folder in (cwd, *cwd.parents)
               if any(confine.within(folder, root) for root in roots))


def argv(worker, policy, thread=None, cwd=None, extra_dirs=()):
    """The headless provider command. No bypass flag: the provider's own safeguards stay on inside the sandbox."""
    tool = worker['tool']
    url = f'http://127.0.0.1:{confine.PORT}'
    if tool == 'codex':
        provider = (f'{{name="relay", base_url="{url}/v1", env_key="RELAY_PROVIDER_TOKEN", wire_api="responses", '
                    'supports_websockets=false}')
        skip = [] if cwd and in_repository(cwd, policy.roots) else ['--skip-git-repo-check']
        # features.multi_agent alone leaves spawn_agent offered to models whose catalog turns it on.
        command = ['exec', '--json', *skip, '--ignore-user-config', '--ignore-rules',
                   '--sandbox', 'workspace-write', '-c', 'features.multi_agent=false', '-c', 'agents.enabled=false',
                   '-c', 'approval_policy="never"',
                   '-c', 'model_provider="relay"', '-c', f'model_providers.relay={provider}']
        # Codex keeps .git read-only by default; the outer sandbox already guards its hooks and config.
        for root in (*policy.roots[1:], *policy.git_dirs, *extra_dirs):
            command.extend(('--add-dir', str(root)))
        if worker['model']:
            command.extend(('--model', worker['model']))
        return [*command, *(('resume', thread) if thread else ()), '-']
    command = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
               '--replay-user-messages', '--permission-mode', 'dontAsk',
               '--allowedTools', CLAUDE_TOOLS, '--setting-sources', 'user', '--strict-mcp-config']
    if worker.get('no_subagents'):
        # --allowedTools only pre-approves; --tools is what removes Agent and Workflow from the model's list.
        command.extend(('--tools', CLAUDE_TOOLS))
    for root in (*policy.roots[1:], *extra_dirs):
        command.extend(('--add-dir', str(root)))
    if worker['model']:
        command.extend(('--model', worker['model']))
    if thread:
        command.extend(('--resume', thread))
    return command


def environment(tool):
    if tool == 'codex':
        return {'CODEX_HOME': f'{confine.HOME_INSIDE}/.codex', 'RELAY_PROVIDER_TOKEN': broker.PLACEHOLDER}
    kind = broker.credential(tool)[0]
    return {'CLAUDE_CONFIG_DIR': f'{confine.HOME_INSIDE}/.claude', 'DISABLE_AUTOUPDATER': '1',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
            'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{confine.PORT}',
            'CLAUDE_CODE_OAUTH_TOKEN' if kind == 'oauth' else 'ANTHROPIC_API_KEY': broker.PLACEHOLDER}


def previous_thread(data, worker, rid):
    """The conversation to resume. A budgeted round starts fresh, so its usage stays attributable."""
    if rid in data.get('budget_reservations', {}):
        return None
    for past in reversed(worker['rounds'][:-1]):
        record = budget.rounds(data).get(past.get('reservation'), {})
        if record.get('thread'):
            return record['thread']
    return None


def current(data, rid):
    r = budget.rounds(data)[rid]
    w = data['workers'][r['worker']]
    if r['state'] != 'running' or w['status'] != 'open' or w['rounds'][-1].get('reservation') != rid:
        raise relay.Conflict('This Worker round is no longer current')
    return r, w


def answer(project, rid, policy, request):
    """One request from inside the sandbox. The socket identifies the attempt; nothing in the request can."""
    operation = request.get('operation')
    claimed = None
    if operation == 'report':
        data = relay.load(project.name)
        _, w = current(data, rid)
        if w.get('worktree'):
            # The commit the report names must be in the repository before anyone reviews it.
            worktrees.publish(project, w['worktree'])
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        _, w = current(data, rid)
        if operation == 'report':
            likely = request.get('likely')
            try:
                result = engine.report(project, data, w['session'], request.get('summary'),
                                       bool(request.get('blocked')), likely)
            except engine.Undelivered:
                relay.save(project.name, data)
                raise
            result = {**result, 'next': engine.HEADLESS_END}
        elif operation == 'inbox':
            engine.take_instructions(data, w, 'inbox')
            result = {'instructions': [{'id': m['id'], 'text': m['text']}
                                       for m in engine.instructions(data, w['id'], len(w['rounds']))
                                       if m['disposition'] == 'active' and m['state'] in ('sent', 'sending')]}
            if w['rounds'][-1].get('reported_at'):
                result = {'instructions': [], 'next': engine.HEADLESS_END}
        elif operation == 'request-effect':
            made = grants.request(data, project, w, request, policy.roots)
            result = {'grant': made['id'], 'state': made['state'],
                      'next': 'Report it. The owner must approve before worker effect can run it.'}
        elif operation == 'effect':
            try:
                claimed = grants.claim(data, project, w, request.get('grant'), policy.roots)
            except grants.Denied:
                relay.save(project.name, data)
                raise
        else:
            raise relay.Conflict('A protected Worker may only report, read its inbox, request an effect and run a granted one')
        relay.save(project.name, data)
        if operation == 'report':
            engine.render(project, data)
    if claimed:
        result = grants.execute(claimed)
        with relay.locked(project.name, bounded=False):
            data = relay.load(project.name)
            data['grants'][claimed['id']]['result'] = {k: v for k, v in result.items() if k != 'output'}
            meter.event(data, 'grant.executed', grant=claimed['id'], execution=claimed['execution_id'],
                        exit=result['exit'], output_sha256=result['output_sha256'])
            relay.save(project.name, data)
    if operation == 'report':
        from . import delivery

        try:
            delivery.kick(project.name)
        except (OpsError, OSError):
            pass  # The report is recorded; the service loop delivers it.
    return result


def record(project, kind, **fields):
    with relay.locked(project, bounded=False):
        data = relay.load(project)
        meter.event(data, kind, **fields)
        relay.save(project, data)


def reject(project, rid, reason):
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        r = budget.rounds(data)[rid]
        w = data['workers'][r['worker']]
        budget.settle(data, r, complete=False, rejected=True)
        r['launch_error'] = reason
        w.update(launch='denied', error=reason, stopped=True)
        for m in data['messages'].values():
            if m.get('carried_by') == rid and m['state'] == 'sending':
                m.update(state='held', submission='not_submitted')
        meter.event(data, 'worker.launch-denied', worker=w['id'], tool=w['tool'], reason=reason)
        engine.queue(data, w['coordinator'], f'{w["id"]} was not started: {reason} Give it up, then dispatch again '
                     'once the cause is fixed.', worker=w['id'], round=len(w['rounds']))
        relay.save(project.name, data)


def run(project, rid):
    if not re.fullmatch(r'[0-9a-f]{32}', rid) or os.getsid(0) != os.getpid():
        return

    def kill_group(*_):
        os.killpg(os.getpgrp(), signal.SIGKILL)

    provider, stopping = [], []

    def report_planted(found):
        for path in found:
            record(project.name, 'worker.denied', worker=worker['id'], denied='planted-file', detail=path)

    def shut_down(*_):
        if stopping:
            return
        stopping.append(True)
        timer = threading.Timer(proc.GRACE_SECONDS, kill_group)
        timer.daemon = True
        timer.start()
        # The watcher interrupts the turn first; this covers a watcher which is stuck.
        # Only the provider's tree: Relay's own Git children must finish.
        if provider:
            fallback = threading.Timer(native.INTERRUPT_SECONDS + 0.5,
                                       lambda: proc.terminate_descendants(provider[0].pid))
            fallback.daemon = True
            fallback.start()

    signal.signal(signal.SIGTERM, shut_down)
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        r = budget.rounds(data).get(rid)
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
        thread = previous_thread(data, worker, rid)
        r.update(state='running', started_at=time.time(), identity=protected_identity(os.getpid()),
                 resumed=bool(thread))
        if thread:
            r['thread'] = None
        prompt = f'[relay message {message["id"]}]\n{message["text"]}'
        if carried := engine.take_instructions(data, worker, 'turn-prompt'):
            for m in carried:
                m.update(state='sending', submission='attempted', carried_by=rid)
            prompt += f'\n{engine.instruction_text(carried)}'
        relay.save(project.name, data)
    tool = worker['tool']
    served = policy = run_folder = tree = None
    try:
        try:
            capability = confine.probe(tool)
            tree = data.get('worktrees', {}).get(worker.get('worktree'))
            private = checkout(project, rid, tree) if tree else None
            policy = confine.prepare(project, data, worktree=tree)
            cwd = Path(tree['path']) if tree else project.dir
            binary, mount = confine.provider_binary(tool, policy.roots)
            broker.upstream(tool)
            home = create_home(project.name, worker['id'])
            run_folder = Path(tempfile.mkdtemp(prefix='agentop-relay-'))
            shim = run_folder / 'agentop'
            shim.write_text(f'#!/bin/sh\nexec {confine.PYTHON} -IS {confine.RUN_INSIDE}/agent.py cli "$@"\n')
            shim.chmod(0o755)
            served = broker.Broker(run_folder, tool,
                                   lambda request: answer(project, rid, policy, request),
                                   lambda kind, detail: record(project.name, 'worker.denied', worker=worker['id'],
                                                               denied=kind, detail=detail),
                                   guard=broker.OneAgent(tool, thread) if worker.get('no_subagents') else None)
            inner = [confine.PYTHON, '-IS', f'{confine.RUN_INSIDE}/agent.py', 'launch', str(confine.PORT), '--',
                     str(binary), *argv(worker, policy, thread, cwd, [worktrees.INSIDE_GIT] if tree else [])]
            git_binds, git_mounts = private_git_mounts(tree, private, run_folder) if tree else ([], [])
            pinned, memory = claude_memory(project.dir, home, run_folder) if tool == 'claude' else ([], [])
            command = confine.command(
                capability, policy, argv=inner, cwd=cwd,
                env={**environment(tool), 'AGENTOP_RELAY_FOLDER': str(project.dir)}, home=home,
                mounts=[(mount, str(mount)), (inside.__file__, f'{confine.RUN_INSIDE}/agent.py'),
                        (shim, f'{confine.RUN_INSIDE}/bin/agentop'), (run_folder / 'sock', inside.SOCKETS),
                        (run_folder / 'replies', inside.REPLIES), *memory, *git_mounts],
                writable_mounts=[(run_folder / 'requests', inside.REQUESTS), *pinned, *git_binds])
            marker = stream_path(rid)
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'wb') as output, marker.with_suffix('.err').open('wb') as errors:
                process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=output,
                                           stderr=errors)
        except (OSError, ValueError) as exc:
            reject(project, rid, str(exc))
            return
        provider.append(process)
        record(project.name, 'worker.policy-probed', worker=worker['id'], tool=tool, round=len(worker['rounds']),
               platform=capability['platform'], version=capability['version'], provider=str(binary),
               writable=[str(p) for p in policy.roots], resumed=bool(thread), worktree=tree and tree['id'],
               no_subagents=bool(worker.get('no_subagents')))
        watch(project, rid, process, f'{prompt}\n\n{guidance(project.dir, policy.roots)}', stopping,
              lambda: report_planted(confine.set_aside(policy)))
    finally:
        if policy:
            report_planted(confine.repair(policy))
        if served:
            served.close()
        if tree:
            worktrees.publish(project, tree['id'])
        elif policy:
            report_git_locks(project, worker, policy)
        if run_folder:
            shutil.rmtree(run_folder, ignore_errors=True)
        # Only this group was created by Relay for this turn. Its leader is still
        # alive here, so the ID cannot have been recycled to an unrelated group.
        # bwrap dies with the group, and its PID namespace takes every descendant with it.
        kill_group()


def checkout(project, rid, tree):
    """Make or adopt the Worker's worktree outside the state lock, then confirm the round still wants it."""
    worktrees.create(project.name, tree)
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        _, w = current(data, rid)
        known = data['worktrees'][tree['id']]
        if known['state'] not in worktrees.ACTIVE or known['worker'] != w['id']:
            raise relay.Conflict(f'{tree["id"]} no longer belongs to this Worker')
        if known['state'] == 'reserved':
            known['state'] = 'ready'
            meter.event(data, 'worktree.created', worktree=tree['id'], worker=w['id'], path=tree['path'],
                        branch=tree['branch'], base=tree['base'])
            relay.save(project.name, data)
    worktrees.publish(project, tree['id'])
    return worktrees.private_git(project.name, relay.load(project.name)['worktrees'][tree['id']])


def private_git_mounts(tree, private, run_folder):
    """(writable, read-only) mounts which point the checkout's .git at the Worker's private Git directory."""
    pointer = run_folder / 'gitdir'
    pointer.write_text(f'gitdir: {worktrees.INSIDE_GIT}\n')
    fixed = [(private / name, f'{worktrees.INSIDE_GIT}/{name}') for name in ('config', 'objects/info/alternates')]
    return [(private, worktrees.INSIDE_GIT)], [(pointer, f'{tree["path"]}/.git'), *fixed]


def report_git_locks(project, worker, policy):
    """A turn which left an index.lock blocks later Git work. Say who holds it; never remove it."""
    for folder in policy.git_dirs:
        lock = folder / 'index.lock'
        if not os.path.lexists(lock):
            continue
        detail = gitops.describe_lock(lock, folder.parent)
        with relay.locked(project.name, bounded=False):
            data = relay.load(project.name)
            meter.event(data, 'worker.git-lock', worker=worker['id'], path=str(lock), detail=detail)
            engine.queue(data, data['workers'][worker['id']]['coordinator'], f'After {worker["id"]}: {detail}')
            relay.save(project.name, data)


def watch(project, rid, process, prompt, stopping, tidy):
    with relay.locked(project.name, bounded=False):
        data = relay.load(project.name)
        r = budget.rounds(data)[rid]
        tool = data['workers'][r['worker']]['tool']
        turn = native.begin(data, r, tool, prompt)
        relay.save(project.name, data)
    submitted, writing = threading.Event(), threading.Lock()

    def send(content, *, close=False):
        if not writing.acquire(timeout=1):
            return False
        try:
            if process.stdin.closed:
                return False
            process.stdin.write(content)
            process.stdin.flush()
            if close:
                process.stdin.close()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False
        finally:
            writing.release()

    def submit():
        # Claude's input stays open for the interrupt request; Codex reads to the end of it.
        send(native.frame(tool, prompt, turn['input_id']), close=tool == 'codex')
        submitted.set()

    # A large prompt must not block the telemetry and stop loop on a full pipe.
    threading.Thread(target=submit, daemon=True).start()
    deadline = None
    while True:
        code = process.poll()
        tidy()
        interrupt = False
        with relay.locked(project.name, bounded=False):
            data = relay.load(project.name)
            r = budget.rounds(data)[rid]
            m = data['messages'][r['effect']]
            w = data['workers'][r['worker']]
            if m['state'] == 'sending':
                m.update(state='sent', submission='submitted', sent_at=time.time())
            for carried in data['messages'].values():
                if carried.get('carried_by') == rid and carried['state'] == 'sending':
                    carried.update(state='sent', submission='submitted', sent_at=time.time())
            if code is not None:
                r['provider_exit'] = code
            consume(data, r)
            # The service scans rollouts and scope coverage. This watcher also
            # scans its own during a service outage and stops on stale usage.
            refresh_turn(data, r)
            reason, crossing = budget.violation(data, r, time.time())
            if r['amounts'] and (r.get('stream_unknown') or r.get('descendant_stale')):
                reason, crossing = 'unknown provider or descendant stream coverage', None
            if closed(w):
                reason, crossing = 'Worker closed', None
            if reason:
                budget.stop_request(data, r, reason, crossing)
            if (r.get('stop') or stopping) and deadline is None and code is None:
                deadline = time.monotonic() + native.INTERRUPT_SECONDS
                method = 'control-request' if tool == 'claude' else 'sigint'
                interrupt = submitted.is_set() and native.request_interrupt(data, r, method)
                if not interrupt:
                    deadline = time.monotonic()
            answered = r['native']['result_seen']
            if code is not None:
                settle_turn(data, r)
            relay.save(project.name, data)
        if code is not None:
            break
        if interrupt:
            if tool == 'claude':
                send(native.interrupt_frame(rid))
            else:
                native.signal_interrupt(process.pid, f'{confine.RUN_INSIDE}/agent.py')
        if answered and not process.stdin.closed:
            send(b'', close=True)
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    if process.poll() is None:
        proc.terminate_descendants(process.pid)
        try:
            process.wait(proc.GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass  # The caller kills the group.


def refresh_turn(data, r):
    thread = r.get('thread')
    if thread is None:
        return
    worker = data['workers'][r['worker']]
    tool = worker['tool']
    telemetry.collect_provider(data, tool, {thread}, provider_root(tool, worker_home(r['project'], worker['id'])))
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
    r['descendant_stale'] = any(now - (ledger['threads'][meter.identity(tool, scope, child)].get('born')
                                      or r['started_at']) >= r['stale_seconds'] for child in children - observed)


def main():
    project = Projects.find(sys.argv[1])
    if project and project.owner == 'relay':
        run(project, sys.argv[2])


if __name__ == '__main__':
    main()
