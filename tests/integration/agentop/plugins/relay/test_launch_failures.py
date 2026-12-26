"""Worker launches which do not start: confirmed or uncertain, the evidence kept, adoption, and one safe relaunch."""

import os
import subprocess
import sys
import threading
import time

import pytest

from agentop import harnesses, procid
from agentop.core import Sessions, StartFailed, StartResult
from agentop.core import records as registry
from agentop.plugins.relay import (
    budget,
    delivery,
    errors,
    launching,
    quota,
    records,
    relay,
    store,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

EVIDENCE = {'stage': 'shell', 'seconds': {'creating': 0.0, 'shell': 90.0}, 'limits': {'shell': 90, 'agent': 30},
            'running': ['pyenv-rehash'], 'slow': [{'name': 'pyenv-rehash', 'seconds': 89.5}],
            'screen': [f'line {n}' for n in range(30)], 'remedies': ['remove ~/.pyenv/shims/.pyenv-shim']}


def fox(local, p, *args, code=0):
    local.here.session = p.fox
    return relay_command(local, 'fox', *args, code=code)


def execute(local, p, *args):
    return fox(local, p, 'execute', 'M1A1', '--brief', 'Work on it', '--tool', 'codex', *args)['worker']


def failing(local, monkeypatch, reason='shell_not_ready', confirmed=True, times=1, evidence=None):
    """The next `times` codex launches fail as the core reports it; later ones start."""
    agent = harnesses.get_agent('codex')
    real = agent.start_session
    left = [times]

    def start(cwd, short_name, params, *, name, on_progress=None):
        if left[0] <= 0:
            return real(cwd, short_name, params, name=name, on_progress=on_progress)
        left[0] -= 1
        raise StartFailed('The shell was not ready within 90s', name, reason=reason, confirmed=confirmed,
                          why='withdrawn' if confirmed else 'the shell took it', evidence=dict(evidence or EVIDENCE))

    monkeypatch.setattr(agent, 'start_session', start)


def worker(wid):
    return store.load('pilot')['workers'][wid]


def assignments(local, session):
    return [text for text in local.messages.get(session, []) if 'You are Worker' in text]


def test_a_confirmed_failure_is_failed_with_its_evidence_and_offers_a_relaunch(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch)
    wid = execute(local, p)
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'failed' and w['brief'] == 'Work on it'
    failure = w['launch_failure']
    assert (failure['reason'], failure['confirmed']) == ('shell_not_ready', True)
    assert failure['evidence']['slow'][0]['name'] == 'pyenv-rehash' and len(failure['evidence']['screen']) == 15
    data = store.load('pilot')
    told = [m['text'] for m in data['messages'].values() if m['target'] == 'fox' and wid in m['text']]
    assert any('did not start' in t and 'agentop relay fox relaunch M1A1' in t and 'pyenv-shim' in t for t in told)
    assert not any('uncertain' in t for t in told)
    assert ('worker.launch-failed', 'shell_not_ready', True) in [
        (e['kind'], e.get('reason'), e.get('confirmed')) for e in data['events']]
    # No assignment reached a session which never ran an agent.
    assert assignments(local, w['session']) == []
    shown = relay_command(local, 'status', '--project', 'pilot')['launch_failures'][wid]
    assert shown['certain'] and shown['retry'] == 'agentop relay fox relaunch M1A1' and shown['stage'] == 'shell'
    assert shown['running'] == ['pyenv-rehash'] and shown['remedies']


def test_relaunch_reuses_the_attempt_brief_and_lineage_and_costs_no_push_back(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch)
    wid = execute(local, p)
    delivery.tick('pilot')
    before = worker(wid)
    result = fox(local, p, 'relaunch', 'M1A1')
    assert result['worker'] == wid and result['launch'] == 'queued' and result['attempt'] == 2
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'started' and w['session'] == before['session'] and w['brief'] == before['brief']
    assert w['launch_attempts'][0]['failure']['reason'] == 'shell_not_ready' and 'launch_failure' not in w
    assert len(assignments(local, w['session'])) == 1
    data = store.load('pilot')
    assert records.actions(records.plan(data))['M1A1']['push_backs'] == 0
    assert [w for w in data['workers'].values() if w.get('action') == 'M1A1'] == [w]
    fox(local, p, 'relaunch', 'M1A1', code=3)


def test_relaunch_keeps_the_worktree(local, monkeypatch):
    tools = local.root / 'git-bin'
    tools.mkdir()
    (tools / 'git').symlink_to('/usr/bin/git')
    monkeypatch.setenv('PATH', f'{local.root / "bin"}:{tools}')
    p = pilot(local)
    repo = p.folder / 'code' / 'repo'
    repo.mkdir(parents=True)
    for command in (['init', '-q', '-b', 'main'],
                    ['-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '--allow-empty', '-m', 'base']):
        subprocess.run(['git', *command], cwd=repo, check=True)
    failing(local, monkeypatch, reason='tool_missing')
    wid = execute(local, p, '--worktree', 'code/repo')
    delivery.tick('pilot')
    tree = store.load('pilot')['worktrees'][wid]
    assert worker(wid)['launch'] == 'failed' and tree['state'] == 'ready'
    fox(local, p, 'relaunch', 'M1A1')
    delivery.tick('pilot')
    data = store.load('pilot')
    assert data['workers'][wid]['launch'] == 'started' and data['worktrees'][wid] == tree
    assert local.launches[-1].cwd == tree['path']


def test_relaunch_respects_pause_close_and_budgets(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch)
    wid = execute(local, p)
    delivery.tick('pilot')
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'pause')
    assert 'paused' in fox(local, p, 'relaunch', 'M1A1', code=3).err
    relay_command(local, 'paxton', 'resume')

    def denied(data, w):
        raise budget.AdmissionDenied('P1', 'M1A1', 'P1 is exhausted')

    with monkeypatch.context() as patch:
        patch.setattr(budget, 'admit', denied)
        assert 'exhausted' in fox(local, p, 'relaunch', 'M1A1', code=3).err
    assert worker(wid)['launch'] == 'failed'
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'close', '--reason', 'Done for now')
    assert 'close' in fox(local, p, 'relaunch', 'M1A1', code=3).err
    assert worker(wid)['launch'] == 'failed'


def test_relaunch_refuses_while_the_earlier_launch_could_still_start(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch, reason='agent_not_seen', confirmed=False)
    wid = execute(local, p)
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'uncertain'
    told = [m['text'] for m in store.load('pilot')['messages'].values() if m['target'] == 'fox' and wid in m['text']]
    assert any('uncertain' in t and 'refuses' in t for t in told)
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: True)
    monkeypatch.setattr(Sessions, 'withdraw_start', lambda sid: False)
    # Its tmux session is still there, with no agent in it.
    local.live[w['session']] = 0
    assert 'took the earlier launch' in fox(local, p, 'relaunch', 'M1A1', code=3).err
    # Once nothing of it is pending or running, the relaunch goes ahead and ends its tmux session.
    killed = []
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: False)
    monkeypatch.setattr(Sessions, 'pane_busy', lambda sid: True)
    assert 'still runs' in fox(local, p, 'relaunch', 'M1A1', code=3).err
    monkeypatch.setattr(Sessions, 'pane_busy', lambda sid: False)
    monkeypatch.setattr(relay.Session, 'kill', lambda name: killed.append(name) or local.live.pop(name, None))
    assert fox(local, p, 'relaunch', 'M1A1')['launch'] == 'queued'
    assert killed == [w['session']]


def test_a_pending_launch_is_withdrawn_so_a_relaunch_is_safe(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch, reason='interrupted', confirmed=False)
    wid = execute(local, p)
    delivery.tick('pilot')
    withdrawn, killed = [], []
    local.live[worker(wid)['session']] = 0
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: True)
    monkeypatch.setattr(Sessions, 'withdraw_start', lambda sid: withdrawn.append(sid) or True)
    # The shell is still in its startup files, but it can no longer take the launch.
    monkeypatch.setattr(Sessions, 'pane_busy', lambda sid: True)
    monkeypatch.setattr(relay.Session, 'kill', lambda name: killed.append(name) or local.live.pop(name, None))
    assert fox(local, p, 'relaunch', 'M1A1')['launch'] == 'queued'
    assert withdrawn == killed == [worker(wid)['session']]


def test_an_uncertain_launch_whose_tool_appears_is_adopted_not_duplicated(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch, reason='agent_not_seen', confirmed=False)
    wid = execute(local, p)
    delivery.tick('pilot')
    session = worker(wid)['session']
    assert worker(wid)['launch'] == 'uncertain'
    launched = len(local.launches)

    def appears(sid):
        registry.upsert_session(sid, {'status': 'running', 'agent_pid': 4242, 'agent_started': 2.0})
        local.conversations[sid] = 'late-conversation'
        return Sessions.get(sid)

    monkeypatch.setattr(Sessions, 'adopt', appears)
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'started' and w['launch_identity'] == {'pid': 4242, 'started_at': 2.0}
    assert w['launch_adopted']['failure']['reason'] == 'agent_not_seen'
    assert len(local.launches) == launched and len(assignments(local, session)) == 1
    assert 'worker.launch-adopted' in [e['kind'] for e in store.load('pilot')['events']]


def test_a_relaunch_of_a_tool_that_appeared_adopts_it(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch, reason='agent_not_seen', confirmed=False)
    wid = execute(local, p)
    delivery.tick('pilot')
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    delivery.tick('pilot')

    def appears(sid):
        registry.upsert_session(sid, {'status': 'running', 'agent_pid': 77, 'agent_started': 3.0})
        return Sessions.get(sid)

    monkeypatch.setattr(Sessions, 'adopt', appears)
    local.live[worker(wid)['session']] = 0
    local.conversations[worker(wid)['session']] = 'late'
    result = fox(local, p, 'relaunch', 'M1A1')
    assert result['adopted'] and worker(wid)['launch'] == 'started'


def test_two_simultaneous_relaunches_start_one_launch(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch)
    wid = execute(local, p)
    delivery.tick('pilot')
    project = relay.Projects.find('pilot')
    gate, results = threading.Barrier(2), []

    def retry():
        gate.wait()
        try:
            with store.locked('pilot'):
                data = store.load('pilot')
                results.append(launching.retry(project, data, 'M1A1'))
                store.save('pilot', data)
        except errors.Conflict as exc:
            results.append(str(exc))

    threads = [threading.Thread(target=retry) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(type(r).__name__ for r in results) == ['dict', 'str']
    assert 'already launching' in next(r for r in results if isinstance(r, str))
    launched = len(local.launches)
    delivery.tick('pilot')
    delivery.tick('pilot')
    assert worker(wid)['launch'] == 'started' and len(local.launches) == launched + 1


def test_the_launch_runs_without_the_state_lock_after_its_claim_is_saved(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('codex')
    real, seen = agent.start_session, []

    def start(cwd, short_name, params, *, name, on_progress=None):
        with store.locked('pilot', wait=False):
            claim = store.load('pilot')['workers'][short_name]
            seen.append((claim['launch'], claim['launch_claim']['pid']))
        # A second starter in the meantime begins nothing.
        delivery.tick('pilot')
        return real(cwd, short_name, params, name=name, on_progress=on_progress)

    monkeypatch.setattr(agent, 'start_session', start)
    wid = execute(local, p)
    delivery.tick('pilot')
    assert seen == [('starting', os.getpid())]
    assert worker(wid)['launch'] == 'started' and 'launch_claim' not in worker(wid)
    assert sum(launch.name == worker(wid)['session'] for launch in local.launches) == 1


def dead_claim():
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    child.wait()
    return {'pid': child.pid, 'started': 1.0, 'at': time.time(), 'token': 'gone'}


@pytest.mark.parametrize(('record', 'launch', 'reason', 'confirmed'), [
    (None, 'failed', 'interrupted', True),
    ({'status': 'failed', 'failure': {'reason': 'tool_missing', 'confirmed': True, 'why': 'w', 'message': 'm',
                                      'evidence': {}}}, 'failed', 'tool_missing', True),
    ({'status': 'failed', 'failure': {'reason': 'interrupted', 'confirmed': False, 'why': 'w', 'message': 'm',
                                      'evidence': {}}}, 'uncertain', 'interrupted', False),
    ({'status': 'running', 'agent_pid': 9, 'agent_started': 5.0}, 'started', None, None),
])
def test_a_launch_whose_starter_died_is_settled_from_its_session(local, monkeypatch, record, launch, reason, confirmed):
    p = pilot(local)
    wid = execute(local, p)
    data = store.load('pilot')
    data['workers'][wid].update(launch='starting', launch_claim=dead_claim())
    store.save('pilot', data)
    monkeypatch.setattr(Sessions, 'settle_start', lambda sid: None if record is None else {**record, 'project': 'pilot'})
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: False)
    monkeypatch.setattr(Sessions, 'get', lambda sid: type('S', (), {'project': 'pilot', 'tool': 'codex', 'pid': 9,
                                                                     'started_at': 5.0})())
    with store.locked('pilot'):
        data = store.load('pilot')
        launching.recover_launch(relay.Projects.find('pilot'), data, data['workers'][wid])
        store.save('pilot', data)
    w = worker(wid)
    assert w['launch'] == launch and 'launch_claim' not in w
    if reason:
        assert (w['launch_failure']['reason'], w['launch_failure']['confirmed']) == (reason, confirmed)
    else:
        assert w['launch_identity'] == {'pid': 9, 'started_at': 5.0}


def test_a_live_claimer_is_left_to_finish(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    data = store.load('pilot')
    w = data['workers'][wid]
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        w.update(launch='starting', launch_claim={'pid': child.pid, 'started': procid.started_of(child.pid),
                                                  'at': time.time(), 'token': 'elsewhere'})
        store.save('pilot', data)
        launched = len(local.launches)
        delivery.tick('pilot')
        assert worker(wid)['launch'] == 'starting' and len(local.launches) == launched
    finally:
        child.kill()
        child.wait()


def test_older_uncertain_records_still_read_and_relaunch(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    data = store.load('pilot')
    w = data['workers'][wid]
    # As a release before this one saved it.
    w.update(launch='uncertain', error='claude did not start within 30s')
    store.save('pilot', data)
    shown = relay_command(local, 'status', '--project', 'pilot')['launch_failures'][wid]
    assert shown == {'launch': 'uncertain', 'certain': False, 'reason': 'unknown',
                     'message': 'claude did not start within 30s',
                     'why': 'Recorded without evidence. A relaunch checks the session first.',
                     'retry': 'agentop relay fox relaunch M1A1'}
    assert quota.history(store.load('pilot'), ['codex'], time.time())['codex']['failed'] == 1
    assert fox(local, p, 'relaunch', 'M1A1')['launch'] == 'queued'
    delivery.tick('pilot')
    assert worker(wid)['launch'] == 'started'


def test_older_starting_records_without_a_claim_are_recovered(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    data = store.load('pilot')
    data['workers'][wid]['launch'] = 'starting'
    store.save('pilot', data)
    monkeypatch.setattr(launching, 'claim_launch', lambda *a: pytest.fail('a starting launch is not claimed again'))
    delivery.tick('pilot')
    w = worker(wid)
    assert w['launch'] == 'failed' and w['launch_failure']['reason'] == 'interrupted'


@pytest.mark.parametrize(('reason', 'counted'), [('tool_missing', 1), ('agent_exited', 1), ('shell_not_ready', 0),
                                                  ('interrupted', 0)])
def test_quota_history_counts_only_failures_of_the_tool(local, monkeypatch, reason, counted):
    p = pilot(local)
    failing(local, monkeypatch, reason=reason)
    execute(local, p)
    delivery.tick('pilot')
    assert quota.history(store.load('pilot'), ['codex'], time.time())['codex']['failed'] == counted


def test_a_replacement_which_did_not_start_relaunches_through_push_back_and_relaunch(local, monkeypatch):
    p = pilot(local)
    wid = execute(local, p)
    delivery.tick('pilot')
    session = worker(wid)['session']
    result = p.folder / worker(wid)['artifact']
    result.parent.mkdir(exist_ok=True, parents=True)
    result.write_text('done')
    local.here.session = session
    relay_command(local, 'worker', 'report', '--summary', 'done')
    failing(local, monkeypatch)
    new = fox(local, p, 'push-back', 'M1A1', '--better', 'Again', '--fresh')['worker']
    delivery.tick('pilot')
    delivery.tick('pilot')
    assert worker(new)['launch'] == 'failed'
    assert fox(local, p, 'relaunch', 'M1A1')['replacement'] == 'pending'
    for _ in range(3):
        delivery.tick('pilot')
    assert worker(new)['launch'] == 'started'
    assert records.actions(records.plan(store.load('pilot')))['M1A1']['push_backs'] == 1


def test_a_start_result_without_stages_still_records(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('codex')
    monkeypatch.setattr(agent, 'start_session', lambda cwd, short, params, *, name, on_progress=None: (
        local.live.__setitem__(name, 0), local.conversations.__setitem__(name, 'x'), StartResult(name, 5, 1.0))[-1])
    wid = execute(local, p)
    delivery.tick('pilot')
    assert worker(wid)['launch'] == 'started'


def test_giving_up_after_a_failed_launch_closes_its_kept_session(local, monkeypatch):
    p = pilot(local)
    failing(local, monkeypatch, reason='tool_missing')
    wid = execute(local, p)
    delivery.tick('pilot')
    session = worker(wid)['session']
    killed = []
    # Its tmux session is kept, with no agent in it.
    monkeypatch.setattr(relay.Session, 'list_all', lambda: {**local.live, **({} if killed else {session: 0})})
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    monkeypatch.setattr(relay.Session, 'kill', killed.append)
    fox(local, p, 'give-up', 'M1A1', '--learned', 'The tool is not installed here')
    delivery.tick('pilot')
    assert worker(wid)['stopped'] and killed == [session]


def test_a_failed_pass_lets_go_only_of_launches_it_claimed(local, monkeypatch):
    p = pilot(local)
    agent = harnesses.get_agent('codex')
    real, seen = agent.start_session, []

    def start(cwd, short_name, params, *, name, on_progress=None):
        # An overlapping pass in this process fails before it claims anything.
        with monkeypatch.context() as m:
            m.setattr(delivery, 'reconcile_records', lambda *a: (_ for _ in ()).throw(RuntimeError('another pass')))
            with pytest.raises(RuntimeError):
                delivery.tick('pilot')
        assert launching.claimer_alive(store.load('pilot')['workers'][short_name])
        delivery.tick('pilot')
        seen.append(worker(short_name)['launch'])
        return real(cwd, short_name, params, name=name, on_progress=on_progress)

    monkeypatch.setattr(agent, 'start_session', start)
    wid = execute(local, p)
    delivery.tick('pilot')
    assert seen == ['starting'] and worker(wid)['launch'] == 'started'
    assert not launching._LAUNCHING
