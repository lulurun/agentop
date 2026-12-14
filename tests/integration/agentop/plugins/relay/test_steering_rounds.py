"""Steering, checkpoints, fresh replacements and question revisions."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from agentop import ops
from agentop.core import OpsError, Projects
from agentop.plugins.relay import delivery, engine
from tests.integration.agentop.plugins.relay.test_worker_protection import (
    protected,
    round_done,
    wait,
)
from tests.support.relay import document, local, pilot, relay_command

__all__ = ['local', 'protected']

needs_sandbox = pytest.mark.skipif(sys.platform != 'linux' or not Path('/usr/bin/bwrap').exists(),
                                   reason='protected Workers are verified on Linux with bwrap')

# A headless provider which logs each turn's prompt, pauses at gates and reports, twice if refused.
PROVIDER = r'''#!/usr/bin/python3
import json, os, re, subprocess, sys, time, uuid
from pathlib import Path

argv = sys.argv[1:]
prompt = (json.loads(sys.stdin.readline())["message"]["content"][0]["text"] if "-p" in sys.argv
          else sys.stdin.read())
resumed = argv[argv.index("resume") + 1] if "resume" in argv else argv[argv.index("--resume") + 1] if "--resume" in argv else None
claude = "-p" in argv
thread = resumed or str(uuid.uuid4())
home = Path(os.environ["CLAUDE_CONFIG_DIR" if claude else "CODEX_HOME"])
memory = home / "fixture-conversation.json"
if claude:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": thread}), flush=True)
else:
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
if resumed:
    state = json.loads(memory.read_text())
    state["turn"] += 1
else:
    state = {"spec": json.loads(prompt.split("SPEC=", 1)[1].splitlines()[0]), "turn": 1,
             "worker": re.search(r"You are Worker (W\d+)", prompt)[1],
             "artifact": re.search(r"Write the result to (\S+)\. Preserve", prompt)[1]}
memory.write_text(json.dumps(state))
spec, name = state["spec"], f'{state["worker"]}-{state["turn"]}'
folder = Path(spec["folder"])
log = {"prompt": prompt, "resumed": resumed, "thread": thread}


def agentop(*args):
    done = subprocess.run(["agentop", "relay", "worker", *args], capture_output=True, text=True)
    return {"code": done.returncode, "out": done.stdout, "err": done.stderr}


def gate(step):
    (folder / f"at-{name}-{step}").write_text("")
    end = time.monotonic() + 40
    while state["turn"] == 1 and step in spec.get("gates", []) and not (folder / f"go-{name}-{step}").exists():
        if time.monotonic() > end:
            sys.exit(8)
        time.sleep(0.05)


artifact = Path(state["artifact"])
artifact.parent.mkdir(exist_ok=True)
with artifact.open("a") as stream:
    stream.write(f"evidence of {name}\n")
gate("start")
log["inbox"] = agentop("inbox")
gate("working")
log["report"] = agentop("report", "--summary", f"report of {name}")
if log["report"]["code"]:
    log["retry"] = agentop("report", "--summary", f"report of {name}")
log["after"] = agentop("inbox")
(folder / f"log-{name}.json").write_text(json.dumps(log))
if claude:
    print(json.dumps({"type": "result", "is_error": False}), flush=True)
else:
    print(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 4, "cached_input_tokens": 1, "output_tokens": 1}}), flush=True)
'''


@pytest.fixture
def turns(protected, monkeypatch):
    # No delivery helper beside the test: it would write records between two assertions.
    monkeypatch.setenv('AGENTOP_TMUX_SOCKET', f'relay-test-{os.getpid()}')
    for name in ('codex', 'claude'):
        (protected.local.root / 'bin' / name).write_text(PROVIDER)
    protected.folder = protected.project.dir
    return protected


def fox(env, *args, code=0):
    env.local.here.session = env.pilot.fox
    return relay_command(env.local, 'fox', *args, code=code)


def paxton(env, *args, code=0):
    env.local.here.session = env.pilot.paxton
    return relay_command(env.local, 'paxton', *args, code=code)


def start(env, action, tool, **spec):
    brief = 'SPEC=' + json.dumps({'folder': str(env.folder), **spec})
    return fox(env, 'execute', action, '--brief', brief, '--tool', tool)['worker']


def tick():
    """One service pass; a turn's broker or supervisor may hold the lock for a moment."""
    for _ in range(100):
        try:
            return delivery.tick('pilot')
        except BlockingIOError:
            time.sleep(0.05)
    delivery.tick('pilot')


def reached(env, name, step):
    wait(lambda _: (env.folder / f'at-{name}-{step}').exists())


def release(env, name, step):
    (env.folder / f'go-{name}-{step}').write_text('')


def turn_log(env, name):
    return json.loads((env.folder / f'log-{name}.json').read_text())


def instructions(wid):
    return [m for m in engine.load('pilot')['messages'].values()
            if m.get('kind') == 'instruction' and m['worker'] == wid]


def kinds(data):
    return [e['kind'] for e in data['events']]


def records():
    return (Projects.meta_dir('pilot') / 'relay.json').read_bytes()


@needs_sandbox
@pytest.mark.parametrize('tool', ['codex', 'claude'])
def test_running_steer_and_owner_correction_are_scoped(turns, tool):
    env = turns
    wid = start(env, 'M1A1', tool, gates=['start', 'working'])
    early = fox(env, 'steer', 'M1A1', '--text', 'Begin with the tests')['instruction']
    before = records()
    for args in (('M1A1', '--plan', 'P9'), ('M1A1', '--worker', 'W9'), ('M1A2',)):
        fox(env, 'steer', *args, '--text', 'no', code=3)
    env.local.here.session = env.pilot.paxton
    relay_command(env.local, 'fox', 'steer', 'M1A1', '--text', 'no', code=3)
    assert records() == before
    reached(env, f'{wid}-1', 'start')

    steered = fox(env, 'steer', 'M1A1', '--text', 'Use blue')['instruction']
    qid = fox(env, 'confirm', '--action', 'M1A1', '--question', 'Which format?', '--recommend', 'JSON')['id']
    paxton(env, 'answer', qid, 'Answer one', '--by', 'owner')
    paxton(env, 'answer', qid, 'Answer two', '--by', 'owner')
    tick()
    tick()
    found = {m['id']: m for m in instructions(wid)}
    assert found[early]['via'] == 'turn-prompt' and found[early]['submission'] == 'submitted'
    assert found[steered]['state'] == 'held' and found[steered]['submission'] == 'pending'
    first, second = [m for m in found.values() if m['source'] == 'owner-answer']
    assert (first['disposition'], first['state'], second['state']) == ('superseded', 'dropped', 'held')
    assert len(engine.load('pilot')['supervised']) == 1
    shown = relay_command(env.local, 'status')['instructions']
    assert [m['id'] for m in shown] == list(found)

    release(env, f'{wid}-1', 'start')
    reached(env, f'{wid}-1', 'working')
    # A correction after the earlier answer was taken.
    paxton(env, 'answer', qid, 'Answer three', '--by', 'owner')
    release(env, f'{wid}-1', 'working')
    data = wait(round_done(wid, 1))
    log = turn_log(env, f'{wid}-1')
    assert 'Begin with the tests' in log['prompt'] and 'worker inbox' in log['prompt']
    inbox = log['inbox']['out']
    assert 'Use blue' in inbox and 'Answer two' in inbox and 'Answer one' not in inbox and 'Answer three' not in inbox
    assert log['report']['code'] == 3 and 'Answer three' in log['report']['err']
    assert 'replaces answer revision 2' in log['report']['err'] and 'Use blue' not in log['report']['err']
    assert log['retry']['code'] == 0
    # Nothing left to poll for: a headless turn must end so its round settles.
    assert 'end your turn' in log['retry']['out'] and json.loads(log['after']['out'])['instructions'] == []
    assert 'end your turn' in log['prompt'] and 'Wait for feedback' not in log['prompt']

    taken = [m for m in instructions(wid) if m.get('via')]
    assert [m['via'] for m in taken] == ['turn-prompt', 'inbox', 'inbox', 'report-reply']
    assert all(m['submission'] == 'acknowledged' and m['receipt']['kind'] == 'report-after-delivery' for m in taken)
    for kind in ('message.submitted', 'message.acknowledged'):
        assert {m['id'] for m in taken} <= {e.get('effect') for e in data['events'] if e['kind'] == kind}
    assert kinds(data).count('worker.steered') == 2 and kinds(data).count('decision.forwarded') == 3
    assert data['plans']['P1']['milestones'][0]['actions'][0]['push_backs'] == 0
    assert len(data['workers'][wid]['rounds']) == 1

    # No turn can take anything after the report: the next round carries the correction.
    fox(env, 'steer', 'M1A1', '--text', 'late', code=3)
    paxton(env, 'answer', qid, 'Answer four', '--by', 'owner')
    assert 'decision.held' in kinds(engine.load('pilot')) and len(instructions(wid)) == 5
    fox(env, 'push-back', 'M1A1', '--gap', 'Apply it')
    data = wait(round_done(wid, 2))
    log = turn_log(env, f'{wid}-2')
    assert 'Answer four' in log['prompt'] + log['inbox']['out'] + log['report']['err']
    assert data['plans']['P1']['milestones'][0]['actions'][0]['push_backs'] == 1
    assert engine.undelivered_decisions(data, data['workers'][wid]) == []


def test_steer_reaches_an_interactive_worker_once(local):
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    local.signal(session, 'Stop')
    mid = relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Use blue')['instruction']
    for _ in range(3):
        delivery.tick('pilot')
        local.signal(session, 'Stop')
    delivery.tick('pilot')
    assert sum('Use blue' in text for text in local.messages[session]) == 1
    assert engine.load('pilot')['messages'][mid]['submission'] == 'acknowledged'

    # Typed delivery waits for an idle session; the report cannot get ahead of the instruction.
    local.drafts[session] = True
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Use green')
    local.here.session = session
    result = p.folder / engine.load('pilot')['workers'][wid]['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text('done')
    assert 'Use green' in relay_command(local, 'worker', 'report', '--summary', 'done', code=3).err
    relay_command(local, 'worker', 'report', '--summary', 'done')
    local.drafts.clear()
    local.signal(session, 'Stop')
    delivery.tick('pilot')
    assert not any('Use green' in text for text in local.messages[session])


def interactive_report(local, folder, wid):
    worker = engine.load('pilot')['workers'][wid]
    result = folder / worker['artifact']
    result.parent.mkdir(exist_ok=True)
    result.write_text(f'round {len(worker["rounds"])} of {wid}')
    local.here.session = worker['session']
    relay_command(local, 'worker', 'report', '--summary', f'round {len(worker["rounds"])}')


def test_checkpoint_continues_without_a_push_back(local, monkeypatch):
    monkeypatch.setitem(engine.DEFAULTS, 'push_backs', 1)
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    early = relay_command(local, 'fox', 'continue', 'M1A1', '--checkpoint', '--note', 'phase one')
    assert not early['new_round'] and early['round'] == 1
    for number in (2, 3):
        interactive_report(local, p.folder, wid)
        local.here.session = p.fox
        found = relay_command(local, 'fox', 'continue', 'M1A1', '--checkpoint', '--note', f'phase {number}')
        assert found['new_round'] and found['round'] == number
    data = engine.load('pilot')
    action = data['plans']['P1']['milestones'][0]['actions'][0]
    assert (action['push_backs'], action['allowance']) == (0, 0)
    worker = data['workers'][wid]
    assert [r['round'] for r in worker['rounds']] == [1, 2, 3]
    assert [c['note'] for c in worker['rounds'][0]['checkpoints']] == ['phase one', 'phase 2']
    assert (p.folder / worker['rounds'][0]['artifact']).read_text() == f'round 1 of {wid}'
    assert kinds(data).count('worker.checkpointed') == 3 and 'fox.push-back' not in kinds(data)
    interactive_report(local, p.folder, wid)
    local.here.session = p.fox
    relay_command(local, 'fox', 'signoff', 'M1A1', '--checked', 'checked')
    metrics = relay_command(local, 'metrics')
    assert metrics['push_backs'] == {'gap': 0, 'better': 0} and metrics['first_round_signoffs'] == 1


def test_interactive_replacement_waits_for_the_old_session_to_stop(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work')['worker']
    delivery.tick('pilot')
    interactive_report(local, p.folder, wid)
    old = engine.load('pilot')['workers'][wid]
    stop = ops.stop_session

    def stuck(sid, project=None):
        raise OpsError('the session does not stop')

    monkeypatch.setattr(ops, 'stop_session', stuck)
    local.here.session = p.fox
    new = relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', '--better', 'Start over')['worker']
    launches = len(local.launches)
    for _ in range(3):
        delivery.tick('pilot')
    data = engine.load('pilot')
    assert data['workers'][new]['launch'] == 'replacement-pending' and len(local.launches) == launches
    assert [w['id'] for w in engine.open_workers(data)] == [new]
    local.here.session = p.fox
    assert 'already pending' in relay_command(local, 'fox', 'push-back', 'M1A1', '--fresh', code=3).err
    local.here.session = old['session']
    relay_command(local, 'worker', 'report', '--summary', 'stale', code=3)

    monkeypatch.setattr(ops, 'stop_session', stop)
    local.here.session = p.fox
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Arrived while pending')
    delivery.tick('pilot')
    delivery.tick('pilot')
    data = engine.load('pilot')
    worker = data['workers'][new]
    assert worker['launch'] == 'started' and len(local.launches) == launches + 1
    assert worker['session'] != old['session'] and old['session'] not in local.live
    first = local.messages[worker['session']][0]
    assert f'fresh replacement for {wid}' in first and 'Start over' in first
    assert 'Arrived while pending' not in first


@needs_sandbox
def test_fresh_pushback_preserves_handoff_usage_and_limits(turns, monkeypatch):
    from agentop.plugins.relay import controlled, meter

    env = turns
    monkeypatch.setitem(engine.DEFAULTS, 'push_backs', 2)
    paxton(env, 'append', 'M1', '--title', 'After', '--goal', 'Later', '--accept', 'Evidence', '--after', 'M1A1')
    old = start(env, 'M1A1', 'codex')
    fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'too early', code=3)
    wait(round_done(old, 1))
    qid = fox(env, 'confirm', '--action', 'M1A1', '--question', 'Which format?', '--recommend', 'JSON')['id']
    paxton(env, 'answer', qid, 'Use YAML', '--by', 'owner')
    reviewed = engine.load('pilot')['workers'][old]['rounds'][0]

    # A failed seal changes nothing.
    snapshot = env.folder / reviewed['artifact']
    text = snapshot.read_text()
    snapshot.write_text('tampered')
    before = records()
    assert 'sealed' in fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'Missing proof', code=3).err
    assert records() == before
    snapshot.write_text(text)

    def unavailable(project, rid):
        raise OSError('no processes left')

    launch = controlled.launch
    monkeypatch.setattr(controlled, 'launch', unavailable)
    new = fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'Missing proof')['worker']
    data = engine.load('pilot')
    assert data['workers'][old]['status'] == 'replaced' and data['workers'][new]['launch'] == 'replacement-pending'
    assert data['workers'][new]['rounds'][0]['reservation'] in data['supervised']
    sealed = data['workers'][old]['rounds'][0]['sealed']
    assert sealed['sha256'] == reviewed['sha256'] and sealed['feedback'] == 'Missing proof'
    assert [(d['question'], d['answer_revision']) for d in sealed['decisions']] == [(qid, 1)]
    with pytest.raises(Exception, match='assigned open Worker'):
        engine.report(env.project, data, data['workers'][old]['session'], 'stale')

    tick()
    data = engine.load('pilot')
    assert data['workers'][new]['launch'] == 'denied' and data['workers'][new]['status'] == 'open'
    monkeypatch.setattr(controlled, 'launch', lambda project, rid: None)
    assert fox(env, 'push-back', 'M1A1', '--fresh')['worker'] == new
    tick()
    # A shutdown before any supervisor claimed the turn.
    data = engine.load('pilot')
    stranded = data['supervised'][data['workers'][new]['rounds'][0]['reservation']]
    assert stranded['state'] == 'launching'
    fox(env, 'push-back', 'M1A1', '--fresh', code=3)
    data = engine.load('pilot')
    data['supervised'][stranded['id']]['launching_at'] -= 3600
    engine.save('pilot', data)
    tick()
    monkeypatch.setattr(controlled, 'launch', launch)
    assert fox(env, 'push-back', 'M1A1', '--fresh')['worker'] == new
    data = wait(round_done(new, 1))

    assert len(data['workers']) == 2 and data['supervised'][stranded['id']]['state'] == 'rejected'
    log = turn_log(env, f'{new}-1')
    assert log['resumed'] is None and log['thread'] != turn_log(env, f'{old}-1')['thread']
    for part in (f'fresh replacement for {old}', reviewed['artifact'], reviewed['sha256'], 'Missing proof',
                 'Use YAML', f'report of {old}-1', 'SPEC='):
        assert part in log['prompt'], part
    assert snapshot.read_text() == text and f'evidence of {old}-1' in (env.folder / data['workers'][old]['artifact']).read_text()

    action = data['plans']['P1']['milestones'][0]['actions'][0]
    assert action['push_backs'] == 1 and 'M1A4' not in engine.eligible(data)
    # Usage which arrives late stays with the round that spent it.
    ledger = meter.state(data)
    late = next(r for r in ledger['rows'].values() if r['assignment']['attempt'] == old)
    meter.record(data, tool='codex', scope=late['account_scope'], thread=late['thread'], request='late', at=time.time(),
                 turn=None, effect=None, values=late['tokens'], source='native', assignment=late['assignment'])
    engine.save('pilot', data)
    lineage, = relay_command(env.local, 'status')['lineage']
    assert lineage['attempts'] == [old, new] and lineage['push_backs'] == 1
    assert [(r['attempt'], r['tokens']['noncached']) for r in lineage['rounds']] == [(old, 8), (new, 4)]
    assert lineage['usage']['tokens']['noncached'] == 12

    # The replacement shares the action's allowance with the attempt it replaced.
    third = fox(env, 'push-back', 'M1A1', '--fresh', '--better', 'Tighter')['worker']
    wait(round_done(third, 1))
    before = records()
    assert 'push-backs' in fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'More', code=3).err
    assert records() == before
    assert 'Missing proof' in turn_log(env, f'{third}-1')['prompt']
    fox(env, 'signoff', 'M1A1', '--checked', 'checked')
    data = engine.load('pilot')
    assert 'M1A4' in engine.eligible(data)
    assert [data['workers'][w]['status'] for w in (old, new, third)] == ['replaced', 'replaced', 'accepted']
    metrics = relay_command(env.local, 'metrics')
    assert metrics['signoffs'] == 1 and metrics['first_round_signoffs'] == 0 and metrics['give_ups'] == 0


@needs_sandbox
def test_fresh_replacement_reserves_budget_before_closing_the_reviewed_attempt(turns):
    env = turns
    paxton(env, 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '103', '--reserve', '100')
    wid = start(env, 'M1A1', 'codex')
    wait(lambda d: d['budget_reservations'][d['workers'][wid]['rounds'][0]['reservation']]['state'] == 'settled')
    before = records()
    # Four tokens are spent, so another reservation of 100 cannot be admitted.
    assert 'capacity' in fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'More', code=3).err
    data = engine.load('pilot')
    assert data['workers'][wid]['status'] == 'open' and len(data['workers']) == 1
    assert data['plans'] == json.loads(before)['plans'] and data['workers'] == json.loads(before)['workers']
    paxton(env, 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '1000', '--reserve', '100')
    new = fox(env, 'push-back', 'M1A1', '--fresh', '--gap', 'More')['worker']
    reservation = engine.load('pilot')['workers'][new]['rounds'][0]['reservation']
    data = wait(lambda d: d['budget_reservations'][reservation]['state'] == 'settled')
    assert data['budget_reservations'][reservation]['worker'] == new
    assert data['workers'][new]['rounds'][0]['reported_at']


def checked(qid):
    """Make a question eligible for the timeout answer."""
    data = engine.load('pilot')
    data['questions'][qid].update(score=95, score_revision=1, created_at=time.time() - 7200)
    engine.save('pilot', data)


def append(local, p, title):
    local.here.session = p.paxton
    return relay_command(local, 'paxton', 'append', 'M1', '--title', title, '--goal', 'g', '--accept', 'a')['action']


def confirm(local, p, *args, code=0):
    local.here.session = p.fox
    return relay_command(local, 'fox', 'confirm', '--question', 'Should M1A3 be added? It looks resolved already.',
                         '--recommend', 'yes', *args, code=code)


def tokens(local):
    return relay_command(local, 'status')['revisions']


def question(qid):
    return engine.load('pilot')['questions'][qid]


def test_confirm_detects_stale_revision_and_only_obsoletes_typed_conditions(local):
    p = pilot(local)
    seen = tokens(local)
    assert confirm(local, p)['snapshot'] == {'missing': True}
    missing = 'Q1'
    append(local, p, 'Third')
    before = records()
    # The plan moved between reading status and asking.
    assert 'Stale revision' in confirm(local, p, '--if-revision', seen['plan'], code=3).err
    confirm(local, p, '--action', 'M1A2', '--if-revision', seen['actions']['M1A1'], code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A3])', code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P2, ids=[M1A9])', code=3)
    confirm(local, p, '--obsolete-if', 'M1A9 exists', code=2)
    assert records() == before

    now = tokens(local)
    text_only = confirm(local, p, '--if-revision', now['actions']['M1A1'], '--action', 'M1A1')['id']
    whole = confirm(local, p, '--if-revision', now['plan'], '--owner-only')['id']
    typed = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A4])')['id']
    answered = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A4])')['id']
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', answered, 'no', '--by', 'owner')
    for qid in (typed, whole):
        checked(qid)
    grants = engine.load('pilot').get('grants')

    assert append(local, p, 'Fourth') == 'M1A4'
    delivery.tick('pilot')
    data = engine.load('pilot')
    assert question(typed)['obsolete']['predicate']['ids'] == ['M1A4'] and engine.cancelled(question(typed))
    assert question(typed)['answer'] is None and question(typed)['score'] is None
    assert question(answered)['answer'] == 'no' and not engine.cancelled(question(answered))
    # Wording alone resolves nothing; a moved snapshot only holds the answer back.
    assert not engine.cancelled(question(missing)) and 'stale' not in question(missing)
    assert not engine.cancelled(question(text_only)) and 'stale' not in question(text_only)
    assert question(whole)['stale']['changed'] == [now['plan']] and question(whole)['answer'] is None
    assert question(whole)['owner_only'] and data.get('grants') == grants
    assert kinds(data).count('question.obsolete') == 1 and kinds(data).count('question.stale') == 1
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'answer', typed, 'yes', '--by', 'owner', code=3)

    fresh = confirm(local, p, '--supersedes', whole, '--if-revision', tokens(local)['plan'])
    assert fresh['owner_only'] and 'stale' not in question(fresh['id'])
    assert question(whole)['replaced_by'] == fresh['id']

    # A stale question never goes ahead on the timer or through Paxton.
    held = confirm(local, p, '--if-revision', tokens(local)['eligibility'])['id']
    checked(held)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'pause')
    delivery.tick('pilot')
    assert question(held)['stale'] and question(held)['answer'] is None
    local.here.session = p.paxton
    assert 'stale' in relay_command(local, 'paxton', 'answer', held, 'yes', '--by', 'paxton', code=3).err
    relay_command(local, 'paxton', 'answer', held, 'owner says', '--by', 'owner')
    assert question(held)['answers'][-1]['stale']
    relay_command(local, 'paxton', 'resume')

    # A condition already true at the deadline wins over the timer.
    due = confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A5])')['id']
    data = engine.load('pilot')
    data['questions'][due].update(score=95, score_revision=1, created_at=time.time() - 7200)
    data['plans']['P1']['milestones'][0]['actions'].append(
        {**data['plans']['P1']['milestones'][0]['actions'][-1], 'id': 'M1A5', 'title': 'Fifth'})
    engine.save('pilot', data)
    delivery.tick('pilot')
    assert question(due)['answer'] is None and question(due)['obsolete']


def test_action_ids_reused_by_a_new_plan_do_not_match_old_revisions(local):
    p = pilot(local)
    seen = tokens(local)
    old = confirm(local, p, '--action', 'M1A1', '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A3])')['id']
    local.here.session = p.paxton
    source = local.root / 'next.json'
    source.write_text(json.dumps(document(3)))
    relay_command(local, 'paxton', 'new-plan', str(source), '--approval', 'yes')
    assert engine.cancelled(question(old)) and 'obsolete' not in question(old)
    confirm(local, p, '--if-revision', seen['actions']['M1A1'], '--action', 'M1A1', code=3)
    confirm(local, p, '--obsolete-if', 'actions_exist(plan=P1, ids=[M1A9])', code=3)
    assert tokens(local)['actions']['M1A1'].startswith('action:P2/M1A1:')


def test_questions_recorded_without_snapshots_are_preserved(local):
    p = pilot(local)
    confirm(local, p)
    path = Projects.meta_dir('pilot') / 'relay.json'
    data = json.loads(path.read_text())
    del data['questions']['Q1']['snapshot']
    data['questions']['Q1']['future'] = 'keep'
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    local.here.session = p.paxton
    status = relay_command(local, 'status')
    assert status['revisions']['plan'] and status['instructions'] == [] and status['lineage'] == []
    assert path.read_bytes() == before
    append(local, p, 'Third')
    assert question('Q1')['future'] == 'keep' and 'stale' not in question('Q1')
    assert json.loads(path.read_text())['schema_version'] == 2
    data = json.loads(path.read_text())
    data['questions']['Q1']['obsolete_if'] = 'soon'
    path.write_text(json.dumps(data))
    assert 'obsolete_if' in relay_command(local, 'status', code=3).err
