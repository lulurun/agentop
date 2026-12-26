"""Every command which retries a launch gives the same answer in each outcome, and none starts a second agent."""

import pytest

from agentop.core import Sessions
from agentop.core import records as registry
from agentop.plugins.relay import delivery, records, relay, store
from tests.integration.agentop.plugins.relay.test_launch_failures import (
    assignments,
    execute,
    failing,
    fox,
    worker,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

RELAUNCH = ('relaunch', 'M1A1')
FRESH = ('push-back', 'M1A1', '--fresh')


def recover(wid):
    return ('recover', wid)


def answer(local, p, command, wid):
    result = fox(local, p, *(command(wid) if callable(command) else command))
    return {key: value for key, value in result.items() if key != 'status'}


def launched(local, wid):
    return sum(launch.name == worker(wid)['session'] for launch in local.launches)


def events(kind, wid):
    return [e for e in store.load('pilot')['events'] if e['kind'] == kind and e.get('worker') == wid]


def uncertain(local, monkeypatch, p):
    """An open attempt whose tool was not seen; its tmux session is there and no pass has seen its tool yet."""
    failing(local, monkeypatch, reason='agent_not_seen', confirmed=False)
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    wid = execute(local, p)
    delivery.tick('pilot')
    assert worker(wid)['launch'] == 'uncertain'
    kept(local, monkeypatch, wid)
    return wid


def kept(local, monkeypatch, wid):
    """The tmux session of `wid` is there, with no agent in it."""
    session = worker(wid)['session']
    monkeypatch.setattr(relay.Session, 'list_all', lambda: {**local.live, session: 0})


def unstarted_replacement(local, monkeypatch, p, **how):
    """A fresh replacement whose own launch failed."""
    old = execute(local, p)
    delivery.tick('pilot')
    result = p.folder / worker(old)['artifact']
    result.parent.mkdir(exist_ok=True, parents=True)
    result.write_text('done')
    local.here.session = worker(old)['session']
    relay_command(local, 'worker', 'report', '--summary', 'done')
    failing(local, monkeypatch, **how)
    new = fox(local, p, 'push-back', 'M1A1', '--better', 'Again', '--fresh')['worker']
    for _ in range(2):
        delivery.tick('pilot')
    assert worker(new)['launch'] in ('failed', 'uncertain')
    return old, new


def appears(local, monkeypatch, tool='codex'):
    """From now on the tool of the uncertain launch is seen in its session."""
    def adopt(sid):
        registry.upsert_session(sid, {'status': 'running', 'agent_pid': 77, 'agent_started': 3.0, 'tool': tool})
        local.conversations[sid] = 'late'
        return Sessions.get(sid)

    monkeypatch.setattr(Sessions, 'adopt', adopt)


@pytest.mark.parametrize('command', [RELAUNCH, recover])
def test_a_launch_which_failed_for_certain_is_queued_again(local, monkeypatch, command):
    p = pilot(local)
    failing(local, monkeypatch)
    wid = execute(local, p)
    delivery.tick('pilot')
    assert answer(local, p, command, wid) == {'worker': wid, 'action': 'M1A1', 'launch': 'queued', 'attempt': 2}
    for _ in range(2):
        delivery.tick('pilot')
    assert worker(wid)['launch'] == 'started' and launched(local, wid) == 1


@pytest.mark.parametrize('command', [RELAUNCH, recover])
def test_a_retry_of_a_launch_whose_tool_appeared_adopts_it_and_starts_no_second(local, monkeypatch, command):
    p = pilot(local)
    wid = uncertain(local, monkeypatch, p)
    appears(local, monkeypatch)
    assert answer(local, p, command, wid) == {'worker': wid, 'action': 'M1A1', 'launch': 'started', 'adopted': True}
    w = worker(wid)
    assert w['launch'] == 'started' and w['launch_identity'] == {'pid': 77, 'started_at': 3.0}
    assert w['launch_adopted']['failure']['reason'] == 'agent_not_seen' and 'launch_attempts' not in w
    for _ in range(2):
        delivery.tick('pilot')
    assert launched(local, wid) == 0 and len(events('worker.launch-adopted', wid)) == 1
    assert len(assignments(local, w['session'])) == 1
    fox(local, p, *RELAUNCH, code=3)


@pytest.mark.parametrize('command', [RELAUNCH, recover])
@pytest.mark.parametrize(('found', 'said'), [
    ('taken', 'took the earlier launch, so its tool may still appear'),
    ('busy', 'Something still runs in'),
    ('other tool', 'runs something else; inspect it'),
])
def test_a_retry_is_refused_while_the_earlier_launch_could_still_run(local, monkeypatch, command, found, said):
    p = pilot(local)
    wid = uncertain(local, monkeypatch, p)
    monkeypatch.setattr(Sessions, 'start_pending', lambda sid: found == 'taken')
    monkeypatch.setattr(Sessions, 'withdraw_start', lambda sid: False)
    monkeypatch.setattr(Sessions, 'pane_busy', lambda sid: found == 'busy')
    monkeypatch.setattr(relay.Session, 'kill', lambda name: pytest.fail('its session is kept'))
    if found == 'other tool':
        appears(local, monkeypatch, tool='claude')
    before = worker(wid)
    assert said in fox(local, p, *(command(wid) if callable(command) else command), code=3).err
    assert worker(wid) == before and launched(local, wid) == 0


@pytest.mark.parametrize('command', [RELAUNCH, FRESH, recover])
def test_a_replacement_which_did_not_start_is_pending_again(local, monkeypatch, command):
    p = pilot(local)
    old, new = unstarted_replacement(local, monkeypatch, p)
    assert answer(local, p, command, new) == {'worker': new, 'replaces': old, 'round': 1, 'replacement': 'pending'}
    assert worker(new)['launch'] == 'replacement-pending'
    for _ in range(2):
        delivery.tick('pilot')
    assert worker(new)['launch'] == 'started' and launched(local, new) == 1
    assert len(assignments(local, worker(new)['session'])) == 1
    assert records.actions(records.plan(store.load('pilot')))['M1A1']['push_backs'] == 1


@pytest.mark.parametrize('command', [RELAUNCH, FRESH, recover])
def test_a_replacement_whose_tool_appeared_is_adopted(local, monkeypatch, command):
    p = pilot(local)
    monkeypatch.setattr(Sessions, 'adopt', lambda sid: None)
    _, new = unstarted_replacement(local, monkeypatch, p, reason='agent_not_seen', confirmed=False)
    kept(local, monkeypatch, new)
    appears(local, monkeypatch)
    assert answer(local, p, command, new) == {'worker': new, 'action': 'M1A1', 'launch': 'started', 'adopted': True}
    delivery.tick('pilot')
    assert worker(new)['launch'] == 'started' and launched(local, new) == 0


def test_a_replacement_starts_in_the_pass_which_confirms_its_predecessor_stopped(local, monkeypatch):
    p = pilot(local)
    old = execute(local, p)
    delivery.tick('pilot')
    result = p.folder / worker(old)['artifact']
    result.parent.mkdir(exist_ok=True, parents=True)
    result.write_text('done')
    local.here.session = worker(old)['session']
    relay_command(local, 'worker', 'report', '--summary', 'done')
    new = fox(local, p, 'push-back', 'M1A1', '--better', 'Again', '--fresh')['worker']
    assert not worker(old).get('stopped') and worker(new)['launch'] == 'replacement-pending'
    passes, reconcile = [], delivery.reconcile_records

    def one_pass(*args):
        data, launches = reconcile(*args)
        passes.append((data['workers'][old].get('stopped'), [plan['worker'] for plan in launches]))
        return data, launches
    monkeypatch.setattr(delivery, 'reconcile_records', one_pass)
    delivery.tick('pilot')
    assert passes[0] == (True, [new])
    assert worker(new)['launch'] == 'started' and launched(local, new) == 1
