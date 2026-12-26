"""A Worker ended while its launch is in flight: nothing is called stopped until nothing of the launch can run."""

import json
import os
import threading
import time

import pytest

from agentop import harnesses, ops
from agentop.core import Sessions, StartFailed, StartFailure, tmux
from agentop.core import launch as launcher
from agentop.core import records as registry
from agentop.plugins.relay import budget, delivery, engine, launching, relay
from tests.integration.agentop.core.test_launch_stages import wait_until
from tests.integration.agentop.plugins.relay.test_launch_failures import (
    dead_claim,
    execute,
    fox,
    worker,
)
from tests.support.launch_shells import Agent, agents_in, shell
from tests.support.relay import document, local, pilot, relay_command

__all__ = ['local', 'shell']

STAGES = ('before', 'shell', 'agent')
SYSTEM_PATH = os.environ['PATH']
CROSSING = {'scope': 'action', 'observed': 2, 'limit': 1}


def launches_of(local, session):
    return [launch for launch in local.launches if launch.name == session]


class Stage:
    """Runs `act` once at one stage of the next codex launch, as another process ending the Worker would."""

    def __init__(self, local, monkeypatch, stage, act):
        self.local, self.stage, self.act = local, stage, act
        self.withdrawn, self.killed, self.stops, self.done = [], [], [], False
        agent = harnesses.get_agent('codex')
        real_start, real_run = agent.start_session, launching.run_launch

        def run(project, plan):
            if stage == 'before':
                self.fire(plan['session'])
            return real_run(project, plan)

        def start(cwd, short_name, params, *, name, on_progress=None):
            if stage == 'shell':
                # Its tmux session exists and its shell has not taken the launch yet.
                self.pending = name
                self.fire(name)
                self.pending = None
                if name in self.withdrawn:
                    raise StartFailed('The start was ended before the shell was ready', name,
                                      reason=StartFailure.WITHDRAWN, why='withdrawn')
            elif stage == 'agent':
                self.fire(name)
            return real_start(cwd, short_name, params, name=name, on_progress=on_progress)

        self.pending = None
        monkeypatch.setattr(launching, 'run_launch', run)
        monkeypatch.setattr(agent, 'start_session', start)
        monkeypatch.setattr(Sessions, 'start_pending', lambda sid: sid == self.pending)
        monkeypatch.setattr(Sessions, 'withdraw_start', lambda sid: sid == self.pending and not self.withdrawn.append(sid))
        monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
        monkeypatch.setattr(Sessions, 'pane_busy', lambda sid: False)
        listed = relay.Session.list_all
        monkeypatch.setattr(relay.Session, 'list_all', lambda: {
            **listed(), **({sid: 0 for sid in self.withdrawn if sid not in self.killed})})
        monkeypatch.setattr(relay.Session, 'kill', self.killed.append)
        real_stop = ops.stop_session

        def stop(sid, project=None):
            w = next((w for w in engine.load('pilot')['workers'].values() if w['session'] == sid), None)
            if w is not None:
                self.stops.append((sid, bool(w.get('stopped'))))
            return real_stop(sid, project=project)

        monkeypatch.setattr(ops, 'stop_session', stop)

    def fire(self, session):
        if self.done:
            return
        self.done = True
        self.act()
        # Another pass meanwhile, as the service's own would run.
        delivery.tick('pilot')
        w = next(w for w in engine.load('pilot')['workers'].values() if w['session'] == session)
        self.during = {k: w.get(k) for k in ('launch', 'stopped')}


def settle_all():
    for _ in range(3):
        delivery.tick('pilot')


def check_ended(local, ended, w, stage, *, launch=None):
    """What every ending shares: called stopped only once nothing of the launch runs, and only by stopping it."""
    session = w['session']
    assert ended.during == {'launch': 'starting', 'stopped': None}
    assert w['stopped'] is True and 'launch_claim' not in w
    assert session not in local.live
    started = launches_of(local, session)
    if stage == 'before':
        assert started == [] and ended.stops == [] and w['launch'] == (launch or 'withdrawn')
    elif stage == 'shell':
        assert started == [] and ended.withdrawn == [session] and ended.killed == [session]
        assert ended.stops == []
    else:
        assert len(started) == 1
        # The session it started was stopped by identity before the Worker was called stopped.
        assert ended.stops == [(session, False)]


@pytest.mark.parametrize('stage', STAGES)
def test_give_up_while_starting_stops_what_it_starts(local, monkeypatch, stage):
    p = pilot(local)
    ended = Stage(local, monkeypatch, stage, lambda: fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief'))
    wid = execute(local, p)
    settle_all()
    w = worker(wid)
    assert w['status'] == 'failed'
    check_ended(local, ended, w, stage)
    told = [m['text'] for m in engine.load('pilot')['messages'].values() if m['target'] == 'fox']
    assert not any('did not start' in t or 'uncertain' in t for t in told)


@pytest.mark.parametrize('stage', STAGES)
def test_stop_worker_while_starting_says_stopping_then_stops_it(local, monkeypatch, stage):
    p = pilot(local)
    said = []
    ended = Stage(local, monkeypatch, stage, lambda: said.append(fox(local, p, 'stop-worker', wid, '--reason', 'Wrong')))
    wid = execute(local, p)
    settle_all()
    w = worker(wid)
    assert said[0]['outcome'] == 'stopping'
    check_ended(local, ended, w, stage, launch='operator-stopped')
    assert w['launch'] == 'operator-stopped' and w['status'] == 'open'
    assert w['operator_stop']['outcome'] == ('terminated' if stage == 'agent' else 'not-started')


@pytest.mark.parametrize('stage', STAGES)
def test_a_budget_stop_while_starting_waits_for_the_launch_then_stops_it(local, monkeypatch, stage):
    p = pilot(local)
    exhausted = []
    monkeypatch.setattr(budget, 'exhausted', lambda data, plan, action: CROSSING if exhausted else None)
    ended = Stage(local, monkeypatch, stage, lambda: exhausted.append(1))
    wid = execute(local, p)
    settle_all()
    w = worker(wid)
    check_ended(local, ended, w, stage, launch='budget-stopped')
    assert w['launch'] == 'budget-stopped'
    assert w['budget_stop']['outcome'] == ('terminated' if stage == 'agent' else 'not-started')
    told = [m['text'] for m in engine.load('pilot')['messages'].values() if m['target'] == 'fox']
    assert sum(f'{wid} was stopped' in t for t in told) == 1


def consult(local, p):
    local.here.session = p.fox
    qid = relay_command(local, 'fox', 'confirm', '--action', 'M1A1', '--close-as', 'done',
                        '--question', 'May we close?', '--recommend', 'approve done')['id']
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'consult', qid, '--recommend', 'approve done', '--tool', 'codex')['worker']


def close(local, p):
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Done for now')


def replace_plan(local, p):
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(1)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'Next direction')


@pytest.mark.parametrize('end', [close, replace_plan])
@pytest.mark.parametrize('stage', STAGES)
def test_a_consult_ended_by_close_or_a_new_plan_while_starting(local, monkeypatch, stage, end):
    p = pilot(local)
    ended = Stage(local, monkeypatch, stage, lambda: end(local, p))
    wid = consult(local, p)
    settle_all()
    w = worker(wid)
    assert w['status'] == 'failed'
    check_ended(local, ended, w, stage)


def test_a_retry_of_the_action_waits_until_the_ended_launch_settles(local, monkeypatch):
    p = pilot(local)
    seen = []

    def act():
        fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief')
        seen.append(fox(local, p, 'execute', 'M1A1', '--brief', 'Second try', '--tool', 'codex')['worker'])

    ended = Stage(local, monkeypatch, 'agent', act)
    first = execute(local, p)
    delivery.tick('pilot')
    # The retry was not launched beside the first.
    assert worker(seen[0])['launch'] in ('queued', 'starting', 'started')
    settle_all()
    assert worker(first)['stopped'] and ended.stops == [(worker(first)['session'], False)]
    assert worker(seen[0])['launch'] == 'started'
    assert [sid for sid in local.live if sid in (worker(first)['session'], worker(seen[0])['session'])] == [
        worker(seen[0])['session']]
    # When the retry launched, the first had already been stopped.
    order = [launch.name for launch in local.launches]
    assert order.index(worker(seen[0])['session']) > order.index(worker(first)['session'])


def test_a_retry_is_not_claimed_while_the_ended_launch_is_in_flight(local, monkeypatch):
    p = pilot(local)
    claimed = []

    def act():
        fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief')
        retry = fox(local, p, 'execute', 'M1A1', '--brief', 'Second try', '--tool', 'codex')['worker']
        delivery.tick('pilot')
        claimed.append(worker(retry)['launch'])

    Stage(local, monkeypatch, 'agent', act)
    execute(local, p)
    delivery.tick('pilot')
    assert claimed == ['queued']


@pytest.mark.parametrize('started', [False, True])
def test_a_launcher_that_died_after_the_end_was_asked_is_settled_then_stopped(local, monkeypatch, started):
    p = pilot(local)
    wid = execute(local, p)
    data = engine.load('pilot')
    w = data['workers'][wid]
    w.update(launch='starting', launch_claim=dead_claim())
    engine.save('pilot', data)
    fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief')
    session = w['session']
    if started:
        # The dead launcher's agent runs, and its session record says so.
        ops.start('codex', str(p.folder), wid, {}, name=session, project='pilot')
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: False)
    stops = []
    real_stop = ops.stop_session
    monkeypatch.setattr(ops, 'stop_session', lambda sid, project=None: stops.append(sid) or real_stop(sid, project))
    settle_all()
    w = worker(wid)
    assert w['stopped'] is True and session not in local.live
    assert stops == ([session] if started else [])


def test_a_launch_whose_claim_was_taken_stops_the_session_it_started(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('codex')
    real = agent.start_session

    def start(cwd, short_name, params, *, name, on_progress=None):
        started = real(cwd, short_name, params, name=name, on_progress=on_progress)
        with relay.locked('pilot'):
            data = engine.load('pilot')
            data['workers'][short_name]['launch_claim'] = {**data['workers'][short_name]['launch_claim'],
                                                            'token': 'someone else'}
            engine.save('pilot', data)
        return started

    monkeypatch.setattr(agent, 'start_session', start)
    wid = execute(local, p)
    session = worker(wid)['session']
    project = relay.Projects.find('pilot')
    with relay.locked('pilot'):
        data = engine.load('pilot')
        plan = launching.claim_launch(project, data, data['workers'][wid])
        engine.save('pilot', data)
    launching.record_launch(project, plan, launching.run_launch(project, plan))
    assert session in local.stops and session not in local.live


def test_stop_worker_on_a_session_not_started_yet_is_never_reported_not_running(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    project = relay.Projects.find('pilot')
    with relay.locked('pilot'):
        data = engine.load('pilot')
        launching.claim_launch(project, data, data['workers'][wid])
        engine.save('pilot', data)
    assert registry.load()['sessions'].get(worker(wid)['session']) is None
    result = fox(local, p, 'stop-worker', wid, '--reason', 'Wrong')
    assert result['outcome'] == 'stopping' and not worker(wid).get('stopped')
    assert worker(wid)['operator_stop']['outcome'] == 'stopping'


def tmux_sessions():
    found = tmux.run('list-sessions', '-F', '#{session_name}', text=True)
    return {name: 0 for name in found.stdout.split()}


@pytest.fixture
def system_path(local, monkeypatch):
    """The fakes first, then the system's tools, so the shells and tmux run."""
    monkeypatch.setenv('PATH', f'{local.root / "bin"}:{SYSTEM_PATH}')


def test_give_up_during_a_real_slow_shell_withdraws_at_once_and_starts_nothing(local, system_path, shell, monkeypatch,
                                                                               tmp_path):
    if shell.name not in ('bash', 'zsh'):
        pytest.skip('bash and zsh')
    p = pilot(local)
    listed = relay.Session.list_all
    monkeypatch.setattr(relay.Session, 'list_all', lambda: {**listed(), **tmux_sessions()})
    agent = harnesses.get_agent('codex')
    monkeypatch.setattr(agent, 'start_session', lambda cwd, short_name, params, *, name, on_progress=None:
                        launcher.launch(Agent(shell_timeout=30.0), 'fakeagent', str(tmp_path), name=name))
    wid = execute(local, p)
    session = worker(wid)['session']
    pass_ = threading.Thread(target=delivery.tick, args=('pilot',))
    pass_.start()
    assert wait_until(lambda: (launcher.launch_dir(session) / 'cmd').exists())
    assert worker(wid)['launch'] == 'starting'
    asked = time.monotonic()
    fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief')
    delivery.tick('pilot')
    assert not worker(wid).get('stopped')
    pass_.join(10)
    assert not pass_.is_alive() and time.monotonic() - asked < 5.0
    shell.open_gate()
    settle_all()
    w = worker(wid)
    assert w['stopped'] is True and w['launch_failure']['reason'] == 'withdrawn'
    assert session not in tmux_sessions() and agents_in(session) == []
    assert not launcher.launch_dir(session).exists()
