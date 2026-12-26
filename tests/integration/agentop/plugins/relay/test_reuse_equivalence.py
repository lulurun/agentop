"""The same commands, passes, crashes and late usage with and without reuse: states, messages, events and accounts agree."""

import hashlib
import itertools
import json
import random
import shutil
import time
import uuid
from collections import Counter

import pytest

from agentop.core import Projects
from agentop.plugins.relay import (
    delivery,
    discovery,
    errors,
    journal,
    launching,
    migration,
    relay,
    reuse,
    store,
)
from tests.integration.agentop.plugins.relay.test_unchanged_reconciliation import (
    SCENARIOS,
    Crash,
    commits,
    sessions,
)
from tests.support.relay import document, local, pilot, relay_command
from tests.support.relay_saves import _on_disk, verified_reads

__all__ = ['local', 'sessions']

COLLECTIONS = ('live', 'launches', 'prompts', 'wakes', 'stops', 'drafts', 'status', 'messages', 'cleared', 'clears',
               'restores', 'conversations')
START = time.time() + 1_000_000


class Run:
    """One project from nothing, on a clock, ids and choices of its own, in a service which reuses state or doesn't."""

    def __init__(self, local, patch, schema, reused, seed=0):
        self.local, self.patch = local, patch
        for name in COLLECTIONS:
            getattr(local, name).clear()
        for entry in local.root.iterdir():
            if entry.name != 'bin':
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        ids, self.now = itertools.count(1), START
        patch.setattr(uuid, 'uuid4', lambda: uuid.UUID(int=next(ids) << 64))
        patch.setattr(migration, 'uuid4', uuid.uuid4)
        patch.setattr(time, 'time', self.time)
        patch.setattr(journal, 'SETTLE_NS', 15_000_000)
        patch.setattr(launching, '_LAUNCHING', set())
        random.seed(seed)
        self.reused, self.hits, self.log, self.totals = reused, 0, [], Counter()
        self.cache = None
        self.restart()
        self.p = pilot(local, count=4)
        if schema == 3:
            migration.migrate(Projects.find('pilot'), apply=True)
        self.path = Projects.meta_dir('pilot') / 'relay.json'

    def time(self):
        self.now += 0.001
        return self.now

    def restart(self):
        """What a new service process starts with."""
        self.hits += self.cache.report()['hits'] if self.cache else 0
        self.cache, self.found = reuse.Cache(), discovery.Discovery()
        self.cache.on = self.reused
        self.patch.setattr(reuse, 'CACHE', self.cache)
        launching._LAUNCHING.clear()

    def tick(self, seconds=2):
        self.now += seconds
        # A pass comes 2 seconds after the last, which is long after what that one wrote has settled.
        time.sleep(0.016)
        try:
            delivery.tick('pilot', shared=relay.sweep(self.found))
        except errors.Conflict as exc:
            self.log.append(('refused', str(exc)))

    def command(self, *args):
        """A command is another process: it reuses nothing, and the service must see what it wrote."""
        found = reuse.CACHE
        self.patch.setattr(reuse, 'CACHE', reuse.Cache())
        try:
            return relay_command(self.local, *args)
        except SystemExit as exc:
            return {'exit': str(exc.code)}
        finally:
            self.patch.setattr(reuse, 'CACHE', found)

    def use(self, thread, tokens):
        """Usage in a conversation's transcript, which may have ended long ago."""
        path = self.local.root / f'{thread}.jsonl'
        self.totals[thread] += tokens
        rows = [] if path.exists() else [{'type': 'session_meta', 'timestamp': '2030-01-01T00:00:00Z',
                                          'payload': {'id': thread, 'source': 'cli'}}]

        def counts(n):
            return {'input_tokens': n, 'cached_input_tokens': 0, 'output_tokens': 0}

        rows.append({'type': 'event_msg', 'timestamp': '2030-01-01T00:00:01Z', 'payload': {
            'type': 'token_count', 'info': {'total_token_usage': counts(self.totals[thread]),
                                            'last_token_usage': counts(tokens)}}})
        with path.open('a') as stream:
            stream.writelines(json.dumps(row) + '\n' for row in rows)

    def note(self, what, *found):
        """Everything a user or an agent could tell the runs apart by, byte for byte."""
        state = _on_disk(self.path)
        for stream in state.get('usage_v1', {}).get('streams', {}).values():
            # The transcript's inode, the one thing a second run cannot repeat.
            stream['physical'] = stream.get('physical') and 'file'
        state = json.dumps(state)
        self.log.append((what, found, hashlib.sha256(state.encode()).hexdigest(), json.loads(state),
                         json.loads(json.dumps(self.local.messages)), [launch.name for launch in self.local.launches],
                         list(self.local.stops), list(self.local.clears)))

    def finish(self):
        self.restart()
        documents = {str(f.relative_to(self.p.folder)): f.read_text() for f in sorted((self.p.folder / 'track').rglob('*.md'))}
        return [*self.log, documents, self.command('metrics', '--project', 'pilot'),
                self.command('status', '--project', 'pilot', '--history')]


def differences(a, b, at=''):
    if type(a) is type(b) and isinstance(a, dict) and list(a) == list(b):
        return [d for key in a for d in differences(a[key], b[key], f'{at}/{key}')]
    if type(a) is type(b) and isinstance(a, (list, tuple)) and len(a) == len(b):
        return [d for n in range(len(a)) for d in differences(a[n], b[n], f'{at}/{n}')]
    return [] if type(a) is type(b) and a == b else [f'{at}: {str(a)[:300]} != {str(b)[:300]}']


def agree(first, second):
    assert len(first) == len(second)
    for n, (a, b) in enumerate(zip(first, second, strict=True)):
        assert a == b, f'step {n} ({a[0] if isinstance(a, tuple) else ""}) differs: {differences(a, b)[:6]}'


def act(run, choose):
    """One random thing: a command, legal or not, a report, late usage, a finished turn, or passes."""
    local, data = run.local, store.load('pilot')
    workers = list(data['workers'].values())
    # Mostly the latest ones: an ended Worker refuses nearly everything, except usage which comes late.
    w = choose.choice(workers[-2:] * 3 + workers) if workers else None
    action = f'M1A{choose.randint(1, 4)}'
    kind = choose.choices(('execute', 'steer', 'report', 'judge', 'usage', 'idle', 'budget', 'confirm', 'answer', 'stop',
                           'append', 'pause', 'plan', 'nothing'), (9, 3, 9, 9, 6, 9, 1, 1, 2, 1, 1, 1, 0.5, 4))[0]

    def fox(*args):
        local.here.session = data['roles']['fox']['session']
        return run.command('fox', *args)

    def paxton(*args):
        local.here.session = data['roles']['paxton']['session']
        return run.command('paxton', *args)

    if kind == 'execute':
        return kind, fox('execute', action, '--brief', 'Work', '--tool', 'codex')
    if kind == 'budget':
        return kind, paxton('budget', '--plan', data['current_plan'], '--limit', str(choose.choice((25, 60, 100_000))),
                            '--mode', choose.choice(('stop-after-observation', 'observation-only')))
    if kind == 'confirm':
        return kind, fox('confirm', '--question', 'Go on?', '--recommend', 'Yes', '--action', action)
    if kind == 'answer' and data['questions']:
        return kind, paxton('answer', choose.choice(list(data['questions'])), 'Yes', '--by', 'owner')
    if kind == 'append':
        return kind, paxton('append', 'M1', '--title', 'Extra', '--goal', 'g', '--accept', 'c')
    if kind == 'pause':
        return kind, paxton(choose.choice(('pause', 'resume')))
    if kind == 'plan':
        source = local.root / 'next.json'
        source.write_text(json.dumps(document(4)))
        return kind, paxton('new-plan', str(source), '--approval', 'Yes')
    if w is None:
        return 'nothing', None
    if kind == 'steer':
        return kind, fox('steer', w['action'], '--text', f'Use {choose.choice(("blue", "red"))}')
    if kind == 'stop':
        return kind, fox('stop-worker', w['id'], '--reason', 'No')
    if kind == 'judge':
        how = choose.choice((('signoff', w['action'], '--checked', 'Read'), ('push-back', w['action'], '--better', 'More'),
                             ('push-back', w['action'], '--better', 'New', '--fresh'),
                             ('give-up', w['action'], '--learned', 'No')))
        return kind, fox(*how)
    if kind == 'report':
        result = run.p.folder / w['artifact']
        result.parent.mkdir(exist_ok=True, parents=True)
        result.write_text('done')
        local.here.session = w['session']
        return kind, run.command('worker', 'report', '--summary', 'Done')
    if kind == 'usage' and w['session'] in local.conversations:
        run.use(local.conversations[w['session']], choose.randint(1, 9))
    if kind == 'idle' and w['session'] in local.live:
        local.signal(w['session'], 'Stop')
    return kind, None


def crashing(run, at, when):
    """Passes cut off at a write of relay.json, then a new process."""
    with pytest.MonkeyPatch.context() as patch:
        made = commits(patch, at, when)
        try:
            run.tick()
        except Crash:
            run.restart()
    return len(made)


@pytest.mark.parametrize('schema', (2, 3))
@pytest.mark.parametrize('seed', range(4))
def test_random_sequences_leave_the_same_state_messages_events_and_accounts(local, sessions, monkeypatch, schema, seed):
    found = {}
    for reused in (False, True):
        with monkeypatch.context() as patch:
            run, choose = Run(local, patch, schema, reused, seed), random.Random(seed)
            if reused:
                verified_reads(patch)
            for n in range(60):
                run.note(n, *act(run, choose))
                if choose.random() < 0.2:
                    run.note('crash', crashing(run, choose.randint(1, 4), choose.choice(('before', 'after'))))
                for _ in range(choose.randint(0, 3)):
                    run.tick(choose.choice((2, 2, 40)))
                    run.note('pass')
            for _ in range(6):
                run.tick()
            run.note('end')
            found[reused] = run.finish()
            assert bool(run.hits) == reused
    agree(found[False], found[True])
    end = found[True][-4]
    assert end[0] == 'end' and end[3]['usage_v1']['rows'] and len(end[3]['workers']) > 1


@pytest.mark.parametrize('schema', (2, 3))
@pytest.mark.parametrize('when', ['before', 'after'])
@pytest.mark.parametrize('scenario', SCENARIOS)
def test_every_crash_point_leaves_the_same(local, sessions, monkeypatch, scenario, when, schema):
    at, more = 0, True
    while more:
        at, found = at + 1, {}
        for reused in (False, True):
            with monkeypatch.context() as patch:
                run = Run(local, patch, schema, reused)
                for _ in range(5):
                    run.tick()
                kept, reuse.CACHE = reuse.CACHE, reuse.Cache()
                judge = scenario(local, run.p)
                reuse.CACHE = kept
                run.note('ready')
                more = crashing(run, at, when) == at
                run.note('crashed')
                for _ in range(4):
                    run.tick(30)
                    run.note('pass')
                judge()
                found[reused] = run.finish()
                assert bool(run.hits) == reused
        agree(found[False], found[True])
    assert at > 1
