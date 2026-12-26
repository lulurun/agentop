"""One launch at a time over the saved record: rival starters, claims taken or left behind, and records from before."""

import copy
import threading
import time

import pytest

from agentop import harnesses
from agentop.core import Sessions
from agentop.plugins.relay import delivery, engine, launching, relay
from tests.integration.agentop.plugins.relay.test_launch_failures import (
    dead_claim,
    execute,
    fox,
    worker,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']


def edit(change):
    with relay.locked('pilot'):
        data = engine.load('pilot')
        result = change(data)
        engine.save('pilot', data)
    return result


def events(kind):
    return [e for e in engine.load('pilot')['events'] if e['kind'] == kind]


def launched(local, wid):
    return sum(launch.name == worker(wid)['session'] for launch in local.launches)


def passes(count=2):
    """Service passes started at the same moment, each going on until it has had the state lock. Returns what failed."""
    gate, failed = threading.Barrier(count), []

    def run():
        gate.wait()
        until = time.monotonic() + 20
        while time.monotonic() < until:
            try:
                return delivery.tick('pilot')
            except BlockingIOError:
                time.sleep(0.005)
            except Exception as exc:
                failed.append(exc)
                return
        failed.append(TimeoutError('it never had the lock'))

    threads = [threading.Thread(target=run) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return failed


def test_rival_starters_of_one_queued_worker_make_one_launch(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    agent = harnesses.get_agent('codex')
    real, claims = agent.start_session, []

    def start(cwd, short_name, params, *, name, on_progress=None):
        claims.append(worker(wid)['launch_claim']['token'])
        # Long enough for the others to look at the claimed launch.
        time.sleep(0.3)
        return real(cwd, short_name, params, name=name, on_progress=on_progress)

    monkeypatch.setattr(agent, 'start_session', start)
    assert passes(4) == []
    assert len(claims) == 1 and launched(local, wid) == 1
    w = worker(wid)
    assert w['launch'] == 'started' and 'launch_claim' not in w and events('worker.launch-failed') == []


OUTCOMES = {
    'started': {'started': {'pid': 1, 'started_at': 1.0, 'conversation': 'late', 'stages': {'shell': 1.0}, 'mark': None}},
    'failed': {'failure': launching.launch_failure('No shell', 'shell_not_ready', True, 'w')},
    'held': {'held': ('remains', 'W0 left something')},
    'ended': {'ended': True},
}
TAKEN = {
    'claimed again': lambda w: w.update(launch='starting', launch_claim=dead_claim()),
    'settled': lambda w: (w.pop('launch_claim'), w.update(launch='uncertain', launch_failure={'reason': 'interrupted'})),
    'queued again': lambda w: (w.pop('launch_claim'), w.update(launch='queued')),
    'adopted': lambda w: (w.pop('launch_claim'), w.update(launch='started', launch_identity={'pid': 5, 'started_at': 5.0})),
}


@pytest.mark.parametrize('outcome', OUTCOMES)
@pytest.mark.parametrize('taken', TAKEN)
def test_a_starter_whose_claim_was_taken_changes_nothing_of_the_new_state(local, taken, outcome):
    p = pilot(local)
    wid = execute(local, p)
    project = relay.Projects.find('pilot')
    plan = edit(lambda data: launching.claim_launch(project, data, data['workers'][wid]))
    edit(lambda data: TAKEN[taken](data['workers'][wid]))
    before = copy.deepcopy(engine.load('pilot'))
    launching.record_launch(project, plan, OUTCOMES[outcome])
    after = engine.load('pilot')
    assert after['workers'] == before['workers'] and after['events'] == before['events']
    assert after['messages'] == before['messages']


def test_an_interrupted_claim_is_settled_once(local):
    p = pilot(local)
    wid = execute(local, p)
    edit(lambda data: data['workers'][wid].update(launch='starting', launch_claim=dead_claim()))
    assert passes(4) == []
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'failed' and w['launch_failure']['reason'] == 'interrupted' and 'launch_claim' not in w
    assert w['error'] == w['launch_failure']['message'] and launched(local, wid) == 0
    assert len(events('worker.launch-failed')) == 1
    told = [m for m in engine.load('pilot')['messages'].values() if m['target'] == 'fox' and 'did not start' in m['text']]
    assert len(told) == 1


def test_an_old_denied_launch_without_evidence_reads_as_certain_and_relaunches(local):
    p = pilot(local)
    wid = execute(local, p)
    edit(lambda data: data['workers'][wid].update(launch='denied', error='No permission'))
    delivery.tick('pilot')
    assert worker(wid)['launch'] == 'denied' and launched(local, wid) == 0
    shown = relay_command(local, 'status', '--project', 'pilot')['launch_failures'][wid]
    assert (shown['certain'], shown['reason'], shown['message']) == (True, 'unknown', 'No permission')
    assert fox(local, p, 'relaunch', 'M1A1')['attempt'] == 2
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'started' and 'error' not in w and launched(local, wid) == 1
    attempt, = w['launch_attempts']
    assert (attempt['launch'], attempt['failure']) == ('denied', None)


def test_an_old_uncertain_launch_without_evidence_is_adopted(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    edit(lambda data: data['workers'][wid].update(launch='uncertain', error='No answer'))
    session = type('S', (), {'project': 'pilot', 'tool': 'codex', 'pid': 9, 'started_at': 5.0})()
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: session if sid == worker(wid)['session'] else None)
    project = relay.Projects.find('pilot')
    edit(lambda data: launching.adopt_late(project, data, data['workers'][wid]))
    w = worker(wid)
    assert w['launch'] == 'started' and w['launch_identity'] == {'pid': 9, 'started_at': 5.0} and 'error' not in w
    assert w['launch_adopted']['failure'] is None and launched(local, wid) == 0


def test_an_old_record_without_a_launch_is_neither_launched_nor_given_one(local):
    p = pilot(local)
    wid = execute(local, p)
    edit(lambda data: (data['workers'][wid].pop('launch'),
                       data['workers'][wid].update(status='accepted', stopped=True, closed_at=1.0)))
    before = worker(wid)
    delivery.tick('pilot')
    assert worker(wid) == before and launched(local, wid) == 0


def test_an_old_started_record_without_a_mark_is_ended_by_its_identity(local):
    p = pilot(local)
    wid = execute(local, p)
    delivery.tick('pilot')
    edit(lambda data: [data['workers'][wid].pop(key, None) for key in ('process_mark', 'launch_seconds')])
    fox(local, p, 'give-up', 'M1A1', '--learned', 'Wrong brief')
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'started' and w['stopped'] is True and w['session'] in local.stops
