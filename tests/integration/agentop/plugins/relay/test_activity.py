"""Relay's activity list: order, pages, missing evidence, secrets, and the same answer from both storages."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agentop.core import Projects
from agentop.plugins.relay import (
    activity,
    activity_words,
    delivery,
    errors,
    http,
    journal,
    migration,
    records,
    store,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

SECRET = 'ghp_abcdefghijklmnop1234'


@pytest.fixture
def project(local):
    pilot(local)
    return Projects.find('pilot')


def add(project, *events):
    with store.locked(project.name):
        data = store.load(project.name)
        for kind, fields in events:
            records.event(data, kind, **fields)
        store.save(project.name, data)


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
    migration.migrate(project, apply=True)
    assert stable(pages(project, limit=7, show='all')) == stable(before)
    assert stable(activity.read(project, limit=200, before=first['older'])['items']) == stable(whole[7:])
    at = first['older'].partition('-')[0]
    with pytest.raises(errors.Conflict, match='restored or'):
        activity.read(project, before=f'{at}-000000000000')


@pytest.mark.parametrize('schema', [2, 3])
def test_secrets_unknown_kinds_and_missing_records(project, schema):
    fields = ('reason', 'evidence', 'worker', 'action', 'plan', 'question', 'by', 'actor_session', 'approval', 'statement', 'summary',
              'artifact', 'recommend', 'detail', 'state', 'subject', 'tool', 'to', 'how', 'cause', 'outcome', 'commit', 'provider')
    add(project, *[(kind, dict.fromkeys(fields, SECRET)) for kind in (*activity_words.KINDS, 'future.kind', SECRET)],
        ('fox.give-up', {'worker': 'W77'}))
    if schema == 3:
        migration.migrate(project, apply=True)
    path = project.meta_dir / 'relay.json'
    stored = path.read_bytes()
    answer = activity.read(project, show='all', limit=200)
    assert SECRET not in json.dumps(answer) + activity.text(answer)
    assert path.read_bytes() == stored
    newest, _, future = answer['items'][:3]
    assert newest['why_missing'] == activity_words.NO_REASON and answer['records']['worker/W77']['gone']
    assert not future['known'] and 'future.kind' in future['text']


def test_one_actions_story_and_the_command(project, local):
    local.here.session = store.load('pilot')['roles']['fox']['session']
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'a private brief', '--tool', 'codex')
    add(project, ('worker.launch-failed', {'worker': 'W1', 'action': 'M1A1', 'reason': 'tool_missing', 'confirmed': True}))
    found = activity.read(project, action='M1A1')
    assert [i['kind'] for i in found['items']] == ['worker.launch-failed', 'fox.hire']
    assert {i['story'] for i in found['items']} == {'action/P1/M1A1'}
    assert [i['kind'] for i in activity.read(project, show='trouble', worker='W1')['items']] == ['worker.launch-failed']
    out = local.run('relay', 'activity', '--action', 'M1A1').out
    assert 'W1 did not start' in out and 'private brief' not in out


def test_new_steps_record_the_round_they_judge_and_a_blocked_report(project, local):
    fox = local.here.session = store.load('pilot')['roles']['fox']['session']
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'B', '--tool', 'codex')
    delivery.tick('pilot')
    w = store.load('pilot')['workers']['W1']
    (project.dir / w['artifact']).write_text('x')
    local.here.session = w['session']
    relay_command(local, 'worker', 'report', '--summary', 'Stuck', '--blocked')
    local.here.session = fox
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Test the edge')
    events = {e['kind']: e for e in store.load('pilot')['events']}
    assert events['worker.report']['blocked'] is True and events['fox.push-back']['round'] == 1
    back = next(i for i in activity.read(project, worker='W1')['items'] if i['kind'] == 'fox.push-back')
    assert back['why'] == 'Test the edge'
    assert 'worker.report' in [i['kind'] for i in activity.read(project, show='trouble')['items']]


def test_a_failed_start_its_retry_and_replacement_read_as_one_story(project):
    about = {'action': 'M1A1', 'plan': 'P1'}
    add(project, ('worker.launch-failed', {'worker': 'W1', 'reason': 'tool_missing', **about}),
        ('worker.recovered', {'worker': 'W1', 'how': 'relaunched', 'cause': 'tool_missing', **about}),
        ('worker.recovered', {'worker': 'W1', 'how': 'replaced', 'replacement': 'W2', 'cause': 'tool_missing', **about}),
        ('worker.accepted', {'worker': 'W2', 'reason': 'Checked', **about}))
    items = activity.read(project, action='P1/M1A1')['items']
    assert [i['text'] for i in items] == ['The work of W2 was accepted', 'W1 was recovered: replaced by W2',
                                          'W1 was recovered: launched again', 'W1 did not start']
    assert {i['story'] for i in items} == {'action/P1/M1A1'}
    assert [i['text'] for i in activity.read(project, worker='W2')['items']] == [i['text'] for i in items[:2]]


def files(project):
    return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(project.dir.rglob('*')) if p.is_file()}


def kinds(node):
    """The kinds an expression can give, as patterns: a computed part matches anything."""
    if isinstance(node, ast.JoinedStr):
        return {''.join(re.escape(v.value) if isinstance(v, ast.Constant) else r'[\w-]+' for v in node.values)}
    if isinstance(node, ast.IfExp):
        return kinds(node.body) | kinds(node.orelse)
    return {re.escape(node.value)} if isinstance(node, ast.Constant) else set()


def test_every_kind_relay_writes_has_words():
    written = set()
    for source in Path(activity.__file__).parent.glob('*.py'):
        for node in ast.walk(ast.parse(source.read_text())):
            name = getattr(getattr(node, 'func', None), 'id', None) or getattr(getattr(node, 'func', None), 'attr', None)
            if isinstance(node, ast.Call) and name == 'event' and len(node.args) > 1:
                written |= kinds(node.args[1])
    assert len(written) > 30
    assert not [k for k in written if not any(re.fullmatch(k, known) for known in activity_words.KINDS)]


@pytest.mark.parametrize('schema', [2, 3])
def test_a_clock_set_back_keeps_the_recorded_order_and_says_so(project, schema):
    if schema == 3:
        migration.migrate(project, apply=True)
    add(project, ('worker.steered', {'worker': 'W1', 'at': 5000.0}), ('worker.steered', {'worker': 'W2', 'at': 1000.0}),
        ('worker.steered', {'worker': 'W3', 'at': 1000.0}), ('worker.steered', {'worker': 'W4', 'at': 'noon'}))
    page = activity.read(project, limit=4)
    assert [i['links'][-1] for i in page['items']] == ['worker/W4', 'worker/W3', 'worker/W2', 'worker/W1']
    assert [i['clock_back'] for i in page['items']] == [False, False, True, True]
    assert page['items'][0]['at'] is None and 'Time not recorded' in activity.text(page)
    # The mark does not depend on where a page ends.
    alone = activity.read(project, limit=1, before=page['items'][1]['id'])
    assert alone['items'] == [page['items'][2]]


def test_places_hold_through_a_rollback(project):
    add(project, *[('worker.steered', {'worker': f'W{n}'}) for n in range(1, 9)])
    migration.migrate(project, apply=True)
    first = activity.read(project, limit=3)
    rest = activity.read(project, limit=200, before=first['older'])['items']
    migration.migrate(project, apply=True, rollback=True)
    assert json.loads((project.meta_dir / 'relay.json').read_text())['schema_version'] == 2
    assert stable(activity.read(project, limit=200, before=first['older'])['items']) == stable(rest)


def test_a_save_cut_off_before_it_was_published_shows_nothing_and_then_once(project, monkeypatch):
    migration.migrate(project, apply=True)
    before = pages(project, show='all')

    def cut(*_):
        raise RuntimeError('power went')

    with monkeypatch.context() as m:
        m.setattr(journal, 'publish', cut)
        with pytest.raises(RuntimeError, match='power went'):
            add(project, ('paxton.pause', {'reason': 'lost'}))
    assert pages(project, show='all') == before
    add(project, ('paxton.pause', {'reason': 'kept'}))
    after = pages(project, show='all')
    assert after[1:] == before and after[0]['why'] == 'Kept'


@pytest.mark.parametrize('schema', [2, 3])
def test_another_process_gives_the_same_list_and_reading_writes_nothing(project, schema):
    add(project, ('fox.give-up', {'worker': 'W7', 'action': 'M1A1', 'plan': 'P1', 'reason': 'No use'}))
    if schema == 3:
        migration.migrate(project, apply=True)
    stored = files(project)
    here = activity.read(project, show='all')
    code = ('import json; from agentop.core import Projects; from agentop.plugins.relay import activity; '
            "print(json.dumps(activity.read(Projects.find('pilot'), show='all')))")
    there = json.loads(subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True).stdout)
    assert {**there, 'now': 0} == {**json.loads(json.dumps(here)), 'now': 0}
    assert files(project) == stored


@pytest.mark.parametrize('schema', [2, 3])
def test_a_rare_step_is_found_in_bounded_looks(project, schema, monkeypatch):
    monkeypatch.setattr(activity, 'SCAN', 40)
    monkeypatch.setattr(activity, 'CHUNK', 7)
    add(project, ('fox.give-up', {'worker': 'W1', 'reason': 'Early'}), *[('message.acknowledged', {'n': n}) for n in range(100)])
    if schema == 3:
        migration.migrate(project, apply=True)
    page, looks = activity.read(project, worker='W1'), 1
    assert not page['items'] and page['looked_back_to'] and page['older']
    while not page['items']:
        page, looks = activity.read(project, worker='W1', before=page['older']), looks + 1
    assert looks == 3 and page['items'][0]['why'] == 'Early'


def test_schema_3_decodes_only_what_a_page_shows(project, monkeypatch):
    add(project, *[(kind, {'worker': 'W1'}) for _ in range(300) for kind in ('worker.steered', 'message.acknowledged')])
    migration.migrate(project, apply=True)
    decoded = []
    loads = json.loads
    monkeypatch.setattr(activity.json, 'loads', lambda text, **k: decoded.append(text) or loads(text, **k))
    page = activity.read(project, limit=20)
    activity.read(project, limit=20, before=page['older'])
    assert len(page['items']) == 20
    assert sum('worker.steered' in t for t in decoded) < 600 and not any('message.acknowledged' in t for t in decoded)


@pytest.mark.parametrize('schema', [2, 3])
def test_nested_fields_and_linked_records_hold_no_secret(project, local, schema):
    local.here.session = store.load('pilot')['roles']['fox']['session']
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', f'BRIEFWORD {SECRET}', '--tool', 'codex')
    relay_command(local, 'fox', 'confirm', '--question', f'Use {SECRET}?', '--recommend', SECRET, '--action', 'M1A1')
    nested = {k: {'facts': [SECRET], SECRET: SECRET, 'action': {'deep': [SECRET]}} for k in (
        'policy', 'budget', 'changes', 'proof', 'scope', 'selection_basis', 'undelivered', 'evidence', 'reason', 'by')}
    lists = {k: [SECRET, {SECRET: SECRET}] for k in nested}
    with store.locked('pilot'):
        data = store.load('pilot')
        next(iter(data['plans']['P1']['milestones']))['actions'][0]['title'] = f'Title {SECRET}'
        data['workers']['W1'].update(model=SECRET, artifact=f'results/{SECRET}/r.md')
        data['workers']['W1']['rounds'][-1].update(summary=f'token={SECRET}', artifact=f'results/{SECRET}/r.md', feedback=SECRET)
        for kind in activity_words.KINDS:
            for fields in (nested, lists):
                records.event(data, kind, worker='W1', action='M1A1', plan='P1', question='Q1', round=1, **fields)
        store.save('pilot', data)
    if schema == 3:
        migration.migrate(project, apply=True)
    for show in activity.SHOW:
        for item in pages(project, show=show, limit=200):
            assert SECRET not in json.dumps(item)
    answer = activity.read(project, show='all', limit=200)
    told = json.dumps(answer) + activity.text(answer)
    assert SECRET not in told and 'BRIEFWORD' not in told and 'Title ' in told


@pytest.fixture
def client(project):
    api = SimpleNamespace(id='relay', routes=APIRouter())
    http.register_routes(api)
    app = FastAPI()
    app.include_router(api.routes, prefix='/relay')
    with TestClient(app) as found:
        yield found


def test_the_routes_give_pages_and_refuse_clearly(client, project):
    add(project, ('fox.give-up', {'worker': 'W1', 'reason': 'No use'}))
    path = '/relay/projects/pilot/activity'
    first = client.get(path, params={'limit': 1}).json()
    assert first['items'][0]['why'] == 'No use' and first['older']
    assert client.get(path, params={'limit': 1, 'before': first['older']}).json()['items'][0]['id'] != first['items'][0]['id']
    for bad in ({'before': 'x'}, {'limit': 0}, {'limit': 201}, {'show': 'odd'}, {'worker': 'x'}, {'action': 'W1'}):
        assert client.get(path, params=bad).status_code == 400, bad
    assert client.get(path, params={'before': '0-000000000000'}).status_code == 409
    assert client.get(path, params={'before': '99999-000000000000'}).status_code == 409
    assert client.get('/relay/projects/none/activity').status_code == 404
    gone = client.get(f'{path}/workers/W99/session')
    assert gone.status_code == 409 and 'W99' in gone.json()['detail']


def test_the_docs_list_every_kind_with_its_words():
    listed = dict(re.findall(r'^\| `([\w.-]+)` \| (.+) \|$', (Path(__file__).parents[5] / 'docs/0_13_01_relay.md').read_text(), re.MULTILINE))
    assert {k: v.says for k, v in activity_words.KINDS.items()}.items() <= listed.items()
