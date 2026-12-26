"""A service which dies at any save of a recovery, or runs beside another, leaves one writer and one replacement."""

import threading
import time
import traceback

import pytest

from agentop import ops
from agentop.core import OpsError
from agentop.plugins.relay import (
    control,
    delivery,
    discovery,
    errors,
    launching,
    relay,
    remains,
    selecting,
    store,
)
from tests.integration.agentop.plugins.relay.test_health import world
from tests.integration.agentop.plugins.relay.test_recovery import (
    Crash,
    r,
    unnamed,
    writers,
)
from tests.support.relay import local

__all__ = ['local', 'r', 'world']

# The saves of an undisturbed recovery, from the pass which finds it due (test_every_save_is_covered).
PASSES, SAVES = 12, {'ended': 18, 'limited': 20}


def ended(r):
    r.die()


def limited(r):
    """Its limit lasts for days, so its work moves to another tool."""
    r.edit(unnamed)
    r.limit(r.now + 5 * 86400)


def found_wrong(r, wrong):
    """Up to the last pass before the recovery is due."""
    wrong(r)
    while 'recovery' not in r.w():
        r.service(seconds=5, passes=1)
    r.now = r.w()['recovery']['due_at'] - 6
    r.service(seconds=5, passes=1)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['state'] == 'waiting'


def saves(monkeypatch, at):
    """Call `at(n, before)` before and after the n-th save which changes the state. Returns how many there were."""
    real, count = store.save, [0]

    def save(name, data):
        changed = data != store.load(name)
        count[0] += changed
        if changed:
            at(count[0], True)
        real(name, data)
        if changed:
            at(count[0], False)
    monkeypatch.setattr(store, 'save', save)
    return count


def finish(r, passes=30):
    """The next service's passes, with never more than one agent on the action."""
    for _ in range(passes):
        r.service(seconds=5, passes=1)
        assert len(writers(r)) <= 1


def recovered_once(r):
    data = r.data()
    old, new = data['workers']['W1'], data['workers']['W2']
    assert set(data['workers']) == {'W1', 'W2'}
    assert (old['status'], old['stopped'], old['replaced_by']) == ('replaced', True, 'W2')
    assert (new['status'], new['launch'], new['recovered_from']) == ('open', 'started', 'W1')
    assert writers(r) == [new['session']] and old['session'] not in writers(r)
    assert [e['how'] for e in data['events'] if e['kind'] == 'worker.recovered' and e['worker'] == 'W1'] == ['replaced']
    assert len([e for e in data['events'] if e['kind'] == 'worker.replaced']) == 1
    assert len([e for e in data['events'] if e['kind'] == 'worker.recovery-planned' and e['worker'] == 'W1']) == 1
    assert len(r.said('W1 was replaced by W2')) == 1
    typed = sum('You take over from W1' in t for t in r.local.messages.get(new['session'], ()))
    given = [m['state'] for m in data['messages'].values() if m['target'] == new['session'] and 'You take over from W1' in m['text']]
    # A launch cut off is made again, and its assignment queued again. One whose service died while typing it may have
    # been typed, so it is not typed again; it reads as uncertain after 15 s of the real clock.
    assert typed == 1 or (typed, given) in ((0, ['sending']), (0, ['uncertain']))
    return typed


@pytest.mark.parametrize('wrong', [ended, limited])
def test_every_save_is_covered(r, monkeypatch, wrong):
    found_wrong(r, wrong)
    count = saves(monkeypatch, lambda n, before: None)
    r.service(seconds=5, passes=PASSES)
    assert count[0] == SAVES[wrong.__name__]
    assert recovered_once(r) == 1


@pytest.mark.parametrize('heir', ['a new service', 'one which ran beside it'])
@pytest.mark.parametrize('before', [True, False], ids=['before', 'after'])
@pytest.mark.parametrize(('wrong', 'point'), [(wrong, n + 1) for wrong in (ended, limited) for n in range(SAVES[wrong.__name__])])
def test_a_service_which_dies_at_a_save_of_a_recovery_leaves_one_writer(r, monkeypatch, wrong, point, before, heir):
    beside = discovery.Discovery()
    if heir != 'a new service':
        delivery.tick('pilot', shared=relay.sweep(beside))
    found_wrong(r, wrong)
    save, crashed = store.save, []

    def die(n, is_before):
        if (n, is_before) == (point, before):
            crashed.append(r.data())
            raise Crash
    saves(monkeypatch, die)
    try:
        for _ in range(PASSES):
            r.service(seconds=5, passes=1)
    except Crash:
        # What it kept in memory has gone, and its claims are nobody's.
        launching._LAUNCHING.clear()
        r.found = beside
    monkeypatch.setattr(store, 'save', save)
    assert crashed and len(writers(r)) <= 1
    finish(r, passes=90)
    recovered_once(r)


def together(r, *found):
    """Services which make their passes at the same time, on one state."""
    first, failures = threading.Barrier(len(found)), []

    def passes(mine):
        first.wait()
        for _ in range(8):
            try:
                delivery.tick('pilot', shared=relay.sweep(mine))
            except (errors.Conflict, BlockingIOError):
                time.sleep(0.01)
            except Exception as exc:  # noqa: BLE001 - reported by the test
                failures.append(''.join(traceback.format_exception(exc)))
    threads = [threading.Thread(target=passes, args=(mine,)) for mine in found]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not failures, failures[0]


@pytest.mark.parametrize('wrong', [ended, limited])
def test_two_services_at_once_replace_it_once(r, wrong):
    found_wrong(r, wrong)
    other = discovery.Discovery()
    for _ in range(12):
        r.now += 5
        together(r, r.found, other)
        assert len(writers(r)) <= 1
    recovered_once(r)
    assert sum(launch.role == 'W2' for launch in r.local.launches) == 1
    assert r.local.stops.count(r.worker) == (wrong is limited)


def test_a_new_service_finishes_a_move_whose_old_attempt_would_not_end(r, monkeypatch):
    """The save before the stop is what says that Relay, and not a person, ended the session."""
    found_wrong(r, limited)
    stop = control.stop_session
    monkeypatch.setattr(control, 'stop_session', lambda *a: 'unknown')
    while r.w()['recovery']['state'] != 'stopping':
        r.service(seconds=5, passes=1)
    r.found = discovery.Discovery()
    r.service(seconds=5, passes=4)
    assert len(r.data()['workers']) == 1 and r.w()['moved_at'] and writers(r) == [r.worker]
    monkeypatch.setattr(control, 'stop_session', stop)
    r.found = discovery.Discovery()
    finish(r)
    recovered_once(r)


def test_what_was_told_is_not_told_again_by_the_next_service(r):
    found_wrong(r, ended)
    r.left = remains.Found(blind='no record')
    for _ in range(4):
        r.service(passes=12)
        r.found = discovery.Discovery()
    assert r.w()['recovery']['told'] == ['unproven'] and len(r.said('does not recover W1')) == 1
    assert len(r.events('worker.recovery-held')) == 1


def test_a_replacement_refused_half_way_leaves_the_records_as_they_were(r, monkeypatch):
    found_wrong(r, ended)
    record, refusing = selecting.record_basis, [True]

    def refuse(data, worker, basis):
        if refusing:
            raise errors.Conflict('Refused after the old attempt was closed and the new one recorded')
        return record(data, worker, basis)
    monkeypatch.setattr(selecting, 'record_basis', refuse)
    before = r.w()
    r.service(seconds=5, passes=6)
    data = r.data()
    assert set(data['workers']) == {'W1'} and not r.events('worker.replaced')
    assert {k: v for k, v in r.w().items() if k != 'recovery'} == {k: v for k, v in before.items() if k != 'recovery'}
    assert r.w()['recovery']['because'] == 'refused' and len(r.said('Refused after the old attempt was closed')) == 1
    refusing.clear()
    finish(r)
    recovered_once(r)


def test_an_attempt_not_confirmed_stopped_holds_the_next_launch(r, monkeypatch):
    stop = ops.stop_session

    def failing(*args, **options):
        raise OpsError('tmux did not answer')
    monkeypatch.setattr(ops, 'stop_session', failing)
    r.fox('give-up', 'M1A1', '--learned', 'Another way')
    r.fox('execute', 'M1A1', '--brief', 'Again', '--tool', 'codex')
    r.service(passes=10)
    assert r.w('W2')['launch'] == 'queued' and writers(r) == [r.worker]
    assert r.w('W2')['writer_hold']['text'] == 'W1 is not confirmed stopped: tmux did not answer'
    assert len(r.said('must have one writer')) == 1
    monkeypatch.setattr(ops, 'stop_session', stop)
    r.service(passes=3)
    assert writers(r) == [r.w('W2')['session']]
