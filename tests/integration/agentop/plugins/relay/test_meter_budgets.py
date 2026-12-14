import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import psutil
import pytest

from agentop import harnesses
from agentop.core import Projects
from agentop.plugins.relay import confine, delivery, engine, relay
from tests.support.relay import ADMIT, local, pilot, relay_command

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


def fake_provider(local):
    path = local.root / 'bin' / 'codex'
    root = local.root / 'fixture-codex'
    (root / 'auth.json').write_text(json.dumps({'OPENAI_API_KEY': 'fixture-key'}))
    path.write_text('#!/usr/bin/python3\n' + '''
import datetime, json, os, subprocess, sys, time
from pathlib import Path
from uuid import uuid4

root = Path(os.environ["CODEX_HOME"])
prompt = sys.stdin.read()
mode = "hold" if "Revocation fixture" in prompt or "stale fixture" in prompt else "complete" if "original fixture" in prompt else None
thread = f"controlled-hold-{uuid4().hex}" if mode == "hold" else "controlled-thread"
if mode == "complete":
    thread = uuid4().hex
print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
if mode == "complete":
    summary = "follow-up" if "Fox pushes back" in prompt else "initial"
    result = subprocess.run(["agentop", "relay", "worker", "report", "--summary", summary, "--blocked"],
                            capture_output=True, text=True)
    if result.returncode:
        print(json.dumps({"type": "turn.failed", "error": result.stderr}), flush=True)
        sys.exit(8)
    print(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 4, "cached_input_tokens": 1, "output_tokens": 1}}), flush=True)
    sys.exit(0)
# Keep a real subprocess alive during the running turn.
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "relay-fixture-child"],
                         start_new_session=True)
if mode == "hold":
    time.sleep(30)
time.sleep(0.35)
stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
parent = root / "sessions" / "rollout-controlled-thread.jsonl"
parent.parent.mkdir(parents=True, exist_ok=True)
parent.write_text(json.dumps({"type": "session_meta", "timestamp": stamp,
                              "payload": {"id": "controlled-thread"}}) + "\\n")
descendant = parent.with_name("rollout-controlled-child.jsonl")
values = {"input_tokens": 16, "cached_input_tokens": 4, "output_tokens": 3}
rows = [{"type": "session_meta", "timestamp": stamp,
         "payload": {"id": "controlled-child", "parent_thread_id": "controlled-thread"}},
        {"type": "event_msg", "timestamp": stamp,
         "payload": {"type": "token_count", "info": {"total_token_usage": values, "last_token_usage": values}}}]
descendant.write_text("".join(json.dumps(row) + "\\n" for row in rows))
time.sleep(30)
''')
    path.chmod(0o755)


def fixture_processes(marker='relay-fixture-child'):
    return [p for p in psutil.process_iter(['cmdline', 'status'])
            if marker in (p.info['cmdline'] or []) and p.info['status'] != psutil.STATUS_ZOMBIE]


def poll(project, predicate, *, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            delivery.tick(project)
        except BlockingIOError:
            pass
        data = engine.load(project)
        if predicate(data):
            return data
        time.sleep(0.025)
    pytest.fail(f'timed out: {data.get("budget_reservations")}')


@pytest.mark.skipif(sys.platform != 'linux' or not hasattr(os, 'pidfd_open'), reason='controlled path requires Linux pidfd')
def test_budget_admission_survives_concurrency_and_crash(local, monkeypatch, capsys):
    root, claude = set_homes(monkeypatch, local)
    root.mkdir()
    fake_provider(local)
    monkeypatch.setattr(confine, 'admit', ADMIT)
    # The detached supervisor must import this checkout from the project cwd.
    checkout = Path(relay.__file__).parents[4]
    monkeypatch.setenv('PYTHONPATH', str(checkout / 'src'))
    p = pilot(local, count=4)
    project = Projects.find('pilot')
    t = time.time()
    pc, fc = local.conversations[p.paxton], local.conversations[p.fox]
    append(codex_log(root, pc, t), sample(t, counts(0, 0, 0), counts(0, 0, 0)))
    append(claude / f'{fc}.jsonl', claude_sample(t, 'fox-zero', dict.fromkeys(
        ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'), 0)))
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--limit', '20', '--reserve', '12')
    from agentop.plugins.relay import budget, controlled
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '12')
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A2', '--limit', '12')
    selection = {'tool': 'codex', 'model': None, 'why': 'fixture'}
    barrier = Barrier(2)

    def admit(action):
        barrier.wait()
        with relay.locked('pilot'):
            data = engine.load('pilot')
            try:
                result = engine.execute(project, data, action, 'budget fixture', selection)
            except budget.AdmissionDenied as exc:
                return str(exc)
            engine.save('pilot', data)
            return result

    with ThreadPoolExecutor(2) as executor:
        admission = list(executor.map(admit, ('M1A1', 'M1A2')))
    won, = [r for r in admission if isinstance(r, dict)]
    rejected, = [r for r in admission if isinstance(r, str)]
    assert 'insufficient unreserved' in rejected
    data = engine.load('pilot')
    w = data['workers'][won['worker']]
    rid = w['rounds'][0]['reservation']
    held = data['budget_reservations'][rid]
    assert held['amounts'] == {'P1': 12, f'P1/{w["action"]}': 12}
    assert held['state'] == 'reserved'

    # The real watcher reads the rollout while the process and child are live.
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
    try:
        data = poll('pilot', lambda s: s['budget_reservations'][rid]['state'] == 'ambiguous')
        r = data['budget_reservations'][rid]
        stop = r['stop']
        assert stop['reason'] == f'P1/{w["action"]} exhausted'
        assert stop['observed'] == 15 and stop['overshoot_lower_bound'] == 3
        assert stop['threshold_observed_at'] <= stop['requested_at'] <= stop['observed_at']
        assert 0 <= stop['latency_seconds'] < 5
        with capsys.disabled():
            print(f"request_to_stop={stop['latency_seconds']:.6f}s overshoot_lower_bound={stop['overshoot_lower_bound']}")
        assert stop['coverage_after_stop'] == 'unseen_possible'
        # The child left the supervisor's process group; the PID namespace still takes it down.
        assert not fixture_processes()
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)

    local.here.session = p.fox
    loser = 'M1A2' if w['action'] == 'M1A1' else 'M1A1'
    failure = relay_command(local, 'fox', 'execute', loser, '--brief', 'must wait', '--tool', 'codex', code=3)
    assert 'unknown' in failure.err
    relay_command(local, 'fox', 'give-up', w['action'], '--learned', 'Retained interrupted reservation')
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--revoke')
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', loser, '--limit', '12', '--mode', 'strict')
    local.here.session = p.fox
    refusal = relay_command(local, 'fox', 'execute', loser, '--brief', 'must refuse', '--tool', 'codex', code=3)
    assert 'Strict budgets' in refusal.err
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', loser, '--limit', '12')
    with relay.locked('pilot'):
        data = engine.load('pilot')
        rejected = engine.execute(project, data, loser, 'launch rejection', selection)
        engine.save('pilot', data)
    def reject_launch(*_):
        raise OSError('fixture spawn failure')

    with monkeypatch.context() as patch:
        patch.setattr(controlled, 'launch', reject_launch)
        delivery.tick('pilot')
    data = engine.load('pilot')
    rejected_rid = data['workers'][rejected['worker']]['rounds'][0]['reservation']
    assert data['budget_reservations'][rejected_rid]['state'] == 'rejected'
    assert budget.outstanding(data, f'P1/{loser}') == 0
    # A crash after publishing launch intent is ambiguous across reopen. Its full
    # reservation remains held until positive rejection evidence appears.
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A3', '--limit', '12')
    with relay.locked('pilot'):
        data = engine.load('pilot')
        crash = engine.execute(project, data, 'M1A3', 'crash point', selection)
        crash_rid = data['workers'][crash['worker']]['rounds'][0]['reservation']
        data['budget_reservations'][crash_rid].update(state='launching', launching_at=time.time() - 301)
        engine.save('pilot', data)
    data = poll('pilot', lambda s: 'stop' in s['budget_reservations'][crash_rid])
    assert data['budget_reservations'][crash_rid]['state'] == 'launching'
    assert budget.outstanding(data, 'P1/M1A3') == 12

    local.here.session = p.fox
    relay_command(local, 'fox', 'give-up', loser, '--learned', 'Verified provider spawn rejection')
    launched = relay_command(local, 'fox', 'execute', loser, '--brief', 'Revocation fixture', '--tool', 'codex')
    live_rid = engine.load('pilot')['workers'][launched['worker']]['rounds'][0]['reservation']
    poll('pilot', lambda s: s['budget_reservations'][live_rid].get('thread', '').startswith('controlled-hold-'))
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', loser, '--revoke')
    data = poll('pilot', lambda s: s['budget_reservations'][live_rid]['state'] == 'ambiguous')
    assert data['budget_reservations'][live_rid]['stop']['reason'] == 'enforcing budget changed or revoked'
    assert budget.outstanding(data, f'P1/{loser}') == 12
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A4',
                  '--limit', '12', '--stale-seconds', '1')
    local.here.session = p.fox
    # A provider this host cannot supervise (no pidfd or binary) gets no stop budget.
    with monkeypatch.context() as patch:
        patch.setattr(budget, 'supports', lambda tool: tool == 'codex')
        refused = relay_command(local, 'fox', 'execute', 'M1A4', '--brief', 'must refuse', '--tool', 'claude', code=3)
    assert 'observation-only' in refused.err
    stale_worker = relay_command(local, 'fox', 'execute', 'M1A4', '--brief', 'stale fixture', '--tool', 'codex')
    stale_rid = engine.load('pilot')['workers'][stale_worker['worker']]['rounds'][0]['reservation']
    data = poll('pilot', lambda s: s['budget_reservations'][stale_rid]['state'] == 'ambiguous')
    assert data['budget_reservations'][stale_rid]['stop']['reason'] == 'stale usage while Worker running'
    assert budget.outstanding(data, 'P1/M1A4') == 12
    kinds = {e['kind'] for e in data['events']}
    assert {'usage.observed', 'budget.reserved', 'budget.exhausted', 'budget.settled',
            'worker.stop-requested', 'worker.stopped'} <= kinds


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



@pytest.mark.skipif(sys.platform != 'linux' or not hasattr(os, 'pidfd_open'), reason='controlled path requires Linux pidfd')
def test_controlled_round_completion_releases_reserve_and_authenticates_report(local, monkeypatch):
    root, _ = set_homes(monkeypatch, local)
    root.mkdir()
    fake_provider(local)
    checkout = Path(relay.__file__).parents[4]
    monkeypatch.setenv('PYTHONPATH', str(checkout / 'src'))
    monkeypatch.setattr(confine, 'admit', ADMIT)
    p = pilot(local)
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '30', '--reserve', '10')
    local.here.session = p.fox
    result = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'original fixture', '--tool', 'codex')
    wid = result['worker']

    def settled(data, total):
        rows = list(data['budget_reservations'].values())
        return len(rows) == total and all(r['state'] == 'settled' for r in rows)

    data = poll('pilot', lambda s: settled(s, 1))
    assert data['workers'][wid]['rounds'][0]['summary'] == 'initial'
    assert relay_command(local, 'metrics')['budgets']['scopes'][0]['reserved'] == 0
    relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'Try once more')
    data = poll('pilot', lambda s: settled(s, 2))
    worker = data['workers'][wid]
    assert worker['rounds'][1]['summary'] == 'follow-up'
    result = relay_command(local, 'metrics')
    assert len({r['thread'] for r in result['usage']['rows']}) == 2
    assert [r['tokens']['noncached'] for r in result['usage']['rounds'] if r['attempt'] == wid] == [4, 4]
    assert result['budgets']['scopes'][0]['measured'] == 8
    assert result['budgets']['scopes'][0]['reserved'] == 0


CLAUDE_PROVIDER = '''#!/usr/bin/python3
import datetime, json, os, subprocess, sys, time
from pathlib import Path
from uuid import uuid4

frame = json.loads(sys.stdin.readline())
sid = str(uuid4())
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
print(json.dumps({"type": "user", "uuid": frame["uuid"], "session_id": sid, "isReplay": True,
                  "message": frame["message"]}), flush=True)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "relay-claude-fixture-child"],
                         start_new_session=True)
time.sleep(0.35)
stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
log = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-fixture" / f"{sid}.jsonl"
log.parent.mkdir(parents=True, exist_ok=True)
usage = {"input_tokens": 10, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2, "output_tokens": 3}
log.write_text(json.dumps({"type": "assistant", "timestamp": stamp, "sessionId": sid,
                           "message": {"id": "msg-first", "model": "fixture", "usage": usage}}) + "\\n")
print(json.dumps({"type": "assistant", "session_id": sid, "message": {"id": "msg-first", "usage": usage}}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request.get("type") == "control_request":
        print(json.dumps({"type": "control_response", "response": {"subtype": "success",
                          "request_id": request["request_id"]}}), flush=True)
        print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                          "session_id": sid}), flush=True)
        # The provider is slow to leave: the supervisor's deadline and the PID namespace end it.
        time.sleep(30)
time.sleep(30)
'''


@pytest.mark.skipif(sys.platform != 'linux' or not hasattr(os, 'pidfd_open') or not Path('/usr/bin/bwrap').exists(),
                    reason='controlled path requires Linux pidfd and bwrap')
def test_claude_stop_after_observation_records_overshoot_and_late_usage(local, monkeypatch, capsys):
    from agentop.plugins.relay import budget, controlled

    monkeypatch.setattr(confine, 'admit', ADMIT)
    # The service reads the Worker's private transcripts with the real Claude layout.
    monkeypatch.setattr(harnesses.get_agent('claude'), 'transcript_files', lambda thread, root=None: (
        root, sorted(p for p in (root or local.root).glob(f'*/{thread}.jsonl') if p.is_file())))
    binary = local.root / 'bin' / 'claude'
    binary.write_text(CLAUDE_PROVIDER)
    binary.chmod(0o755)
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'fixture-key')
    monkeypatch.setenv('PATH', f'{local.root / "bin"}:/usr/bin')
    monkeypatch.setenv('PYTHONPATH', str(Path(relay.__file__).parents[4] / 'src'))
    p = pilot(local, count=1)
    assert budget.supports('claude') and budget.capabilities()['linux_claude_print'] == budget.CONTROL
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '12')
    local.here.session = p.fox
    launched = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'claude budget fixture', '--tool', 'claude')
    wid = launched['worker']
    rid = engine.load('pilot')['workers'][wid]['rounds'][0]['reservation']
    data = poll('pilot', lambda s: s['budget_reservations'][rid]['state'] == 'ambiguous', timeout=30)
    r = data['budget_reservations'][rid]
    stop = r['stop']
    assert r['thread'] and stop['reason'] == 'P1/M1A1 exhausted'
    assert stop['observed'] == 15 and stop['limit'] == 12 and stop['overshoot_lower_bound'] == 3
    assert stop['threshold_observed_at'] <= stop['requested_at'] <= stop['observed_at']
    assert 0 <= stop['latency_seconds'] < 10 and stop['coverage_after_stop'] == 'unseen_possible'
    assert r['native']['interrupt']['method'] == 'control-request'
    assert not fixture_processes('relay-claude-fixture-child') and data['workers'][wid]['stopped']
    with capsys.disabled():
        print(f"claude request_to_stop={stop['latency_seconds']:.6f}s overshoot_lower_bound={stop['overshoot_lower_bound']}")

    # A row written after the stop still counts: the overshoot bound rises instead of the usage vanishing.
    home = controlled.provider_root('claude', controlled.worker_home('pilot', wid))
    log, = home.glob(f'*/{r["thread"]}.jsonl')
    late = {'input_tokens': 5, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 0}
    append(log, {'type': 'assistant', 'timestamp': stamp(time.time()), 'sessionId': r['thread'],
                 'message': {'id': 'msg-late', 'model': 'fixture', 'usage': late}})
    data = poll('pilot', lambda s: s['budget_reservations'][rid]['stop'].get('late_after_stop'))
    stop = data['budget_reservations'][rid]['stop']
    assert stop['late_after_stop'] == 5 and stop['overshoot_lower_bound'] == 8 and stop['measured_at_stop'] == 15
    # A row without usable counts is unknown, never zero.
    append(log, {'type': 'assistant', 'timestamp': stamp(time.time()), 'sessionId': r['thread'],
                 'message': {'id': 'msg-unpriced', 'model': 'fixture', 'usage': {'output_tokens': 2}}})
    data = poll('pilot', lambda s: s['budget_reservations'][rid]['stop'].get('unknown_after_stop'))
    assert data['budget_reservations'][rid]['stop']['unknown_after_stop'] == 1
    kinds = [e['kind'] for e in data['events']]
    assert {'budget.reserved', 'budget.exhausted', 'worker.stop-requested', 'worker.stopped'} <= set(kinds)
    assert kinds.count('usage.late-after-stop') == 2
    # Unknown coverage now blocks new budgeted admission in the scope.
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'Budget stopped the Claude turn')
    refused = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'again', '--tool', 'claude', code=3)
    assert 'unknown' in refused.err
