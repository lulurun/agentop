"""Each launch transition: the whole record after it, so that a field kept or cleared by mistake shows."""

import copy

import pytest

from agentop.plugins.relay import worker_launch as launch

CLAIM = {'pid': 7, 'started': 1.0, 'at': 5.0, 'token': 'mine'}
FAILURE = {'reason': 'shell_not_ready', 'confirmed': True, 'why': 'w', 'message': 'No shell', 'evidence': {}, 'at': 4.0}
UNSURE = {**FAILURE, 'reason': 'interrupted', 'confirmed': False}
IDENTITY = {'pid': 9, 'started_at': 2.0}
HOLD = {'code': 'remains', 'since': 1.0, 'told': True, 'text': 'W1 left something', 'at': 3.0}
PENDING = {'state': 'pending', 'of': 'W1', 'requested_at': 1.0, 'prompt': 'Go on'}
# What an attempt can carry from an earlier launch.
LEFT = {'launch_identity': IDENTITY, 'launch_adopted': {'at': 1.0, 'failure': None}, 'launch_seconds': {'shell': 1.0},
        'launch_attempts': [{'at': 1.0, 'launch': 'failed', 'failure': FAILURE}], 'process_mark': {'pid': 9},
        'writer_hold': HOLD, 'error': 'No shell', 'launch_failure': FAILURE, 'stopped': False, 'stop_error': 'tmux'}
STATES = ('queued', 'replacement-pending', 'starting', 'started', 'failed', 'uncertain', 'withdrawn', 'operator-stopped',
          'budget-stopped', 'denied', None, 'from a later version')


def record(state, **fields):
    w = {'id': 'W2', 'status': 'open', **copy.deepcopy(fields)}
    return w if state is None else {**w, 'launch': state}


def after(w, change, *args, **options):
    change(w, *args, **options)
    return w


def without(fields, *keys):
    return {k: v for k, v in fields.items() if k not in keys}


def test_a_new_worker_is_queued_or_waits_for_the_one_it_replaces():
    assert launch.initial() == {'launch': 'queued'}
    assert launch.initial(replacement=True) == {'launch': 'replacement-pending'}


def test_a_claim_clears_the_last_failure_hold_and_mark_but_not_the_identity():
    assert after(record('queued', **LEFT), launch.claim, CLAIM) == record(
        'starting', launch_claim=CLAIM, **without(LEFT, 'error', 'launch_failure', 'writer_hold', 'process_mark'))


def test_a_start_records_what_was_seen_of_it():
    w = record('starting', launch_claim=CLAIM)
    launch.start(w, 9, 2.0, mark={'pid': 9}, conversation='c', seconds={'shell': 1.0})
    assert w == record('started', launch_identity=IDENTITY, process_mark={'pid': 9}, conversation='c',
                       launch_seconds={'shell': 1.0})


def test_a_start_of_which_little_is_known_keeps_the_rest_of_the_record():
    # As end_attempt and a closed Worker's cleanup take over a tool which appeared: its failure stays on the record.
    w = record('uncertain', conversation='c', **{**LEFT, 'launch_identity': {'pid': 1, 'started_at': 1.0}})
    assert after(w, launch.start, 9, 2.0) == record('started', conversation='c', **LEFT)


def test_a_late_adoption_moves_the_failure_into_what_it_adopted():
    w = record('uncertain', error='No shell', launch_failure=UNSURE, writer_hold=HOLD)
    assert after(w, launch.adopt, 9, 2.0, 8.0) == record(
        'started', launch_identity=IDENTITY, launch_adopted={'at': 8.0, 'failure': UNSURE}, writer_hold=HOLD)


@pytest.mark.parametrize(('failure', 'state'), [(FAILURE, 'failed'), (UNSURE, 'uncertain'),
                                                (without(FAILURE, 'confirmed'), 'uncertain')])
def test_a_failure_is_failed_only_when_confirmed(failure, state):
    w = record('starting', launch_claim=CLAIM, launch_identity=IDENTITY)
    assert after(w, launch.fail, failure) == record(state, launch_identity=IDENTITY, error='No shell', launch_failure=failure)


def test_a_queued_launch_which_is_refused_fails_with_its_hold_kept():
    assert after(record('queued', writer_hold=HOLD), launch.fail, FAILURE) == record(
        'failed', writer_hold=HOLD, error='No shell', launch_failure=FAILURE)


def test_a_retry_keeps_the_failure_as_an_attempt_and_is_queued():
    earlier = LEFT['launch_attempts']
    w = record('failed', **{**LEFT, 'stopped': True})
    assert after(w, launch.retry, 'failed', 6.0) == record(
        'queued', **{**without(LEFT, 'error', 'launch_failure'),
                     'launch_attempts': [*earlier, {'at': 6.0, 'launch': 'failed', 'failure': FAILURE}]})


def test_a_retry_of_a_replacement_waits_for_the_old_attempt_again():
    w = record('uncertain', replaces='W1', replacement={**PENDING, 'state': 'launched', 'launched_at': 2.0},
               launch_failure=UNSURE, error='No shell')
    assert after(w, launch.retry, 'uncertain', 6.0) == record(
        'replacement-pending', replaces='W1', replacement={**PENDING, 'launched_at': 2.0}, stopped=False,
        launch_attempts=[{'at': 6.0, 'launch': 'uncertain', 'failure': UNSURE}])


@pytest.mark.parametrize('source', ['starting', 'queued'])
def test_a_withdrawal_starts_nothing_and_is_no_stop(source):
    claimed = {'launch_claim': CLAIM} if source == 'starting' else {}
    assert after(record(source, writer_hold=HOLD, **claimed), launch.withdraw) == record('withdrawn', writer_hold=HOLD)


def test_a_claimed_launch_can_go_back_to_the_queue():
    assert after(record('starting', launch_claim=CLAIM), launch.requeue) == record('queued')


def test_a_hold_leaves_the_launch_queued_and_dates_from_its_reason():
    w = record('queued')
    assert launch.hold(w, 'remains', 'one', 1.0) is True
    launch.hold_told(w)
    assert launch.hold(w, 'remains', 'two', 3.0) is False
    assert w == record('queued', writer_hold={'code': 'remains', 'since': 1.0, 'told': True, 'text': 'two', 'at': 3.0})
    assert launch.hold(w, 'paused', 'three', 4.0) is True
    assert w['writer_hold'] == {'code': 'paused', 'since': 4.0, 'told': False, 'text': 'three', 'at': 4.0}


@pytest.mark.parametrize('by', ['operator', 'budget'])
@pytest.mark.parametrize('source', ['queued', 'replacement-pending', 'withdrawn', 'started', 'uncertain'])
def test_a_stop_ends_the_attempt_and_keeps_what_it_was(by, source):
    left = without(LEFT, 'stopped')
    assert after(record(source, **left), launch.stop, by) == record(f'{by}-stopped', **left, stopped=True)


def test_the_end_of_a_closed_attempt_keeps_its_launch_state():
    assert after(record('failed', stop_error='tmux'), launch.end) == record('failed', stop_error='tmux', stopped=True)
    assert after(record('started', stop_error='tmux'), launch.end, clear_error=True) == record('started', stopped=True)
    assert after(record('started'), launch.stop_failed, 'tmux') == record('started', stop_error='tmux')


def test_a_replacement_waits_then_is_queued():
    w = record('replacement-pending')
    launch.await_end(w, 'W1', 'Go on', 1.0)
    assert w == record('replacement-pending', replacement=PENDING)
    launch.queue_replacement(w, 2.0)
    assert w == record('queued', replacement={**PENDING, 'state': 'launched', 'launched_at': 2.0})


CHANGES = {
    'starting': lambda w: launch.claim(w, CLAIM), 'queued': launch.requeue, 'withdrawn': launch.withdraw,
    'started': lambda w: launch.start(w, 9, 2.0), 'failed': lambda w: launch.fail(w, FAILURE),
    'uncertain': lambda w: launch.fail(w, UNSURE), 'operator-stopped': lambda w: launch.stop(w, 'operator'),
    'budget-stopped': lambda w: launch.stop(w, 'budget'),
}


@pytest.mark.parametrize('source', STATES)
@pytest.mark.parametrize('target', CHANGES)
def test_any_source_state_is_taken_and_only_a_starting_launch_is_claimed(source, target):
    w = after(record(source, launch_claim={**CLAIM, 'token': 'old'}), CHANGES[target])
    assert w['launch'] == target
    assert w.get('launch_claim') == (CLAIM if target == 'starting' else None)


@pytest.mark.parametrize(('source', 'fields', 'failure'), [
    (None, {}, None), ('denied', {'error': 'No'}, None), ('uncertain', {}, None), ('failed', {'launch_failure': None}, None),
])
def test_old_records_without_evidence_are_retried_and_adopted(source, fields, failure):
    assert after(record(source, **fields), launch.retry, source, 6.0) == record(
        'queued', launch_attempts=[{'at': 6.0, 'launch': source, 'failure': failure}], stopped=False)
    assert after(record(source, **fields), launch.adopt, 9, 2.0, 8.0) == record(
        'started', launch_identity=IDENTITY, launch_adopted={'at': 8.0, 'failure': failure})
