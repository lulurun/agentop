"""Relay's activity list: order, pages, missing evidence, secrets, and the same answer from both storages."""

import json

import pytest

from agentop.core import Projects
from agentop.plugins.relay import activity, activity_words, engine, journal, relay
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

SECRET = 'ghp_abcdefghijklmnop1234'


@pytest.fixture
def project(local):
    pilot(local)
    return Projects.find('pilot')


def add(project, *events):
    with relay.locked(project.name):
        data = relay.load(project.name)
        for kind, fields in events:
            engine.event(data, kind, **fields)
        relay.save(project.name, data)


def pages(project, **options):
    found, before = [], None
    while True:
        page = activity.read(project, before=before, **options)
        found += page['items']
        if not (before := page['older']):
            return found


def stable(items):
    return [{k: v for k, v in i.items() if k != 'clock_back'} for i in items]


def test_pages_neither_repeat_nor_skip_and_survive_new_events_and_migration(project):
    add(project, *[('worker.steered', {'worker': 'W9', 'at': 1000.0 - n}) for n in range(20)])
    whole = pages(project, limit=200)
    assert len(whole) == len({i['id'] for i in whole}) and whole[0]['at'] == 981.0
    first = activity.read(project, limit=7)
    add(project, ('paxton.pause', {}))
    assert first['items'] + activity.read(project, limit=200, before=first['older'])['items'] == whole
    before = pages(project, limit=7, show='all')
    journal.migrate(project, apply=True)
    assert stable(pages(project, limit=7, show='all')) == stable(before)
    assert stable(activity.read(project, limit=200, before=first['older'])['items']) == stable(whole[7:])
    at = first['older'].partition('-')[0]
    with pytest.raises(relay.Conflict, match='restored or'):
        activity.read(project, before=f'{at}-000000000000')


@pytest.mark.parametrize('schema', [2, 3])
def test_secrets_unknown_kinds_and_missing_records(project, schema):
    fields = ('reason', 'evidence', 'worker', 'action', 'plan', 'question', 'by', 'actor_session', 'approval', 'statement', 'summary',
              'artifact', 'recommend', 'detail', 'state', 'subject', 'tool', 'to', 'how', 'cause', 'outcome', 'commit', 'provider')
    add(project, *[(kind, dict.fromkeys(fields, SECRET)) for kind in (*activity_words.KINDS, 'future.kind', SECRET)],
        ('fox.give-up', {'worker': 'W77'}))
    if schema == 3:
        journal.migrate(project, apply=True)
    path = project.meta_dir / 'relay.json'
    stored = path.read_bytes()
    answer = activity.read(project, show='all', limit=200)
    assert SECRET not in json.dumps(answer) + activity.text(answer)
    assert path.read_bytes() == stored
    newest, _, future = answer['items'][:3]
    assert newest['why_missing'] == activity_words.NO_REASON and answer['records']['worker/W77']['gone']
    assert not future['known'] and 'future.kind' in future['text']


def test_one_actions_story_and_the_command(project, local):
    local.here.session = engine.load('pilot')['roles']['fox']['session']
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'a private brief', '--tool', 'codex')
    add(project, ('worker.launch-failed', {'worker': 'W1', 'action': 'M1A1', 'reason': 'tool_missing', 'confirmed': True}))
    found = activity.read(project, action='M1A1')
    assert [i['kind'] for i in found['items']] == ['worker.launch-failed', 'fox.hire']
    assert {i['story'] for i in found['items']} == {'action/P1/M1A1'}
    assert [i['kind'] for i in activity.read(project, show='trouble', worker='W1')['items']] == ['worker.launch-failed']
    out = local.run('relay', 'activity', '--action', 'M1A1').out
    assert 'W1 did not start' in out and 'private brief' not in out
