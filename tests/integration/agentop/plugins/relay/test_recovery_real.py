"""One writer with real shells, a private tmux server and real processes: what outlives an agent, and a late start."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from agentop import harnesses, ops
from agentop.core import launch as launcher
from agentop.core import tmux
from agentop.plugins.relay import (
    delivery,
    discovery,
    engine,
    health,
    notices,
    proving,
    recovery,
    relay,
)
from agentop.plugins.relay import recovery_policy as policy
from tests.integration.agentop.plugins.relay.test_launch_ends import (
    system_path,
    tmux_sessions,
)
from tests.support.fixtures import own_processes, tmux_server
from tests.support.launch_shells import Agent, agents_in, shell, starter
from tests.support.relay import local, pilot, relay_command

__all__ = ['local', 'own_processes', 'shell', 'system_path', 'tmux_server']

pytestmark = [pytest.mark.usefixtures('own_processes'),
              pytest.mark.skipif(not sys.platform.startswith('linux'), reason='needs /proc'),
              pytest.mark.parametrize('shell', ['bash'], indirect=True)]

WRITER = ('import os, sys, time\n'
          'if os.fork(): os._exit(0)\n'
          'os.setsid()\n'
          'open(sys.argv[1] + ".pid", "w").write(str(os.getpid()))\n'
          'while True: open(sys.argv[1], "a").write("x"); time.sleep(0.05)\n')


def git(folder, *args):
    return subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *args], cwd=folder, check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def real(local, system_path, shell, monkeypatch, tmp_path):
    """A project whose codex is fakeagent in a real shell, and the service's passes on a clock that can be moved."""
    w = SimpleNamespace(offset=0.0, found=discovery.Discovery(), left=[], agents=[], limits=30.0, most=0)
    w.p = pilot(local)
    clock = SimpleNamespace(time=lambda: time.time() + w.offset, strftime=time.strftime, localtime=time.localtime,
                            sleep=time.sleep, monotonic=time.monotonic)
    for module in (health, notices, proving, recovery):
        monkeypatch.setattr(module, 'time', clock)
    listed = relay.Session.list_all
    monkeypatch.setattr(relay.Session, 'list_all', lambda: {**listed(), **tmux_sessions()})

    def start(cwd, short_name, params, *, name, on_progress=None):
        # Its real limits are 90 s for the shell; a test shortens them.
        started = launcher.launch(Agent(shell_timeout=w.limits), 'fakeagent', str(cwd), name=name)
        local.conversations[name] = f'conversation-{name}'
        w.agents.append(started.pid)
        return started
    monkeypatch.setattr(harnesses.get_agent('codex'), 'start_session', start)

    def stop(sid, project=None):
        relay.Session.kill(sid)
        return {'id': sid}
    monkeypatch.setattr(ops, 'stop_session', stop)
    w.data = lambda: engine.load('pilot')
    w.w = lambda wid='W1': w.data()['workers'][wid]

    def running():
        return [sid for sid in tmux_sessions() if agents_in(sid)]
    w.running = running

    def fox(*args, code=0):
        local.here.session = w.p.fox
        return relay_command(local, 'fox', *args, code=code)
    w.fox = fox

    def service(seconds=11, passes=1):
        for _ in range(passes):
            w.offset += seconds
            delivery.tick('pilot', shared=relay.sweep(w.found))
            w.most = max(w.most, len(running()))
    w.service = service
    yield w
    for pid in (*w.left, *w.agents):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def wait(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not (found := predicate()):
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.02)
    return found


def leave_writer(real, session, path):
    """What an agent leaves when it starts a command which leaves its terminal: a daemon that goes on writing."""
    script = path.parent / 'writer.py'
    script.write_text(WRITER)
    tmux.run('split-window', '-d', '-c', str(path.parent), '-t', tmux.agent_pane(session), f'{sys.executable} {script} {path}; sleep 60')
    pid = int(wait(lambda: (f := path.with_name(path.name + '.pid')).exists() and f.read_text()))
    real.left.append(pid)
    return pid


def kill_agent(real, wid='W1'):
    pid = real.w(wid)['launch_identity']['pid']
    psutil.Process(pid).kill()

    def gone():
        try:
            return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True

    wait(gone)


def test_a_killed_agent_is_replaced_in_its_worktree_with_everything_in_place(real, shell):
    shell.open_gate()
    repo = real.p.folder / 'code' / 'repo'
    repo.mkdir(parents=True)
    git(repo, 'init', '-q', '-b', 'main')
    (repo / 'a.txt').write_text('base\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'base')
    real.fox('execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex', '--worktree', str(repo))
    real.service(passes=2)
    tree = real.data()['worktrees'][real.w()['worktree']]
    folder = Path(tree['path'])
    (folder / 'done.txt').write_text('committed\n')
    git(folder, 'add', '.')
    git(folder, 'commit', '-q', '-m', 'step one')
    (folder / 'a.txt').write_text('edited\n')
    (folder / 'new.txt').write_text('untracked\n')
    before = git(folder, 'status', '--porcelain'), git(folder, 'rev-parse', 'HEAD')
    kill_agent(real)
    real.service(passes=14)
    new = real.w('W2')
    assert new['launch'] == 'started' and new['worktree'] == real.w()['worktree'] and real.running() == [new['session']]
    assert (git(folder, 'status', '--porcelain'), git(folder, 'rev-parse', 'HEAD')) == before
    assert (folder / 'a.txt').read_text() == 'edited\n' and (folder / 'new.txt').read_text() == 'untracked\n'
    prompt = new['replacement']['prompt']
    assert '1 commits after the base, with 2 uncommitted or untracked entries' in prompt and 'new.txt' in prompt
    assert real.most == 1
    assert git(repo, 'stash', 'list') == ''


def test_a_daemon_it_left_writing_holds_the_replacement_until_it_ends(real, shell):
    shell.open_gate()
    real.fox('execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex')
    real.service(passes=2)
    assert real.w()['process_mark']['pid'] == real.w()['launch_identity']['pid']
    written = real.p.folder / 'out'
    daemon = leave_writer(real, real.w()['session'], written)
    kill_agent(real)
    real.service(passes=20)
    size = written.stat().st_size
    assert len(real.data()['workers']) == 1 and real.w()['recovery']['because'] == 'unproven'
    assert f'PID {daemon}' in real.w()['recovery']['text']
    seen = real.fox('inspect', 'W1')
    assert any(f'PID {daemon}' in t for t in seen['still_running'] + seen['cannot_tell'])
    real.fox('recover', 'W1', code=3)
    # Its terminal was closed; the daemon is not Relay's to end.
    wait(lambda: written.stat().st_size > size)
    os.kill(daemon, signal.SIGKILL)
    wait(lambda: not psutil.pid_exists(daemon))
    real.service(passes=8)
    assert real.w('W2')['launch'] == 'started' and real.running() == [real.w('W2')['session']] and real.most == 1


def test_a_shell_slower_than_its_limit_is_launched_again_and_the_late_one_starts_nothing(real, shell):
    """The delayed startup seen in use: the first shell gets ready only after Relay gave the launch up."""
    real.limits = 1.0
    real.fox('execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex')
    real.service()
    assert (real.w()['launch'], real.w()['launch_failure']['reason']) == ('failed', 'shell_not_ready')
    assert not real.running()
    real.service(passes=2)
    assert real.w()['recovery']['cause'] == 'shell_not_ready'
    # The first shell goes on now, before the second launch.
    shell.open_gate()
    time.sleep(0.5)
    assert not real.running()
    real.limits = 30.0
    real.service(passes=10)
    w = real.w()
    assert w['launch'] == 'started' and len(real.data()['workers']) == 1 and len(real.agents) == 1
    assert real.running() == [w['session']] and real.most == 1
    assert w['recoveries'][0]['how'] == 'relaunched' and policy.used(real.data(), w) == 1


def test_a_second_agent_in_the_old_terminal_before_the_launch_holds_it(real, shell):
    """Someone starts the old tool again by hand in its kept terminal, between the proof and the launch."""
    shell.open_gate()
    real.fox('execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex')
    real.service(passes=2)
    session = real.w()['session']
    kill_agent(real)
    tmux.run('send-keys', '-t', tmux.agent_pane(session), 'fakeagent', 'Enter')
    wait(lambda: agents_in(session))
    real.service(passes=20)
    assert len(real.data()['workers']) == 1 and real.running() == [session]
    assert 'something runs in its terminal' in real.w()['recovery']['text']


# Claims and carries out W1's launch as a service does, up to `point`, where it prints `there` and waits to be killed.
STARTER = """
import time
from agentop import harnesses
from agentop.core import launch as launcher
from agentop.plugins.relay import engine, launching, relay
from tests.support.launch_shells import Agent

def there(*args):
    print('there', flush=True)
    time.sleep(120)

harnesses.get_agent('codex').start_session = lambda cwd, short_name, params, *, name, on_progress=None: (
    launcher.launch(Agent(shell_timeout=60.0), 'fakeagent', str(cwd), name=name))
if {point!r} != 'shell':
    setattr(launching, {point!r}, there)
project = relay.Projects.find('pilot')
with relay.locked('pilot'):
    data = engine.load('pilot')
    plan = launching.claim_launch(project, data, data['workers']['W1'])
    engine.save('pilot', data)
launching.carry_out(project, [plan])
"""


def killed_starter(real, point):
    """The launch as a service leaves it which is killed at `point`."""
    real.fox('execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex')
    session = real.w()['session']
    child = starter(STARTER.format(point=point))
    try:
        if point == 'shell':
            wait(lambda: (launcher.launch_dir(session) / 'cmd').exists(), 30)
        else:
            assert child.stdout.readline() == 'there\n', child.stdout.read()
        # While its starter lives, a pass leaves the launch alone.
        real.service(seconds=0)
        assert real.w()['launch'] == 'starting' and real.w()['launch_claim']['pid'] == child.pid
    finally:
        child.kill()
        child.communicate()
    return session


@pytest.mark.parametrize('point', ['run_launch', 'shell'])
def test_a_launch_whose_starter_is_killed_before_the_agent_is_a_confirmed_failure(real, shell, point):
    session = killed_starter(real, point)
    real.service(seconds=0)
    w = real.w()
    assert (w['launch'], w['launch_failure']['reason'], w['launch_failure']['confirmed']) == ('failed', 'interrupted', True)
    assert 'launch_claim' not in w and (session in tmux_sessions()) == (point == 'shell')
    # The interrupted shell gets ready only now: it starts nothing, and the retry starts one agent.
    shell.open_gate()
    time.sleep(0.5)
    assert not real.running()
    assert real.fox('relaunch', 'M1A1')['launch'] == 'queued'
    real.service(passes=2)
    assert real.w()['launch'] == 'started' and real.running() == [session] and len(real.agents) == 1
    assert len([e for e in real.data()['events'] if e['kind'] == 'worker.launch-failed']) == 1


def test_an_agent_whose_starter_was_killed_before_recording_it_is_taken_over(real, shell, local):
    shell.open_gate()
    session = killed_starter(real, 'record_launch')
    pid, = agents_in(session)
    real.left.append(pid)
    local.conversations[session] = 'taken-over'
    real.service(seconds=0, passes=2)
    w = real.w()
    assert w['launch'] == 'started' and w['launch_identity']['pid'] == w['process_mark']['pid'] == pid
    assert 'launch_claim' not in w and 'launch_failure' not in w
    assert agents_in(session) == [pid] and real.agents == []
    assert [e['kind'] for e in real.data()['events'] if e['kind'].startswith('worker.launch')] == ['worker.launch-recovered']
    assert sum('You are Worker W1' in text for text in local.messages[session]) == 1
