"""Two real services on one Relay state, one of them killed at random, while commands and late usage arrive."""

import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import agentop
from agentop.core import Projects
from agentop.plugins.relay import migration
from agentop.service.v3.common.instance import Identity
from tests.support import relay_service
from tests.support.relay_history import World, used, write
from tests.support.relay_saves import _on_disk

SCRIPT = Path(relay_service.__file__)
ROOT = SCRIPT.parents[2]
KILLS, STEERS = 10, 12


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Service:
    def __init__(self, log):
        self.log, self.process = log, None
        self.start()

    def start(self):
        self.port = free_port()
        self.process = run('serve', str(self.port), stdout=self.log, stderr=self.log)

    def kill(self):
        os.kill(self.process.pid, signal.SIGKILL)
        self.process.wait()

    def reuse(self):
        base = f'http://127.0.0.1:{self.port}/api/v3'
        auth = httpx.post(f'{base}/auth', json={'name': 'test'},
                          headers={'Authorization': f'Bearer {Identity.load_or_create().token}'}).json()
        return httpx.get(f'{base}/plugin/relay/reuse', headers={'Authorization': f'Bearer {auth["token"]}'}).json()


def run(*args, **options):
    env = {**os.environ, 'PYTHONPATH': f'{Path(agentop.__file__).parents[1]}:{ROOT}'}
    return subprocess.Popen([sys.executable, str(SCRIPT), *args], env=env, text=True, **options)


def command(session, *args):
    process = run('command', session, 'relay', *args, '--json', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = process.communicate(timeout=60)
    assert process.returncode == 0, err
    return json.loads(out)


def until(found, seconds=60):
    deadline = time.monotonic() + seconds
    while not (value := found()):
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.1)
    return value


@pytest.mark.parametrize('schema', (2, 3))
def test_nothing_is_lost_or_done_twice_with_one_of_two_services_killed(tmp_path, schema):
    with pytest.MonkeyPatch.context() as patch:
        world = World(tmp_path / 'home', patch)
        # Only the setting up is this process's; time and sessions are the real and the fake services' from here on.
        world.project('p', actions=3)
        ended = world.workers('p', ['codex'] * 6)
        for thread in ended:
            world.rollout(thread, used(time.time(), 5, 5))
        if schema == 3:
            migration.migrate(Projects.find('p'), apply=True)
    env = pytest.MonkeyPatch()
    root = tmp_path / 'home'
    for name, value in {'HOME': root, 'AGENTOP_HOME': root / 'state', 'AGENTOP_PLUGIN_DIRS': '', 'CODEX_HOME': root / 'codex',
                        'CLAUDE_CONFIG_DIR': root / 'claude', 'AGENTOP_TMUX_SOCKET': f'two-services-{os.getpid()}'}.items():
        env.setenv(name, str(value))
    path = Projects.meta_dir('p') / 'relay.json'
    choose, tokens = random.Random(), dict.fromkeys(ended, 5)
    for role in ('paxton', 'fox'):
        relay_service.effect('start', f'p-{role}', tool='codex', project='p', conversation=f'p-{role}-thread', pid=1)
    log = (tmp_path / 'log').open('w')
    services = [Service(log), Service(log)]
    try:
        def state():
            return _on_disk(path)

        def spend():
            """Usage of a Worker which ended long ago."""
            thread, step = choose.choice(ended), choose.randint(1, 9)
            tokens[thread] += step
            found, = (root / 'codex/sessions').rglob(f'*{thread}.jsonl')
            write(found, used(time.time(), tokens[thread], step))

        command('p-fox', 'fox', 'execute', 'M1A2', '--brief', 'Work', '--tool', 'codex')
        until(lambda: any(w['action'] == 'M1A2' and w['launch'] == 'started' for w in state()['workers'].values()))
        until(lambda: all(s.process.poll() is None for s in services))
        kills, steers = 0, []
        while kills < KILLS or len(steers) < STEERS:
            if len(steers) < STEERS:
                steers.append(command('p-fox', 'fox', 'steer', 'M1A2', '--text', f'Step {len(steers)}')['instruction'])
            spend()
            time.sleep(choose.uniform(0, 0.6))
            if kills < KILLS:
                # Usually one which has been up for a while, sometimes one still starting.
                victim = choose.choice(services)
                victim.kill()
                victim.start()
                kills += 1
            if kills == KILLS // 2:
                command('p-fox', 'fox', 'execute', 'M1A3', '--brief', 'Work', '--tool', 'codex') if not any(
                    w['action'] == 'M1A3' for w in state()['workers'].values()) else None
            assert all(s.process.poll() is None for s in services), (tmp_path / 'log').read_text()[-3000:]

        def settled():
            data = state()
            metered = sum(r['tokens']['noncached'] for r in data['usage_v1']['rows'].values())
            return (metered >= sum(tokens.values()) and all(data['messages'][mid]['state'] in ('sent', 'uncertain') for mid in steers)
                    and all(w['launch'] not in ('queued', 'starting') for w in data['workers'].values()))

        until(settled)
        reports = until(lambda: (r := [s.reuse() for s in services]) and all(one['hits'] > 5 for one in r) and r)
        assert all(r['active'] and not r['differed'] and 'error' not in r['fallbacks'] for r in reports), reports
        spend()
        until(settled)
        data = state()
        by_thread = dict.fromkeys(ended, 0)
        for row in data['usage_v1']['rows'].values():
            by_thread[row['thread']] = by_thread.get(row['thread'], 0) + row['tokens']['noncached']
        assert by_thread == tokens
        sent = [row['text'].partition('\n')[0] for row in relay_service.effects('send')]
        assert len(sent) == len(set(sent)), 'a message was sent twice'
        for mid in steers:
            message, done = data['messages'][mid], sent.count(f'[relay message {mid}]')
            assert done == 1 or (message['state'] == 'uncertain' and done == 0)
        started = [row['session'] for row in relay_service.effects('start')]
        assert len(started) == len(set(started)), 'a session was started twice'
        for w in data['workers'].values():
            if w['action'] in ('M1A2', 'M1A3'):
                assert started.count(w['session']) == 1 or w['launch'] in ('uncertain', 'failed')
        for action in ('M1A2', 'M1A3'):
            running = [w for w in data['workers'].values() if w['action'] == action and w['session'] in relay_service.live()]
            assert len(running) <= 1
        ids = [e['id'] for e in data['events']]
        assert len(ids) == len(set(ids))
        print(schema, reports, len(sent), len(started), {data['messages'][m]['state'] for m in steers})
    finally:
        for service in services:
            service.kill()
        log.close()
        env.undo()
