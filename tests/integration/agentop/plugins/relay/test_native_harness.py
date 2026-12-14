"""Structured provider turns: receipts, lifecycle, interrupt and recovery."""

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from agentop.plugins.relay import delivery, engine
from tests.integration.agentop.plugins.relay.test_worker_protection import (
    protected,
    round_done,
    wait,
)
from tests.support.relay import local, relay_command

__all__ = ['local', 'protected']

needs_sandbox = pytest.mark.skipif(sys.platform != 'linux' or not Path('/usr/bin/bwrap').exists(),
                                   reason='protected Workers are verified on Linux with bwrap')

# A headless provider which emits the events the installed CLIs emit, shaped by SPEC's scenario.
PROVIDER = r'''#!/usr/bin/python3
import json, os, re, signal, subprocess, sys, time, uuid
from pathlib import Path

argv = sys.argv[1:]
claude = "-p" in argv
if claude:
    assert argv[argv.index("--input-format") + 1] == "stream-json" and "--replay-user-messages" in argv
    message = json.loads(sys.stdin.readline())
    identity, prompt = message["uuid"], message["message"]["content"][0]["text"]
    resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else None
else:
    identity, prompt = None, sys.stdin.read()
    resumed = argv[argv.index("resume") + 1] if "resume" in argv else None
thread = resumed or str(uuid.uuid4())
turn = str(uuid.uuid4())
home = Path(os.environ["CLAUDE_CONFIG_DIR" if claude else "CODEX_HOME"])
memory = home / "fixture.json"
state = json.loads(memory.read_text()) if resumed else {
    "spec": json.loads(prompt.split("SPEC=", 1)[1].splitlines()[0]),
    "artifact": re.search(r"Write the result to (\S+)\. Preserve", prompt)[1]}
memory.write_text(json.dumps(state))
spec = state["spec"]
scenario, folder = spec["scenario"], Path(spec["folder"])
with (folder / "launches").open("a") as stream:
    stream.write(f"{scenario} {thread} {identity}\n")
history = home / ("projects/x" if claude else "sessions") / (f"{thread}.jsonl" if claude else f"rollout-x-{thread}.jsonl")


def emit(*events):
    for event in events:
        for _ in range(2 if scenario == "duplicate" else 1):
            print(json.dumps(event), flush=True)


def remember(*records):
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")


def rollout(kind, **fields):
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": turn, **fields}}


if scenario != "gone":
    content = [{"type": "text", "text": prompt}]
    remember({"type": "user", "uuid": identity, "promptId": turn, "message": {"role": "user", "content": content}}
             if claude else rollout("item_completed", item={"type": "UserMessage", "content": content}))

lifecycle = lambda value: {"type": "command_lifecycle", "command_uuid": identity, "state": value}
echo = {"type": "user", "uuid": identity, "isReplay": True, "session_id": thread}
begin = ([{"type": "system", "subtype": "init", "session_id": thread}] if claude else
         [{"type": "thread.started", "thread_id": thread}])
if claude:
    accepted = [lifecycle("queued"), lifecycle("started"), *begin, echo, {"type": "assistant", "message": {}}]
    result = lambda subtype="success", reason="completed", error=False: {
        "type": "result", "subtype": subtype, "is_error": error, "terminal_reason": reason,
        "user_message_uuid": identity}
    done, failed = result(), result("success", "api_error", True)
else:
    accepted = [*begin, {"type": "turn.started"}, {"type": "item.completed", "item": {"type": "agent_message"}}]
    done = {"type": "turn.completed", "usage": {"input_tokens": 4, "cached_input_tokens": 1, "output_tokens": 1}}
    failed = {"type": "turn.failed", "error": {"message": "refused"}}


def finish(code=0):
    if claude:
        # Print mode ends once its input closes.
        assert sys.stdin.read() == ""
    sys.exit(code)


if scenario in ("lost", "gone"):
    emit(*begin)
    sys.exit(3)
if scenario == "crash":
    emit(*begin)
    (folder / "ready").write_text("")
    time.sleep(60)
if scenario in ("interrupt", "race", "deaf"):
    def on_interrupt(*_):
        if scenario == "race":
            emit(done)
            sys.exit(0)
        remember(rollout("turn_aborted", reason="interrupted"))
        sys.exit(1)

    if not claude:
        signal.signal(signal.SIGINT, signal.SIG_IGN if scenario == "deaf" else on_interrupt)
    emit(*accepted)
    (folder / "ready").write_text("")
    if claude and scenario != "deaf":
        request = json.loads(sys.stdin.readline())
        assert request["request"] == {"subtype": "interrupt"}
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": request["request_id"]}},
             done if scenario == "race" else result("error_during_execution", "aborted_streaming", True),
             lifecycle("cancelled"))
        finish(0 if scenario == "race" else 1)
    time.sleep(60)

artifact = Path(state["artifact"])
artifact.parent.mkdir(exist_ok=True)
with artifact.open("a") as stream:
    stream.write("evidence\n")
report = subprocess.run(["agentop", "relay", "worker", "report", "--summary", "done"], capture_output=True)
if scenario == "fail":
    emit(*accepted, failed, *([lifecycle("cancelled")] if claude else []))
    finish(1)
if scenario == "reorder":
    # The end arrives before the receipt and start events.
    emit(*begin, done, *[e for e in accepted if e not in begin])
    finish()
emit(*accepted, done, *([lifecycle("completed")] if claude else []))
finish()
'''


@pytest.fixture
def harness(protected, monkeypatch):
    monkeypatch.setenv('AGENTOP_TMUX_SOCKET', f'relay-test-{os.getpid()}')
    for name in ('codex', 'claude'):
        (protected.local.root / 'bin' / name).write_text(PROVIDER)
    protected.folder = protected.project.dir
    return protected


def fox(env, *args, code=0):
    env.local.here.session = env.pilot.fox
    return relay_command(env.local, 'fox', *args, code=code)


def start(env, tool, scenario, action='M1A2'):
    (env.folder / 'ready').unlink(missing_ok=True)
    brief = 'SPEC=' + json.dumps({'folder': str(env.folder), 'scenario': scenario})
    return fox(env, 'execute', action, '--brief', brief, '--tool', tool)['worker']


def turn_of(data, wid, number=1):
    worker = data['workers'][wid]
    return data['supervised'][worker['rounds'][number - 1]['reservation']]


def over(wid, number=1):
    def done(data):
        if len(data['workers'][wid]['rounds']) < number:
            return False
        r = turn_of(data, wid, number)
        return r['state'] in ('settled', 'ambiguous') and r.get('native', {}).get('phase') in (
            'completed', 'error', 'cancelled', 'disconnected')

    return done


def events(data, wid, number=1):
    r = turn_of(data, wid, number)
    return [e['kind'] for e in data['events']
            if e.get('reservation') == r['id'] and e['kind'].startswith('turn.')]


def acks(data, effect):
    return [e for e in data['events'] if e['kind'] == 'message.acknowledged' and e['effect'] == effect]


def check(data, wid, *, phase, receipt, source='provider', number=1):
    r = turn_of(data, wid, number)
    turn = r['native']
    message = data['messages'][turn['effect']]
    assert (turn['phase'], turn['terminal_source'], turn['receipt']) == (phase, source, receipt), turn
    kinds = events(data, wid, number)
    end = {'error': 'turn.failed'}.get(phase, f'turn.{phase}')
    assert [k for k in kinds if k in ('turn.completed', 'turn.failed', 'turn.cancelled', 'turn.disconnected')] == [end]
    assert kinds.count('turn.started') <= 1
    if receipt == 'acknowledged':
        assert message['submission'] == 'acknowledged' and message['receipt']['id'] == turn['input_id']
        assert len(acks(data, turn['effect'])) == 1
    else:
        assert (message['state'], message['submission']) == ('uncertain', 'uncertain')
        assert not acks(data, turn['effect'])
    return turn, message


def launches(env):
    return (env.folder / 'launches').read_text().splitlines()


@needs_sandbox
@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_native_harness_lifecycle_receipts_and_reconnect(harness, tool):
    env = harness
    # Completion, then a resumed round as a new input of the same conversation.
    wid = start(env, tool, 'duplicate', 'M1A1')
    data = wait(round_done(wid, 1))
    data = wait(over(wid))
    first, message = check(data, wid, phase='completed', receipt='acknowledged')
    assert first['generation'] == 1 and first['thread'] and not first['anomalies']
    assert message['receipt']['kind'] == ('provider-history' if tool == 'codex' else 'provider-lifecycle')
    if tool == 'codex':
        native_rows = [r for r in data['usage_v1']['rows'].values() if r['source'] == 'native']
        assert len(native_rows) == 1 and native_rows[0]['tokens']['noncached'] == 4
    fox(env, 'push-back', 'M1A1', '--gap', 'Again')
    wait(round_done(wid, 2))
    data = wait(over(wid, 2))
    second, _ = check(data, wid, phase='completed', receipt='acknowledged', number=2)
    assert second['generation'] == 2 and second['thread'] == first['thread']
    assert second['input_id'] != first['input_id'] and second['effect'] != first['effect']
    assert turn_of(data, wid)['native'] == first
    assert [line.split()[1] for line in launches(env)] == [first['thread']] * 2
    fox(env, 'signoff', 'M1A1', '--checked', 'Seen')

    wid = start(env, tool, 'reorder')
    data = wait(over(wid))
    turn, _ = check(data, wid, phase='completed', receipt='acknowledged')
    # Nothing arriving after the terminal event moves the turn again.
    assert events(data, wid)[-1] == 'turn.completed'
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    wid = start(env, tool, 'fail')
    data = wait(over(wid))
    check(data, wid, phase='error', receipt='acknowledged')
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    # The process ends without a receipt or a terminal event: history proves receipt, not completion.
    wid = start(env, tool, 'lost')
    data = wait(over(wid))
    _, message = check(data, wid, phase='disconnected', receipt='acknowledged', source='relay')
    assert message['receipt']['kind'] == 'provider-history'
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    wid = start(env, tool, 'gone')
    data = wait(over(wid))
    check(data, wid, phase='disconnected', receipt='uncertain', source='relay')
    count = len(launches(env))
    for _ in range(3):
        try:
            delivery.tick('pilot')
        except BlockingIOError:
            pass
        time.sleep(0.2)
    assert len(launches(env)) == count
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    # The supervisor dies with the turn open; the next service pass rebuilds it from durable records.
    wid = start(env, tool, 'crash')
    wait(lambda d: (env.folder / 'ready').exists() and turn_of(d, wid)['state'] == 'running')
    os.killpg(turn_of(engine.load('pilot'), wid)['identity']['pid'], signal.SIGKILL)
    data = wait(over(wid))
    check(data, wid, phase='disconnected', receipt='acknowledged', source='relay')
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    wid = start(env, tool, 'interrupt')
    wait(lambda _: (env.folder / 'ready').exists())
    assert fox(env, 'stop-worker', wid, '--reason', 'Enough')['outcome'] == 'terminated'
    data = wait(over(wid))
    turn, _ = check(data, wid, phase='cancelled', receipt='acknowledged',
                    source='provider' if tool == 'claude' else 'history')
    assert turn['interrupt']['method'] == ('control-request' if tool == 'claude' else 'sigint')
    assert events(data, wid).index('turn.interrupt-requested') < events(data, wid).index('turn.cancelled')
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    # The provider had already finished its answer: its terminal signal wins over the interrupt.
    wid = start(env, tool, 'race')
    wait(lambda _: (env.folder / 'ready').exists())
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')
    data = wait(over(wid))
    turn, _ = check(data, wid, phase='completed', receipt='acknowledged')
    assert turn['interrupt']

    # A provider which ignores the interrupt is terminated, and the record says Relay ended it.
    wid = start(env, tool, 'deaf')
    wait(lambda _: (env.folder / 'ready').exists())
    fox(env, 'stop-worker', wid, '--reason', 'Ignores the interrupt')
    data = wait(over(wid))
    check(data, wid, phase='cancelled', receipt='acknowledged', source='relay')
    fox(env, 'give-up', 'M1A2', '--learned', 'Next scenario')

    # Interactive coordinators keep the pasted, transcript-acknowledged path and say that it is degraded.
    qid = fox(env, 'confirm', '--question', 'Continue?', '--recommend', 'Yes')['id']
    env.local.here.session = env.pilot.paxton
    relay_command(env.local, 'paxton', 'answer', qid, 'Yes', '--by', 'owner')

    def told(d):
        env.local.signal(env.pilot.fox, 'Stop')
        return any(m.get('question') == qid and m['target'] == 'fox' and m.get('submission') == 'acknowledged'
                   for m in d['messages'].values())

    data = wait(told)
    sent = next(m for m in data['messages'].values() if m.get('question') == qid and m['target'] == 'fox')
    assert sent['transport'] == 'interactive-degraded' and sent['receipt']['kind'] == 'transcript'
    status = relay_command(env.local, 'status', '--history')['transports']
    assert status['version'] == 1 and {r['level'] for r in status['roles'].values()} == {'degraded'}
    assert status['roles']['fox']['terminal'] == 'hooks and screen'
    mode = 'exec' if tool == 'codex' else 'print'
    native = next(p for p in status['providers'] if (p['provider'], p['mode']) == (tool, mode))
    assert native['level'] == 'native' and native['admission'] == 'none'
    assert {t['phase'] for turns in status['turns'].values() for t in turns} >= {
        'completed', 'error', 'cancelled', 'disconnected'}


def record(tool, **stop):
    from agentop.plugins.relay import native

    r = {'id': 'r1', 'worker': 'W1', 'round': 1, 'effect': 'e1', **stop}
    data = {'events': [], 'supervised': {'r1': r},
            'messages': {'e1': {'id': 'e1', 'state': 'sent', 'submission': 'submitted'}}}
    native.begin(data, r, tool, 'the prompt')
    return native, data, r, data['messages']['e1']


def test_native_adapters_keep_one_receipt_and_one_terminal():
    native, data, r, message = record('claude')
    turn, identity = r['native'], r['native']['input_id']
    lifecycle = {'type': 'command_lifecycle', 'command_uuid': identity, 'state': 'queued'}
    native.observe(data, r, lifecycle)
    # A transport acknowledgment is not a receipt.
    assert (turn['phase'], turn['receipt'], message['submission']) == ('accepted', 'accepted', 'submitted')
    native.observe(data, r, {'type': 'user', 'uuid': 'another', 'isReplay': True})
    native.observe(data, r, {'type': 'result', 'is_error': False, 'user_message_uuid': 'another'})
    assert turn['phase'] == 'accepted' and turn['anomalies'] and message['submission'] == 'submitted'
    failed = {'type': 'result', 'is_error': True, 'terminal_reason': 'api_error', 'user_message_uuid': identity}
    native.observe(data, r, failed)
    for item in (lifecycle, {**lifecycle, 'state': 'started'}, {**lifecycle, 'state': 'cancelled'},
                 {'type': 'assistant'}, failed, {'type': 'user', 'uuid': identity, 'isReplay': True}):
        native.observe(data, r, item)
    assert (turn['phase'], turn['receipt']) == ('error', 'acknowledged')
    assert [e['kind'] for e in data['events']] == ['turn.accepted', 'message.acknowledged', 'turn.failed']
    # After the terminal signal there is nothing left to interrupt.
    assert not native.request_interrupt(data, r, 'control-request') and turn['interrupt'] is None
    native.observe(data, r, {'type': 'result', 'is_error': False, 'user_message_uuid': identity})
    assert turn['phase'] == 'error' and 'later reported completed' in turn['anomalies'][-1]


def test_codex_exec_proves_receipt_and_interrupt_only_from_history(tmp_path):
    native, data, r, message = record('codex', stop={'reason': 'operator stop'})
    turn = r['native']
    native.observe(data, r, {'type': 'thread.started', 'thread_id': 't1'})
    native.observe(data, r, {'type': 'error', 'message': 'retrying'})
    native.observe(data, r, {'type': 'turn.started'})
    assert (turn['phase'], turn['receipt']) == ('busy', 'submitted') and message['submission'] == 'submitted'
    root = tmp_path / 'sessions'
    native.settle(data, r, root)
    assert (turn['phase'], turn['terminal_source'], turn['receipt']) == ('cancelled', 'relay', 'uncertain')
    assert message['state'] == 'uncertain'

    root.mkdir()
    # History which the Worker can write is never read through a link.
    outside = tmp_path / 'outside.jsonl'
    content = [{'type': 'text', 'text': 'the prompt'}]
    said = {'type': 'item_completed', 'turn_id': 'u1', 'item': {'type': 'UserMessage', 'content': content}}
    ended = {'type': 'task_complete', 'turn_id': 'u1', 'error': None}
    outside.write_text(''.join(json.dumps({'type': 'event_msg', 'payload': p}) + '\n' for p in (said, ended)))
    (root / 'rollout-t1.jsonl').symlink_to(outside)
    native.settle(data, r, root)
    assert turn['receipt'] == 'uncertain'
    (root / 'rollout-t1.jsonl').unlink()
    (root / 'rollout-t1.jsonl').write_text(outside.read_text())
    native.settle(data, r, root)
    native.settle(data, r, root)
    # Saved history replaces what Relay only inferred, once.
    assert (turn['phase'], turn['terminal_source'], turn['receipt'], turn['turn_id']) == (
        'completed', 'history', 'acknowledged', 'u1')
    assert [e['kind'] for e in data['events']].count('message.acknowledged') == 1
    assert message['state'] == 'sent' and message['submission'] == 'acknowledged'


def test_an_exec_total_does_not_hide_a_later_resumed_round():
    from agentop.plugins.relay import meter

    def row(rid, source, at, request):
        return {'id': rid, 'tool': 'codex', 'account_scope': 's', 'thread': 't', 'turn': None, 'at': at,
                'source': source, 'request': request, 'covers_turn': source == 'native', 'aliases': []}

    rows = [row('total', 'native', 20, 'exec:r1'), row('first', 'rollout', 19, 'interval:1'),
            row('untimed', 'rollout', None, 'interval:2'), row('resumed', 'rollout', 30, 'interval:3')]
    data = {'usage_v1': {'rows': {r['id']: r for r in rows}}}
    assert [r['id'] for r in meter.effective_rows(data)] == ['total', 'resumed']
