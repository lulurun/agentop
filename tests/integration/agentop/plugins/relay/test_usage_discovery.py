"""Relay's metering over long histories: what an unchanged sweep may do, exact usage, and when changes are seen."""

import json
import math
import os
import shutil
import time

import pytest

from agentop.core import Projects
from agentop.plugins.relay import delivery, engine, meter, relay
from tests.support.relay_history import World, compress, said, used, write


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path / 'home', monkeypatch)


@pytest.fixture
def limits(monkeypatch):
    """Sets the sweep's bounds."""
    from agentop.plugins.relay import discovery

    return lambda **values: [monkeypatch.setattr(discovery, name, value) for name, value in values.items()]


def history(world, project, count, **options):
    """A project of `count` ended Workers: a quarter each of recorded, unrecorded, missing and Claude transcripts."""
    world.project(project)
    kinds = ['recorded', 'unrecorded', 'missing', 'claude']
    threads = world.workers(project, ['claude' if n % 4 == 3 else 'codex' for n in range(count)], **options)
    for n, thread in enumerate(threads):
        kind, now = kinds[n % 4], time.time()
        if kind == 'claude':
            world.claude_log(thread, said(now, 'main', 7))
            world.subagent(thread, 'a', said(now, 'child', 2))
        elif kind == 'missing':
            world.record(thread, world.codex / 'sessions' / 'gone' / f'rollout-{thread}.jsonl')
        else:
            world.rollout(thread, used(now, 5, 5), day=f'2026/01/{n % 28 + 1:02d}', recorded=kind == 'recorded')
    return threads


def total(world, project):
    return sum(world.tokens(project).values())


def complete(project):
    """The ledger's tokens by thread after a command's complete collection, on a copy."""
    data = engine.load(project)
    relay.collect_usage(Projects.find(project), data)
    rows = data['usage_v1']['rows'].values()
    return sorted((r['thread'], r['request'], r['tokens']['noncached'], json.dumps(r['assignment'], sort_keys=True))
                  for r in rows)


def ledger_rows(world, project):
    return sorted((r['thread'], r['request'], r['tokens']['noncached'], json.dumps(r['assignment'], sort_keys=True))
                  for r in world.ledger(project)['rows'].values())


def folders(world):
    return sum(len(dirs) + 1 for _, dirs, _ in os.walk(world.root))


# ---------------------------------------------------------------- work on unchanged sweeps


def test_unchanged_sweeps_neither_list_folders_nor_open_transcripts(world):
    projects = ['one', 'two', 'three', 'four']
    for project in projects:
        history(world, project, 60, unacknowledged=True)
    world.unrelated(4500)
    assert len(world.live) == 8
    with world.counted() as cold:
        world.sweep()
    world.sweep(60)
    before = [(relay.revision(p) if hasattr(relay, 'revision') else None, total(world, p)) for p in projects]
    with world.counted() as warm:
        world.sweep()
    assert not world.warnings
    assert [tokens for _, tokens in before] == [15 * 5 * 2 + 15 * 9] * 4
    assert warm['folder listings'] == 0
    assert warm['file opens'] == 0
    assert warm['session scans'] == 1
    # One for the sources and one for the receipts of each project.
    assert warm['database lookups'] <= 2 * len(projects)
    # Every folder once, then per project the live sources and its share of the history, each found and then checked.
    share = 128 // len(projects)
    assert warm['stats'] <= folders(world) + len(projects) * 4 * (share + 10)
    # The first sweep lists each folder once and reads no header twice.
    assert cold['folder listings'] <= folders(world)
    assert cold['file opens'] < 4500


def test_unchanged_work_does_not_grow_with_ended_workers(tmp_path, monkeypatch):
    counts = []
    for size in (80, 240):
        with monkeypatch.context() as patch:
            world = World(tmp_path / str(size), patch)
            # Rollouts share a few folders, so that only the number of Workers differs.
            history(world, 'one', size)
            for path in world.claude.glob('projects/*/*/'):
                shutil.rmtree(path)
            patch.setattr('agentop.plugins.relay.discovery.HISTORY_SOURCES', 16)
            world.sweep(60)
            with world.counted() as warm:
                world.sweep()
            counts.append(warm)
    small, large = counts
    assert small['folder listings'] == large['folder listings'] == 0
    assert small['file opens'] == large['file opens'] == 0
    assert abs(large['stats'] - small['stats']) <= 16


def test_many_missing_and_stale_paths_cost_no_searches(world):
    world.project('one')
    threads = world.workers('one', ['codex'] * 200)
    for n, thread in enumerate(threads):
        if n % 2:
            path = world.rollout(thread, used(time.time(), 5, 5))
            world.record(thread, path.with_name('moved-' + path.name))
    with world.counted() as cold:
        world.sweep()
    assert cold['folder listings'] <= folders(world)
    world.sweep(10)
    assert total(world, 'one') == 100 * 5
    assert world.status('one', threads[0]) == 'missing_or_ambiguous_transcript'
    with world.counted() as warm:
        world.sweep()
    assert warm['folder listings'] == warm['file opens'] == 0
    assert warm['database lookups'] <= 2


def test_a_live_transcript_that_grows_is_all_an_otherwise_unchanged_sweep_reads(world):
    history(world, 'one', 40)
    log = world.rollout('one-paxton-thread', used(time.time(), 10, 10))
    world.sweep(30)
    write(log, used(time.time(), 25, 15))
    with world.counted() as counts:
        world.sweep()
    assert world.tokens('one')['one-paxton-thread'] == 25
    assert counts['folder listings'] == 0
    assert counts['file opens'] <= 2


def test_an_unchanged_project_is_collected_once_and_not_attributed_again(world, monkeypatch):
    from agentop.plugins.relay import telemetry

    history(world, 'one', 8)
    world.sweep(5)
    calls = []
    collect, reconcile = telemetry.collect, meter.reconcile
    monkeypatch.setattr(telemetry, 'collect', lambda *args: calls.append('collect') or collect(*args))
    monkeypatch.setattr(meter, 'reconcile', lambda *args: calls.append('reconcile') or reconcile(*args))
    world.sweep()
    assert calls == ['collect']
    data = engine.load('one')
    engine.queue(data, 'fox', 'Hello', plan='P1')
    world.save('one', data)
    calls.clear()
    world.sweep()
    assert calls[:2] == ['collect', 'reconcile']


# ---------------------------------------------------------------- exact usage


def test_usage_is_exact_through_changes_to_live_and_ended_transcripts(world):
    world.project('one')
    live, ended, truncated, packed, moved, both, missing = world.workers('one', ['codex'] * 7)
    data = engine.load('one')
    data['workers']['W1'].update(status='open', stopped=False)
    data['workers']['W1']['rounds'][0].pop('reported_at')
    world.save('one', data)
    world.run('one', 'one-W1', 'codex', live)
    now = time.time()
    logs = {thread: world.rollout(thread, used(now, 5, 5), recorded=thread != both)
            for thread in (live, ended, truncated, packed, moved, both)}
    world.sweep(4)
    assert world.tokens('one') == dict.fromkeys(logs, 5)
    assert world.status('one', missing) == 'missing_or_ambiguous_transcript'

    # A line still being written counts once it is whole.
    line = json.dumps(used(time.time(), 12, 7))
    with logs[live].open('a') as stream:
        stream.write(line[:40])
    world.sweep()
    assert world.tokens('one')[live] == 5
    assert world.status('one', live) == 'partial_transcript'
    with logs[live].open('a') as stream:
        stream.write(line[40:] + '\n')
    world.sweep()
    assert world.tokens('one')[live] == 12

    write(logs[ended], used(time.time(), 6, 1))
    logs[truncated].write_text('{}\n')
    write(compress(logs[packed]).with_suffix(''), *())
    logs[packed].unlink()
    archived = world.codex / 'archived_sessions' / logs[moved].name
    logs[moved].rename(archived)
    write(archived, used(time.time(), 9, 4))
    shutil.copy(logs[both], world.codex / 'archived_sessions' / logs[both].name)
    world.rollout(missing, used(time.time(), 3, 3), recorded=False)
    world.sweep(3)
    assert world.tokens('one') == {live: 12, ended: 6, truncated: 5, packed: 5, moved: 9, both: 5, missing: 3}
    assert {t: world.status('one', t) for t in (truncated, packed, moved, both, missing)} == {
        truncated: 'transcript_replaced', packed: 'observed', moved: 'observed',
        both: 'missing_or_ambiguous_transcript', missing: 'observed'}
    (world.codex / 'archived_sessions' / logs[both].name).unlink()
    world.sweep(2)
    assert world.status('one', both) == 'observed'
    assert ledger_rows(world, 'one') == complete('one')


def test_a_replaced_file_of_the_same_size_and_time_is_noticed(world):
    world.project('one')
    log = world.rollout('one-paxton-thread', used(time.time(), 5, 5))
    world.sweep(3)
    stat = log.stat()
    log.write_text(log.read_text().replace('"input_tokens": 5', '"input_tokens": 6'))
    os.utime(log, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert log.stat().st_size == stat.st_size
    world.sweep()
    assert world.status('one', 'one-paxton-thread') == 'transcript_replaced'


def test_spawned_threads_are_found_nested_late_and_under_ended_workers(world):
    world.project('one')
    codex, claude = world.workers('one', ['codex', 'claude'])
    now = time.time()
    world.rollout(codex, used(now, 5, 5), at=now)
    world.claude_log(claude, said(now, 'main', 7))
    world.sweep(3)
    later = time.time()
    world.rollout('grandchild', used(later, 2, 2), parent='child', at=later, recorded=False)
    world.sweep()
    assert 'grandchild' not in world.tokens('one')
    world.rollout('child', used(later, 4, 4), parent=codex, at=later, recorded=False, day='2026/02/02')
    world.subagent(claude, 'late', said(later, 'child', 3))
    world.sweep(2)
    assert world.tokens('one') == {codex: 5, claude: 7, 'child': 4, 'grandchild': 2, f'{claude}/agent-late': 3}
    assert {r['assignment']['attempt'] for r in world.ledger('one')['rows'].values()} == {'W1', 'W2'}
    # A second file claiming the thread leaves it ambiguous, with what it had already counted.
    world.rollout('child', used(later, 4, 4), parent=codex, at=later, recorded=False, day='2026/03/03')
    world.sweep(2)
    assert world.status('one', 'child') == 'missing_or_ambiguous_transcript'
    assert world.tokens('one')['child'] == 4
    assert ledger_rows(world, 'one') == complete('one')


def test_a_spawned_threads_header_written_in_two_parts_is_read_when_whole(world):
    world.project('one')
    world.rollout('one-paxton-thread', used(time.time(), 5, 5))
    whole = world.rollout('child', used(time.time(), 4, 4), parent='one-paxton-thread', recorded=False)
    text = whole.read_text()
    whole.write_text(text[:30])
    world.sweep(3)
    assert 'child' not in world.tokens('one')
    whole.write_text(text)
    world.sweep()
    assert world.tokens('one')['child'] == 4


def test_a_changed_profile_is_reported_and_its_usage_kept(world, monkeypatch):
    history(world, 'one', 8)
    world.sweep(4)
    before = world.tokens('one')
    old = world.codex
    monkeypatch.setenv('CODEX_HOME', str(world.root / 'other'))
    shutil.copytree(old, world.root / 'other')
    for log in (world.root / 'other').rglob('*.jsonl'):
        write(log, used(time.time(), 50, 45))
    world.sweep(4)
    assert world.tokens('one') == before
    statuses = {c.get('session'): c['status'] for c in world.ledger('one')['coverage'].values()}
    assert statuses['one-W1'] == 'local_profile_changed'
    monkeypatch.setenv('CODEX_HOME', str(old))
    world.sweep(4)
    assert world.tokens('one') == before
    assert 'local_profile_changed' not in {c['status'] for c in world.ledger('one')['coverage'].values()}


def test_a_ledger_that_was_not_saved_is_read_again(world, monkeypatch):
    world.project('one')
    log = world.rollout('one-paxton-thread', used(time.time(), 5, 5))
    world.sweep(3)
    write(log, used(time.time(), 9, 4))
    with monkeypatch.context() as patch:
        def full(*_args):
            raise OSError('No space left on device')

        patch.setattr(engine, 'save', full)
        world.sweep()
    assert world.warnings and world.tokens('one')['one-paxton-thread'] == 5
    world.sweep()
    assert world.tokens('one')['one-paxton-thread'] == 9


# ---------------------------------------------------------------- history in bounded batches


def test_late_writes_to_any_ended_worker_are_counted_within_the_rotation(world, limits):
    limits(HISTORY_SOURCES=8, HISTORY_SOURCES_MIN=2)
    world.project('one')
    world.project('two')
    threads = world.workers('one', ['codex'] * 30)
    logs = [world.rollout(thread, used(time.time(), 5, 5)) for thread in threads]
    world.sweep(20)
    assert total(world, 'one') == 30 * 5
    for log in logs:
        write(log, used(time.time(), 6, 1))
    seen = []
    # 8 sources over two projects is 4 each.
    for _ in range(math.ceil(30 / 4)):
        world.sweep()
        seen.append(total(world, 'one') - 150)
    assert all(b - a <= 4 for a, b in zip([0, *seen], seen))
    assert seen[-1] == 30


def test_backfill_completes_across_restarts_added_and_failing_projects(world, limits):
    limits(HISTORY_SOURCES=8, HISTORY_SOURCES_MIN=2)
    for project in ('one', 'two'):
        world.project(project)
        for thread in world.workers(project, ['codex'] * 20):
            world.rollout(thread, used(time.time(), 5, 5))
    broken = Projects.create('broken', owner='relay', fresh=True, settings={})
    (Projects.meta_dir(broken.name) / 'relay.json').write_text('{"schema_version": 99}')
    world.sweep(3)
    assert 0 < total(world, 'one') < 100
    assert world.warnings
    world.restart()
    world.sweep(2)
    world.project('three')
    for thread in world.workers('three', ['codex'] * 20):
        world.rollout(thread, used(time.time(), 5, 5))
    # Two each per sweep over four projects.
    world.sweep(20)
    assert [total(world, project) for project in ('one', 'two', 'three')] == [100] * 3


def test_a_service_that_restarts_every_sweep_still_reaches_every_late_write(world, limits):
    limits(HISTORY_SOURCES=4, HISTORY_SOURCES_MIN=2)
    world.project('one')
    logs = [world.rollout(thread, used(time.time(), 5, 5)) for thread in world.workers('one', ['codex'] * 12)]
    world.sweep(10)
    for log in logs:
        write(log, used(time.time(), 6, 1))
    for _ in range(300):
        world.restart()
        world.sweep()
        if total(world, 'one') == 12 * 6:
            return
    pytest.fail('Some sources were never reached')


def test_reading_old_transcripts_is_bounded_and_resumes(world, limits):
    limits(HISTORY_BYTES=4000, HISTORY_BYTES_MIN=4000)
    world.project('one')
    first, second, packed = world.workers('one', ['codex'] * 3)
    rows = [used(time.time(), n, 1) for n in range(1, 101)]
    size = len(json.dumps(rows[-1])) + 1
    world.rollout(first, *rows)
    world.rollout(second, *rows)
    compress(world.rollout(packed, *rows))
    before, sweeps = 0, 0
    while total(world, 'one') < 300:
        world.sweep()
        sweeps += 1
        gained = total(world, 'one') - before
        # A compressed file is read whole, and the last line may pass the limit.
        assert 0 < gained <= 100 + 4000 // size + 2
        before += gained
        if sweeps == 3:
            world.restart()
    assert sweeps > 5
    world.sweep(2)
    assert {world.status('one', t) for t in (first, second, packed)} == {'observed'}
    assert ledger_rows(world, 'one') == complete('one')


def test_headers_are_read_newest_first_a_share_at_a_time(world, limits):
    limits(HEADERS=50)
    world.project('one')
    world.rollout('one-paxton-thread', used(time.time(), 5, 5))
    world.rollout('new', used(time.time(), 4, 4), parent='one-paxton-thread', recorded=False)
    world.rollout('old', used(time.time(), 3, 3), parent='one-paxton-thread', recorded=False, day='2024/01/01')
    world.unrelated(200)
    with world.counted() as counts:
        world.sweep()
    assert counts['file opens'] < 70
    assert world.tokens('one') == {'one-paxton-thread': 5, 'new': 4}
    world.sweep(4)
    assert world.tokens('one')['old'] == 3


# ---------------------------------------------------------------- budgets


def budgeted(world, limit=100):
    """Ended and open Workers in a plan whose usage is 1 short of its limit."""
    world.project('one', budget={'limit': limit})
    ended = world.workers('one', ['codex'] * 40)
    logs = {thread: world.rollout(thread, used(time.time(), 1, 1)) for thread in ended}
    open_, = world.workers('one', ['codex'], status='open', first=41)
    logs[open_] = world.rollout(open_, used(time.time(), limit - 41, limit - 41))
    return ended, open_, logs


def stopped(monkeypatch):
    from agentop.plugins.relay import control

    stops = []
    monkeypatch.setattr(control, 'stop_session', lambda project, target, tool: stops.append(target['session']) or 'terminated')
    return stops


@pytest.mark.parametrize('source', ['ended Worker', 'just ended Worker', 'child of a live session',
                                    'nested child of an ended Worker', 'archived', 'coordinator'])
def test_usage_that_exhausts_a_scope_stops_its_worker_in_the_same_sweep(world, limits, monkeypatch, source):
    limits(HISTORY_SOURCES=2, HISTORY_SOURCES_MIN=2, HEADERS=1)
    stops = stopped(monkeypatch)
    ended, open_, logs = budgeted(world)
    world.unrelated(100)
    if source == 'just ended Worker':
        world.workers('one', ['codex'], status='open', first=42)
    world.sweep(3)
    assert total(world, 'one') == 99 and not stops
    now = time.time()
    if source == 'ended Worker':
        write(logs[ended[17]], used(now, 2, 1))
    elif source == 'just ended Worker':
        world.rollout('one-w0042', used(now, 1, 1))
        world.end('one', 'W42')
    elif source == 'child of a live session':
        world.rollout('child', used(now, 1, 1), parent=open_, recorded=False, at=now)
    elif source == 'nested child of an ended Worker':
        world.rollout('zz-child', parent=ended[3], recorded=False, at=now)
        world.rollout('aa-nested', used(now, 1, 1), parent='zz-child', recorded=False, at=now, day='2020/01/01')
    elif source == 'archived':
        write(logs[ended[5]], used(now, 2, 1))
        logs[ended[5]].rename(world.codex / 'archived_sessions' / logs[ended[5]].name)
    else:
        world.claude_log('one-fox-thread', said(now, 'main', 1))
    world.sweep()
    assert stops == ['one-W41']
    w = engine.load('one')['workers']['W41']
    assert w['budget_stop']['observed'] == 100


def test_the_first_sweep_after_a_restart_meters_a_budgeted_scope_completely(world, limits, monkeypatch):
    limits(HISTORY_SOURCES=2, HISTORY_SOURCES_MIN=2, HISTORY_BYTES=1, HISTORY_BYTES_MIN=1, HEADERS=1)
    stops = stopped(monkeypatch)
    budgeted(world, limit=90)
    data = engine.load('one')
    data['plans']['P1']['budget']['limit'] = 89
    world.save('one', data)
    world.sweep()
    assert stops == ['one-W41']


@pytest.mark.parametrize('again', [False, True])
def test_a_rollout_that_could_not_be_opened_once_still_counts(world, monkeypatch, again):
    """An old file's header is not taken for damaged: at first sight, or when it is checked again."""
    from agentop.plugins.relay import discovery

    stops = stopped(monkeypatch)
    _, open_, _ = budgeted(world)
    world.sweep(3)
    now = time.time()
    child = world.rollout('child', *([] if again else [used(now, 1, 1)]), parent=open_, recorded=False, at=now)
    if again:
        world.sweep()
    os.utime(child, (now - 7200, now - 7200))
    child.chmod(0)
    with monkeypatch.context() as patch:
        if again:
            patch.setattr(discovery.Headers, 'refresh', rechecking(discovery.Headers.refresh, str(child)))
        world.sweep()
    child.chmod(0o600)
    if again:
        write(child, used(now, 1, 1))
    world.sweep()
    assert stops == ['one-W41']


def rechecking(refresh, path):
    """`refresh` with one file's header due to be checked again, as after a routine relisting."""
    def wrapped(self, every):
        if path in self._known:
            self._recheck[path] = self._known[path][0]
        refresh(self, every)
    return wrapped


def test_an_action_scope_meters_its_own_workers_and_the_coordinators(world):
    from agentop.plugins.relay import budget

    world.project('one', actions=2)
    world.workers('one', ['codex'] * 2)
    world.workers('one', ['codex'] * 2, first=3, action='M1A2')
    world.workers('one', ['codex'], first=5, action='M1A2', status='open')
    world.sweep()
    data = engine.load('one')
    assert budget.deciding_sessions(data) == set()
    data['plans']['P1']['milestones'][0]['actions'][1]['budget'] = {'limit': 5, 'mode': 'stop-after-observation'}
    assert budget.deciding_sessions(data) == {'one-W3', 'one-W4', 'one-W5', 'one-paxton', 'one-fox'}
    data['plans']['P1']['milestones'][0]['actions'][1]['budget']['mode'] = 'observation-only'
    assert budget.deciding_sessions(data) == set()


def test_a_snapshot_a_slow_project_made_old_is_taken_again(world, monkeypatch):
    from agentop.plugins.relay import discovery

    stops = stopped(monkeypatch)
    world.project('first')
    _, open_, _ = budgeted(world)
    world.sweep(2)
    tick, clock, ahead = delivery.tick, time.monotonic, []
    monkeypatch.setattr(discovery.time, 'monotonic', lambda: clock() + sum(ahead))

    def slow(name, **kwargs):
        tick(name, **kwargs)
        if name == 'first':
            ahead.append(discovery.SNAPSHOT_SECONDS + 1)
            now = time.time()
            world.rollout('child', used(now, 1, 1), parent=open_, recorded=False, at=now)

    monkeypatch.setattr(delivery, 'tick', slow)
    world.sweep()
    assert stops == ['one-W41']


# ---------------------------------------------------------------- the second collection of a pass


def test_a_worker_launched_in_a_pass_is_bound_in_the_same_pass(world, monkeypatch):
    world.project('one')
    world.workers('one', ['codex'], status='open')
    world.live.pop('one-W1')

    def start(tool, *_args, name, project, **_kwargs):
        world.run(project, name, tool, 'launched-thread')
        world.rollout('launched-thread', used(time.time(), 5, 5))
        return type('Started', (), {'pid': 1, 'agent_started': 1.0, 'agent_session_id': 'launched-thread'})

    data = engine.load('one')
    data['workers']['W1']['launch'] = 'queued'
    world.save('one', data)
    monkeypatch.setattr(delivery.ops, 'start', start)
    world.sweep()
    assert 'launched-thread' in world.ledger('one')['epochs']['one-W1']['threads']
    assert world.tokens('one') == {'launched-thread': 5}


def test_closing_meters_the_roles_before_stopping_them(world, monkeypatch):
    world.project('one')
    world.sweep()
    data = engine.load('one')
    data['run_state'] = 'closed'
    world.save('one', data)
    monkeypatch.setattr(delivery.ops, 'stop_session', lambda sid, project=None: world.live.pop(sid))
    settle = delivery.scripts.reconcile

    def late(*args):
        # The conversation moves on after the pass's first collection.
        world.live['one-paxton'].conversation_id = 'last-thread'
        world.rollout('last-thread', used(time.time(), 5, 5))
        return settle(*args)

    monkeypatch.setattr(delivery.scripts, 'reconcile', late)
    world.sweep()
    assert not world.live
    assert world.tokens('one') == {'last-thread': 5}


# ---------------------------------------------------------------- receipts


def prompt(message):
    return {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': f'[relay message {message["id"]}]\nDo'}}


def test_a_late_receipt_in_an_ended_session_is_found_within_the_rotation(world, limits):
    limits(HISTORY_SOURCES=4, HISTORY_SOURCES_MIN=2)
    world.project('one')
    logs = [world.rollout(t) for t in world.workers('one', ['codex'] * 20, unacknowledged=True)]
    world.sweep(40)
    messages = [m for m in engine.load('one')['messages'].values() if m.get('worker')]
    assert {m['submission'] for m in messages} == {'submitted'}
    write(logs[13], {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'id': 'r1', 'content': [
        {'type': 'input_text', 'text': f'[relay message {messages[13]["id"]}]\nDo'}]}}, prompt(messages[13]))
    world.sweep(math.ceil(20 / 4))
    after = engine.load('one')['messages']
    assert after[messages[13]['id']]['submission'] == 'acknowledged'
    assert sum(m.get('submission') == 'acknowledged' for m in after.values()) == 1


def test_an_interrupted_submission_is_judged_by_the_session_as_it_is_now(world):
    world.project('one')
    data = engine.load('one')
    mid = engine.queue(data, 'paxton', 'Hello', plan='P1')
    data['messages'][mid].update(state='sending', submission='attempted', sending_at=time.time() + 5, tool='codex',
                                 session='one-paxton', conversation='moved-thread')
    world.save('one', data)
    scan = world._list()

    def stale(**_):
        return scan

    world.patch.setattr(delivery.Sessions, 'list', stale)
    world.live['one-paxton'] = type(scan[0])(**{**vars(scan[0]), 'conversation_id': 'moved-thread'})
    world.sweep()
    assert engine.load('one')['messages'][mid]['state'] == 'sending'


def test_a_claude_conversation_that_kept_tool_results_is_metered(world):
    world.project('one')
    log = world.claude_log('one-fox-thread', said(time.time(), 'main', 7))
    results = log.with_suffix('') / 'tool-results'
    results.mkdir(parents=True)
    (results / 'output.txt').write_text('long output')
    world.subagent('one-fox-thread', 'a', said(time.time(), 'child', 2))
    world.sweep()
    assert world.status('one', 'one-fox-thread') == 'observed'
    assert world.tokens('one') == {'one-fox-thread': 7, 'one-fox-thread/agent-a': 2}
