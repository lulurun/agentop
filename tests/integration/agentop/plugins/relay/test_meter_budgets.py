import json
import time
from datetime import UTC, datetime

from agentop import harnesses
from agentop.core import Projects
from agentop.plugins.relay import engine, relay
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']


def stamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def append(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        for row in rows:
            stream.write(json.dumps(row) + '\n')


def codex_event(at, kind, **contents):
    return {'type': 'event_msg', 'timestamp': stamp(at), 'payload': {'type': kind, **contents}}


def counts(i=16, c=4, o=3):
    return {'input_tokens': i, 'cached_input_tokens': c, 'output_tokens': o, 'reasoning_output_tokens': 2}


def sample(at, total=None, last=None, **contents):
    return codex_event(at, 'token_count', info={'total_token_usage': total or {}, 'last_token_usage': last or {}},
                       **contents)


def codex_log(root, thread, at, parent=None, parent_turn=None, fork=None):
    path = root / 'sessions' / f'rollout-{thread}.jsonl'
    source = {'subagent': {'thread_spawn': {'parent_thread_id': parent, 'parent_turn_id': parent_turn}}} if parent else 'cli'
    append(path, {'type': 'session_meta', 'timestamp': stamp(at), 'payload': {
        'id': thread, 'source': source, 'subagent_history_start_ordinal': fork,
    }})
    return path


def claude_sample(at, request, usage, **scope):
    return {'type': 'assistant', 'timestamp': stamp(at), 'message': {'id': request, 'usage': usage}, **scope}


def set_homes(monkeypatch, local):
    root = local.root / 'fixture-codex'
    claude = local.root / 'fixture-claude'
    monkeypatch.setenv('CODEX_HOME', str(root))
    for tool, location in [('codex', root), ('claude', claude)]:
        agent = harnesses.get_agent(tool)
        monkeypatch.setattr(agent, 'transcripts_root', lambda location=location: location)

        def files(thread, *_args, tool=tool, location=location):
            found = (list(location.rglob(f'rollout-{thread}.jsonl')) if tool == 'codex' else
                     [location / f'{thread}.jsonl', *location.glob(f'{thread}/subagents/*.jsonl')])
            return location, [path for path in found if path.is_file()]

        monkeypatch.setattr(agent, 'transcript_files', files)
        if tool == 'claude':
            monkeypatch.setattr(agent, 'side_conversation', lambda path: 'subagents' in path.parts)
    return root, claude


def test_usage_reconciles_roles_children_epochs_and_rounds(local, monkeypatch):
    root, claude = set_homes(monkeypatch, local)
    p = pilot(local)
    assert 'usage' in relay_command(local, 'status')
    from agentop.plugins.relay import meter, telemetry

    project = Projects.find('pilot')
    data = engine.load('pilot')
    t = time.time() + 1
    pc, fc = local.conversations[p.paxton], local.conversations[p.fox]
    codex_log(root, pc, t)
    usage = {'input_tokens': 10, 'cache_read_input_tokens': 4, 'cache_creation_input_tokens': 2, 'output_tokens': 3}
    append(claude / f'{fc}.jsonl', claude_sample(t, 'fox-request', usage))
    worker = engine.execute(project, data, 'M1A1', 'test', {'tool': 'codex', 'model': None, 'why': 'fixture'})
    consult = engine.consult(project, data, None, 'test', {'tool': 'claude', 'model': None, 'why': 'fixture'})
    w = data['workers'][worker['worker']]
    c = data['workers'][consult['worker']]
    w['rounds'][0]['reported_at'] = t + 1
    engine.push_back(project, data, 'M1A1', 'new round', 'gap')
    w['rounds'][1]['sent_at'] = t + 2
    effect1, effect2 = [m for m in data['messages'].values() if m['target'] == w['session']]
    for effect, at in ((effect1, t), (effect2, t + 2)):
        effect.update(session=w['session'], plan='P1', sending_at=at)
    # A saved binding remains available even after the live conversation is replaced.
    meter.anchor(data, w['session'], 'codex', 'worker', 'P1', at=w['opened_at'],
                 action='M1A1', attempt=w['id'], thread='worker-resumed')
    meter.anchor(data, w['session'], 'codex', 'worker', 'P1', at=w['opened_at'],
                 action='M1A1', attempt=w['id'], thread='worker-fresh')
    meter.anchor(data, c['session'], 'claude', 'consult', 'P1', at=c['opened_at'], attempt=c['id'], thread='consult')
    wlog = codex_log(root, 'worker-resumed', t - 5)
    append(wlog, sample(t - 4, counts(80, 20, 10), counts(80, 20, 10)),
           codex_event(t, 'task_started', turn_id='old'),
           codex_event(t, 'user_message', message=f'[relay message {effect1["id"]}]\nfirst'))
    # Both sibling samples have identical usage and timestamps and each fork
    # includes a copied cumulative sample which must not count again.
    for child in ('a', 'b'):
        log = codex_log(root, child, t + 0.25, 'worker-resumed', 'old', fork=2)
        append(log, sample(t, counts(80, 20, 10), counts(80, 20, 10)),
               sample(t + 0.5, counts(96, 24, 13), counts()))
    nested = codex_log(root, 'nested', t + 0.5, 'a')
    append(nested, sample(t + 0.75, counts(), counts()))
    fresh = codex_log(root, 'worker-fresh', t + 2)
    append(fresh, codex_event(t + 2, 'task_started', turn_id='new'),
           codex_event(t + 2, 'user_message', message=f'[relay message {effect2["id"]}]\nsecond'),
           sample(t + 3, counts(), counts()),
           sample(t + 4, counts(1, 0, 1), counts(1, 0, 1)))
    append(claude / 'consult.jsonl', claude_sample(t, 'consult-one', usage),
           claude_sample(t + 1, 'missing-output', {'input_tokens': 4}))
    append(claude / 'consult' / 'subagents' / 'agent-child.jsonl',
           claude_sample(t + 1, 'consult-child', usage, isSidechain=True, agentId='child'))
    append(root / 'sessions' / f'rollout-{pc}.jsonl', sample(t, counts(), counts()))
    relay.collect_usage(project, data)

    # Arrives in a later poll and after the second round has already started.
    missing_time = sample(t + 6, last={'output_tokens': 2})
    del missing_time['timestamp']
    append(wlog, codex_event(t + 2, 'task_started', turn_id='later-on-resumed-thread'),
           sample(t + 5, counts(96, 24, 13), counts(), turn_id='old'), missing_time)
    relay.collect_usage(project, data)
    scope = telemetry.account_scope('codex', root)
    meter.record(data, tool='codex', scope=scope, thread='worker-fresh', request='native-new', at=t + 3, turn='new',
                 effect=effect2['id'], values=meter.tokens('codex', counts()), source='native', covers_turn=True)
    raw = meter.report(data, provenance=True)
    assert {row['role']: row['tokens']['noncached'] for row in raw['roles']} == {
        'paxton': 15, 'fox': 15, 'worker': 75, 'consult': 30,
    }
    assert {row['round']: row['tokens']['noncached'] for row in raw['rounds']
            if row['attempt'] == w['id']} == {1: 60, 2: 15}
    assert raw['total']['tokens']['noncached'] == 135
    assert raw['total']['coverage']['unknown']['noncached'] == 2
    assert raw['unallocated'] == [r['id'] for r in raw['rows'] if r['at'] is None]
    assert raw['plan_only'][0]['tokens']['noncached'] == 60
    assert next(r for r in raw['roles'] if r['role'] == 'fox')['tokens']['cache_creation'] == 2
    assert raw['provenance']['native'] == 1
    assert {r['thread'] for r in raw['rows']} >= {'a', 'b', 'nested', 'consult/agent-child'}
    assert raw['formula'] == 'input-minus-cache-read-plus-output/v1'
    assert all(r['thread'] != 'worker-resumed' or r['at'] is None or r['at'] >= t for r in raw['rows'])
    prior_events = list(data['events'])
    relay.collect_usage(project, data)
    assert meter.report(data, provenance=True) == raw
    assert data['events'] == prior_events

    w['status'] = 'failed'
    data['plans']['P1']['milestones'][0]['actions'][0]['status'] = 'pending'
    retry = engine.execute(project, data, 'M1A1', 'retry', {'tool': 'codex', 'model': None, 'why': 'fixture'})
    other = data['workers'][retry['worker']]
    now = t + 10
    meter.anchor(data, other['session'], 'codex', 'worker', 'P1', at=other['opened_at'],
                 action='M1A1', attempt=other['id'], thread='retry')
    append(codex_log(root, 'retry', now), sample(now, counts(0, 0, 0), counts(0, 0, 0)))
    relay.collect_usage(project, data)
    assert {r['attempt']: r['tokens']['noncached'] for r in meter.report(data)['attempts']}[other['id']] == 0
    engine.save(project.name, data)
    status = relay_command(local, 'status')['usage']
    metrics = relay_command(local, 'metrics')['usage']
    assert status['attempts'] == metrics['attempts']


def test_budget_usage_populated_schema_two_no_read_rewrite(local):
    pilot(local)
    project = Projects.find('pilot')
    data = engine.load('pilot')
    data.pop('usage_v1', None)
    data['future'] = {'keep': [13]}
    data['plans']['P1']['future'] = {'keep': False}
    data['fox_usage']['legacy'] = {'plan': 'P1', 'action': 'M1A1', 'future': 'keep', 'sample': {
        'kind': 'request', 'uncached_input_tokens': 8, 'cache_read_input_tokens': 4,
        'cache_write_input_tokens': 4, 'total_input_tokens': 16, 'output_tokens': 3,
    }}
    engine.save(project.name, data)
    path = Projects.meta_dir('pilot') / 'relay.json'
    before = path.read_bytes()
    old = relay_command(local, 'metrics')
    assert old['legacy_usage_formula'].endswith('/v0')
    assert old['measured_usage']['tokens']['uncached_input_tokens'] == 8
    assert old['usage']['total']['tokens']['noncached'] is None
    assert path.read_bytes() == before
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--limit', '20', '--mode', 'observation-only')
    updated = engine.load('pilot')
    assert updated['schema_version'] == 2 and updated['fox_usage'] == data['fox_usage']
    assert updated['future'] == data['future'] and updated['plans']['P1']['future'] == data['plans']['P1']['future']
