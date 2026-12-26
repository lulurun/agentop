"""Recovery of Workers with fake sessions: what is automatic, what waits, what asks, and one writer throughout."""

import json
import threading
import time
import traceback
from types import SimpleNamespace

import pytest

from agentop import harnesses, procid
from agentop.core import Projects, ScreenReading
from agentop.core import records as registry
from agentop.core import tmux as core_tmux
from agentop.core.status import health as status_health
from agentop.core.status import observe
from agentop.plugins.relay import (
    control,
    delivery,
    discovery,
    engine,
    errors,
    launching,
    meter,
    migration,
    proving,
    records,
    recovery,
    relay,
    remains,
    status,
    store,
)
from agentop.plugins.relay import recovery_policy as policy
from agentop.plugins.relay.cli import project_status
from tests.integration.agentop.plugins.relay.test_health import SCREENS, world
from tests.integration.agentop.plugins.relay.test_launch_ends import close, replace_plan
from tests.integration.agentop.plugins.relay.test_launch_failures import failing
from tests.support.relay import local, relay_command

__all__ = ['local', 'world']


@pytest.fixture
def r(world, monkeypatch):
    """The world of test_health, with what is left of each Worker's processes as the test says."""
    clock = SimpleNamespace(time=lambda: world.now, strftime=time.strftime, localtime=time.localtime, sleep=lambda s: None,
                            monotonic=time.monotonic)
    monkeypatch.setattr(recovery, 'time', clock)
    monkeypatch.setattr(proving, 'time', clock)
    world.left, world.reads = remains.Found(), []

    def standing(claim):
        if claim.pid is None:
            return procid.Standing.UNVERIFIABLE
        found = next((sid for sid, rec in registry.load(closed=True)['sessions'].items() if rec.get('agent_pid') == claim.pid), None)
        gone = found in world.ended or found not in world.local.live
        return procid.Standing.GONE if gone else procid.Standing.VERIFIED
    monkeypatch.setattr(proving, 'procid', SimpleNamespace(Claim=procid.Claim, Standing=procid.Standing, standing=standing,
                                                           started_of=lambda pid: None))
    monkeypatch.setattr(observe, 'standing', standing)
    monkeypatch.setattr(remains, 'find', lambda mark, **_: world.left)

    # The fake tools report codex 95 and claude 15 percent used.
    real = recovery.quota.gather
    world.gather = lambda *a, **k: world.reads.append(a) or real(*a, **k)
    ask = core_tmux.run

    def run(*args, **more):
        if args[0] == 'has-session':
            return SimpleNamespace(returncode=int(args[2].strip('=:') not in world.local.live), stdout='', stderr='')
        return ask(*args, **more)
    monkeypatch.setattr(core_tmux, 'run', run)
    monkeypatch.setattr(status_health, 'reset_time', lambda text, at: float(text))
    monkeypatch.setattr(status_health, 'reset_words', lambda text: text)
    monkeypatch.setattr(recovery.quota, 'gather', lambda *a, **k: world.gather(*a, **k))
    world.data = lambda: store.load('pilot')
    world.w = lambda wid='W1': world.data()['workers'][wid]
    world.events = lambda kind: [e for e in world.data()['events'] if e['kind'] == kind]
    world.said = lambda text: [m['text'] for m in world.data()['messages'].values() if m['target'] == 'fox' and text in m['text']]

    def fox(*args, code=0):
        world.local.here.session = world.p.fox
        try:
            return relay_command(world.local, 'fox', *args, code=code)
        finally:
            world.local.here.session = None
    world.fox = fox

    def paxton(*args):
        world.local.here.session = world.p.paxton
        try:
            return relay_command(world.local, 'paxton', *args)
        finally:
            world.local.here.session = None
    world.paxton = paxton

    def edit(change):
        with store.locked('pilot'):
            data = store.load('pilot')
            change(data)
            store.save('pilot', data)
    world.edit = edit

    def limit(until):
        """Its usage limit is reached, and it says when that ends."""
        world.screens[world.worker] = ScreenReading(limit='banner', input=True, wording="You've hit your usage limit",
                                                    resets=until and str(until))
        world.printed[world.worker] = world.now + 1
    world.limit = limit

    def die():
        world.state(world.worker, 'disconnected')
    world.die = die
    return world


@pytest.fixture(params=['schema 2', 'schema 3'])
def stored(r, request):
    """The same, on each way state is stored."""
    if request.param == 'schema 3':
        migration.migrate(Projects.find('pilot'), apply=True)
    return r


def writers(r):
    """Sessions of the action's Workers whose agent lives."""
    return [w['session'] for w in r.data()['workers'].values() if w.get('action') == 'M1A1'
            and w['session'] in r.local.live and w['session'] not in r.ended]


# ---------------------------------------------------------------------- an agent which ended


def test_an_agent_proven_gone_is_replaced_once_with_its_brief_history_and_usage(stored):
    r = stored
    r.fox('steer', 'M1A1', '--text', 'Mind the gap')
    r.service()
    pushes = records.actions(records.plan(r.data()))['M1A1']['push_backs']
    r.edit(lambda data: data['workers']['W1'].update(marker='kept'))
    r.die()
    r.service(passes=3)
    pending = r.w()['recovery']
    assert (pending['cause'], pending['state'], pending['because']) == ('agent_ended', 'waiting', 'spacing')
    assert project_status(Projects.find('pilot'))['recovery']['pending']['W1']['cause'] == 'agent_ended'
    assert 'recovery waiting' in r.local.run('relay', 'status', '--project', 'pilot', '--text').out
    assert len(r.data()['workers']) == 1
    r.service(passes=8)
    old, new = r.w(), r.w('W2')
    assert (old['status'], old['stopped'], old['replaced_by'], old['marker']) == ('replaced', True, 'W2', 'kept')
    assert (new['replaces'], new['generation'], new['brief'], new['launch']) == ('W1', 2, old['brief'], 'started')
    text = '\n'.join(r.local.messages[new['session']])
    for part in ('take over from W1', 'Mind the gap', 'Do it', old['artifact'].rpartition('/')[0], 'do not reset, clean or stash'):
        assert part in text
    assert records.actions(records.plan(r.data()))['M1A1']['push_backs'] == pushes
    assert len(writers(r)) == 1 and len(r.said('was replaced by W2')) == 1
    (event,) = r.events('worker.recovered')
    assert event['cause'] == 'agent_ended' and event['evidence'] and event['proof']['proven'] and event['at']
    scopes = {a.get('attempt') for a in meter.report(r.data()).get('attempts', [])} or None
    assert scopes is None or 'W1' in scopes


@pytest.mark.parametrize('left', [
    remains.Found(ours=[{'pid': 70, 'name': 'make', 'started': 5, 'why': 'it was started from its terminal'}]),
    remains.Found(unsure=[{'pid': 71, 'name': 'node', 'started': 6, 'why': 'it hides its environment'}]),
    remains.Found(blind='no record')], ids=['ours', 'unsure', 'blind'])
def test_what_it_may_have_left_running_stops_the_replacement_and_is_told_once(r, left):
    r.left = left
    r.die()
    r.service(passes=30)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['because'] == 'unproven'
    (told,) = r.said('does not recover W1')
    assert 'fox inspect W1' in told and 'fox recover W1' in told
    assert len(r.events('worker.recovery-held')) == 1
    # Once it has ended, it goes on by itself.
    r.left = remains.Found()
    r.service(passes=12)
    assert r.w()['replaced_by'] == 'W2' and len(writers(r)) == 1


def test_a_report_before_the_failure_is_judged_not_replaced(r):
    r.local.here.session = r.worker
    artifact = r.p.folder / r.w()['artifact']
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text('Result')
    relay_command(r.local, 'worker', 'report', '--summary', 'Done')
    r.local.here.session = None
    r.die()
    r.service(passes=20)
    assert len(r.data()['workers']) == 1 and 'recovery' not in r.w()


def test_a_session_someone_closed_is_not_brought_back(r):
    registry.upsert_session(r.worker, {'stop_asked': r.now})
    r.die()
    r.service(passes=30)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['because'] == 'closed'
    assert len(r.said('someone closed its session')) == 1
    assert r.fox('recover', 'W1')['replaces'] == 'W1'


@pytest.mark.parametrize('state', ['waiting_permission', 'possibly_stalled', 'unknown', 'active'])
def test_silence_and_doubt_never_replace(r, state):
    r.state(r.worker, state)
    launches = len(r.local.launches)
    r.service(passes=40)
    assert len(r.data()['workers']) == 1 and 'recovery' not in r.w()
    assert len(r.local.launches) == launches and not r.local.stops
    if state == 'waiting_permission':
        assert 'fox stop-worker W1' in r.told()[0]['text'] and 'fox inspect W1' in r.told()[0]['text']


def test_a_state_unknown_for_long_is_told_once_with_the_commands(r):
    r.mute = True
    r.service(seconds=60, passes=60)
    (told,) = r.said('cannot tell whether W1 goes on')
    assert 'fox inspect W1' in told and len(r.data()['workers']) == 1
    r.mute = False
    r.service(passes=3)
    assert 'unknown_notice' not in r.w()


def test_automatic_recoveries_of_an_action_are_bounded_and_spaced_across_restarts(r):
    started = []
    for number in range(1, 4):
        wid = f'W{number}'
        r.worker = r.w(wid)['session']
        r.die()
        r.found = discovery.Discovery()
        died = r.now
        for _ in range(30):
            r.service(passes=3)
            r.found = discovery.Discovery()
            if f'W{number + 1}' in r.data()['workers']:
                started.append(r.now - died)
                break
        r.service(passes=3)
        r.local.signal(r.w(max(r.data()['workers']))['session'], 'Stop')
        r.service(passes=3)
    assert len(r.data()['workers']) == 3
    assert started[0] >= 60 and started[1] >= 300
    held = r.w('W3')['recovery']
    assert (held['state'], held['because']) == ('refused', 'exhausted') and len(r.said('does not recover W3')) == 1
    # A person may still have it replaced, which is not counted.
    assert r.fox('recover', 'W3')['worker'] == 'W4'
    assert policy.used(r.data(), r.w('W4')) == 2


# ---------------------------------------------------------------------- controls


def test_pause_holds_a_recovery_and_resume_lets_it_go_on(r):
    r.die()
    r.service(passes=3)
    r.paxton('pause')
    r.service(passes=20)
    assert r.w()['recovery']['because'] == 'paused' and len(r.data()['workers']) == 1
    r.paxton('resume')
    r.service(passes=12)
    assert r.w()['replaced_by'] == 'W2'


def test_a_paused_plan_holds_a_replacement_already_recorded(r):
    r.die()
    for _ in range(20):
        r.service(passes=1)
        if 'W2' in r.data()['workers'] and r.w('W2')['launch'] != 'started':
            break
    else:
        pytest.skip('it launched in the pass which recorded it')
    r.paxton('pause')
    r.service(passes=5)
    assert r.w('W2')['launch'] in ('queued', 'replacement-pending') and not writers(r)
    r.paxton('resume')
    r.service(passes=5)
    assert r.w('W2')['launch'] == 'started'


def test_an_open_question_holds_it_and_its_answer_lets_it_go_on(r):
    qid = r.fox('confirm', '--action', 'M1A1', '--question', 'Which way?', '--recommend', 'Left')['id']
    r.die()
    r.service(passes=20)
    assert r.w()['recovery']['because'] == 'question' and 'replaced_by' not in r.w()
    r.paxton('answer', qid, 'Left', '--by', 'owner')
    r.service(passes=6)
    assert r.w()['status'] == 'replaced' and len(writers(r)) == 1


def test_giving_up_withdraws_it(r):
    r.die()
    r.service(passes=3)
    r.fox('give-up', 'M1A1', '--learned', 'Not worth it')
    r.service(passes=20)
    assert len(r.data()['workers']) == 1 and r.w()['status'] != 'open'


@pytest.mark.parametrize('end', [close, replace_plan])
@pytest.mark.parametrize('recorded', [False, True], ids=['waiting', 'replacement recorded'])
def test_close_and_a_new_plan_withdraw_it(r, end, recorded):
    r.die()
    r.service(passes=3)
    if recorded:
        r.fox('recover', 'W1')
    launches = len(r.local.launches)
    end(r.local, r.p)
    r.local.here.session = None
    r.service(passes=20)
    assert len(r.local.launches) == launches and not writers(r)
    assert len(r.data()['workers']) == 1 + recorded
    assert len(r.said('Its launch is withdrawn' if recorded else 'does not recover W1')) <= 1


def test_giving_up_a_recorded_replacement_leaves_no_writer_and_the_next_waits_for_the_first(r):
    r.die()
    r.service(passes=3)
    r.fox('recover', 'W1')
    r.fox('give-up', 'M1A1', '--learned', 'Another way')
    r.service(passes=3)
    assert not writers(r) and r.w('W2')['launch'] != 'started'
    r.edit(lambda data: data['workers']['W1'].update(process_mark={'pid': 1, 'identity': 'proc:x:1'}))
    r.left = remains.Found(ours=[{'pid': 70, 'name': 'make', 'started': 5, 'why': 'it was started from its terminal'}])
    r.fox('execute', 'M1A1', '--brief', 'Again', '--tool', 'codex')
    r.service(passes=10)
    # Not a recovery, and still one writer: what W1 left could write beside it.
    assert r.w('W3')['launch'] == 'queued' and not writers(r)
    r.left = remains.Found()
    r.service(passes=3)
    assert writers(r) == [r.w('W3')['session']]


def test_a_budget_which_is_reached_holds_it_and_tells_once(r, monkeypatch):
    r.die()

    def denied(data, w):
        raise recovery.budget.AdmissionDenied('P1', 'M1A1', 'The budget is used up')
    monkeypatch.setattr(recovery.budget, 'admit', denied)
    r.service(passes=20)
    assert r.w()['recovery']['because'] == 'budget' and len(r.said('The budget is used up')) == 1
    assert len(r.data()['workers']) == 1


def test_a_policy_which_refuses_every_tool_holds_it_and_tells_once(r):
    r.edit(lambda data: None)
    with store.locked('pilot'):
        project = Projects.find('pilot')
        project.save(settings={**project.settings, 'providers': {'exclude': ['codex', 'claude', 'antigravity']}})
    r.die()
    r.service(passes=25)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['state'] == 'held'
    assert len(r.said('does not recover W1')) == 1


def test_off_means_nothing_acts_and_the_commands_are_given(r):
    r.local.here.session = r.p.fox
    assert relay_command(r.local, 'recovery', '--auto', 'off')['automatic'] is False
    r.local.here.session = None
    r.die()
    r.service(passes=30)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['because'] == 'off'
    assert 'fox recover W1' in r.told()[0]['text'] and 'by itself' not in r.told()[0]['text'].split('Look with')[0]
    assert r.events('recovery.setting-changed')
    assert r.fox('recover', 'W1')['replaces'] == 'W1'


# ---------------------------------------------------------------------- a usage limit


def test_a_limit_which_ends_soon_is_waited_for_and_the_same_worker_goes_on(r):
    r.limit(r.now + 3600)
    r.service(passes=4)
    assert r.w()['recovery']['because'] == 'limit' and 'waits and then tells it to go on' in r.told()[0]['text']
    r.now += 3600
    r.state(r.worker, 'active')
    r.service(passes=2)
    assert not any('Go on with your assignment' in t for t in r.local.messages[r.worker])
    r.service(passes=10)
    assert sum('Go on with your assignment' in t for t in r.local.messages[r.worker]) == 1
    assert len(r.data()['workers']) == 1 and not r.local.stops and 'recovery' not in r.w()
    assert policy.used(r.data(), r.w()) == 0


def test_a_worker_which_goes_on_by_itself_is_not_told(r):
    r.limit(r.now + 600)
    r.service(passes=4)
    r.now += 600
    r.screens[r.worker] = ScreenReading(working=True, timer=True, input=True)
    r.printed[r.worker] = r.now + 1
    for _ in range(12):
        r.printed[r.worker] = r.now + 11
        r.service(passes=1)
    assert not any('Go on with your assignment' in t for t in r.local.messages[r.worker])


def unnamed(data):
    """As if no tool had been asked for by name."""
    data['workers']['W1'].setdefault('selection_basis', {}).setdefault('choice', {})['requested'] = {}


def test_a_long_limit_moves_the_work_to_a_tool_with_room_after_the_old_one_ended(r, monkeypatch):
    r.edit(unnamed)
    order = []
    stop, new = control.stop_session, engine.new_worker
    monkeypatch.setattr(control, 'stop_session', lambda *a: order.append('stop') or stop(*a))
    monkeypatch.setattr(engine, 'new_worker', lambda *a, **k: order.append('new') or new(*a, **k))
    r.limit(r.now + 5 * 86400)
    r.service(passes=16)
    assert order == ['stop', 'new'] and r.worker in r.local.stops
    assert r.w('W2')['tool'] == 'claude' and r.w('W2')['launch'] == 'started' and len(writers(r)) == 1
    assert 'reached its usage limit' in '\n'.join(r.local.messages[r.w('W2')['session']])
    # It was read outside the state lock, and not each pass.
    assert len(r.reads) == 1


def test_a_move_looks_for_what_every_pane_of_the_stopped_terminal_left(r, monkeypatch):
    """The panes an agent opened are gone with its session, so they are noted before it is stopped."""
    r.edit(unnamed)
    first = {'server': '/tmp/tmux,1', 'pane': '%1', 'cgroup': '/one', 'private': True}
    opened = {**first, 'pane': '%2', 'cgroup': '/two'}
    r.edit(lambda data: data['workers']['W1'].update(process_mark={'pid': 1, 'identity': 'proc:boot:1', **first}))
    monkeypatch.setattr(proving, 'pane_pids', lambda session: [1, 2] if session in r.local.live else [])
    monkeypatch.setattr(remains, '_place', {1: first, 2: opened}.get)
    left = remains.Found(ours=[{'pid': 72, 'name': 'make', 'started': 5, 'why': 'it was started from its terminal'}])
    monkeypatch.setattr(remains, 'find', lambda mark, **_: left if opened in mark.get('others', ()) else remains.Found())
    r.limit(r.now + 5 * 86400)
    r.service(passes=16)
    assert r.worker in r.local.stops and r.w()['process_mark']['others'] == [opened]
    assert len(r.data()['workers']) == 1 and 'make, PID 72' in r.w()['recovery']['text']


@pytest.mark.parametrize('evidence', [
    {'claude': {'reading': None}}, {'claude': {'reading': [{'name': '5h', 'used_percent': 97}]}}, {}], ids=['unknown', 'full', 'none'])
def test_without_a_tool_known_to_have_room_it_waits_and_asks_once(r, evidence):
    r.edit(unnamed)
    r.gather = lambda *a, **k: evidence
    r.limit(r.now + 5 * 86400)
    r.service(passes=30)
    assert len(r.data()['workers']) == 1 and not r.local.stops
    assert r.w()['recovery']['because'] == 'no_other_tool' and len(r.said('does not recover W1')) == 1


def test_a_tool_asked_for_by_name_is_not_left(r):
    assert policy.named(r.data(), r.w())
    r.limit(r.now + 5 * 86400)
    r.service(passes=20)
    assert not r.local.stops and r.w()['recovery']['because'] == 'tool_named' and len(r.said('asked for by name')) == 1


def test_a_limit_without_a_reset_time_is_asked_about_and_its_end_is_still_told(r):
    r.edit(unnamed)
    r.limit(None)
    r.service(passes=20)
    assert not r.local.stops and len(r.data()['workers']) == 1
    assert r.w()['recovery']['because'] == 'no_reset_time' and 'decide whether to wait' in r.told()[0]['text']
    r.state(r.worker, 'active')
    r.service(passes=12)
    assert any('Go on with your assignment' in t for t in r.local.messages[r.worker])


def test_a_turn_cut_off_without_a_stop_hook_does_not_keep_the_message_back(r):
    """Codex: its last hook still says working, and the notice stays on the screen after the limit has ended."""
    r.local.signal(r.worker, 'UserPromptSubmit')
    r.limit(r.now + 600)
    r.service(passes=4)
    assert r.status()['subjects']['W1']['state'] == 'quota_exhausted'
    r.now += 600
    r.service(passes=12)
    assert r.status()['subjects']['W1']['detail'] in ('limit_over', 'working', 'idle')
    assert sum('Go on with your assignment' in t for t in r.local.messages[r.worker]) == 1


def test_nothing_is_typed_while_a_dialog_or_a_draft_is_open(r):
    r.limit(r.now + 60)
    r.service(passes=4)
    r.local.drafts[r.worker] = 'half a line'
    r.state(r.worker, 'active')
    r.service(passes=80)
    assert not any('Go on with your assignment' in t for t in r.local.messages[r.worker])
    assert len(r.said('could not tell it to go on')) == 1


def test_a_stop_which_is_not_confirmed_replaces_nothing(r, monkeypatch):
    r.edit(unnamed)
    monkeypatch.setattr(control, 'stop_session', lambda *a: 'unknown')
    r.limit(r.now + 5 * 86400)
    r.service(passes=40)
    assert len(r.data()['workers']) == 1 and r.w()['recovery']['state'] == 'stopping'
    assert len(r.said('cannot replace W1 yet')) == 1


# ---------------------------------------------------------------------- launches


def test_a_confirmed_launch_failure_is_launched_again_by_itself(r, monkeypatch):
    failing(r.local, monkeypatch, times=2)
    r.fox('execute', 'M1A2', '--brief', 'Another', '--tool', 'codex')
    seen = []
    for _ in range(80):
        r.service(passes=1)
        w = r.w('W2')
        seen.append(w['launch'])
        if w['launch'] == 'started':
            break
    w = r.w('W2')
    assert w['launch'] == 'started' and len(w['launch_attempts']) == 2
    assert [k['how'] for k in w['recoveries']] == ['relaunched', 'relaunched']
    assert sum('You are Worker W2' in t for t in r.local.messages[w['session']]) == 1


@pytest.mark.parametrize(('reason', 'confirmed'), [('tool_missing', True), ('worktree', True), ('shell_not_ready', False)])
def test_other_launch_failures_are_for_a_person(r, monkeypatch, reason, confirmed):
    failing(r.local, monkeypatch, reason=reason, confirmed=confirmed, times=9)
    r.fox('execute', 'M1A2', '--brief', 'Another', '--tool', 'codex')
    r.service(passes=40)
    assert 'recovery' not in r.w('W2') and not r.w('W2').get('launch_attempts')
    assert not any('by itself' in t for t in r.said('W2 '))


# ---------------------------------------------------------------------- one writer


def test_two_services_on_one_state_recover_once(r):
    r.die()
    r.service(passes=4)
    r.now += 60
    other = discovery.Discovery()
    other_first = threading.Barrier(2)
    failures = []

    def passes(found):
        other_first.wait()
        for _ in range(6):
            try:
                delivery.tick('pilot', shared=relay.sweep(found))
            except (errors.Conflict, BlockingIOError):
                time.sleep(0.01)
            except Exception as exc:  # noqa: BLE001 - reported by the test
                failures.append(''.join(traceback.format_exception(exc)))
    threads = [threading.Thread(target=passes, args=(found,)) for found in (r.found, other)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    r.service(passes=3)
    assert not failures, failures[0]
    assert len(r.data()['workers']) == 2 and len(writers(r)) == 1
    assert sum(launch.role == 'W2' for launch in r.local.launches) == 1


def test_a_recovery_and_a_recover_command_at_the_same_moment(r):
    r.die()
    r.service(passes=3)
    assert r.fox('recover', 'W1')['worker'] == 'W2'
    r.fox('recover', 'W1', code=3)
    r.service(passes=20)
    assert len(r.data()['workers']) == 2 and len(writers(r)) == 1


def test_an_old_agent_seen_again_before_the_launch_holds_it(r, monkeypatch):
    """What was proven when the replacement was recorded is proven again right before it starts."""
    r.die()
    r.service(passes=3)
    r.fox('recover', 'W1')
    r.left = remains.Found(ours=[{'pid': 70, 'name': 'make', 'started': 5, 'why': 'it was started from its terminal'}])
    r.service(passes=10)
    w = r.w('W2')
    assert w['launch'] == 'queued' and 'make, PID 70' in w['writer_hold']['text'] and not writers(r)
    assert len(r.said('must have one writer')) == 1
    assert project_status(Projects.find('pilot'))['recovery']['held_launches']['W2']
    r.left = remains.Found()
    r.service(passes=3)
    assert r.w('W2')['launch'] == 'started' and 'writer_hold' not in r.w('W2')


def test_the_last_check_is_made_after_the_claim(r, monkeypatch):
    r.die()
    r.service(passes=3)
    r.fox('recover', 'W1')
    create, launches = recovery.providers.launch_refusal, len(r.local.launches)
    calls = []

    def refusal(project, data, w):
        calls.append(w['launch'])
        if w['launch'] == 'starting':
            r.left = remains.Found(blind='it came back after the claim')
        return create(project, data, w)
    monkeypatch.setattr(recovery.providers, 'launch_refusal', refusal)
    r.service(passes=1)
    r.service(passes=1)
    assert 'starting' in calls and len(r.local.launches) == launches and r.w('W2')['launch'] == 'queued'


class Crash(BaseException):
    pass


def test_a_crash_at_each_save_leaves_one_writer_and_ends_in_one_replacement(stored, monkeypatch):
    """The service dies before or after its n-th save; the next one goes on from what is stored."""
    r = stored
    save, count = store.save, [0]
    r.edit(unnamed)
    r.limit(r.now + 5 * 86400)
    crashes = []
    for point in range(1, 60):
        for before in (True, False):
            left = [point]

            def dying(name, data, _before=before, _left=left):
                changed = data != store.load(name)
                _left[0] -= changed
                if changed and not _left[0] and _before:
                    raise Crash
                save(name, data)
                count[0] += 1
                if changed and not _left[0]:
                    raise Crash
            monkeypatch.setattr(store, 'save', dying)
            try:
                r.service(passes=2)
            except Crash:
                crashes.append((point, before))
                # A new service: nothing it kept in memory is left, and a claim of the dead one is nobody's.
                launching._LAUNCHING.clear()
                r.found = discovery.Discovery()
            finally:
                monkeypatch.setattr(store, 'save', save)
            alive = writers(r)
            assert len(alive) <= 1, (point, before, alive)
    r.service(passes=10)
    data = r.data()
    assert len(crashes) >= 6
    assert sum(w.get('action') == 'M1A1' and w['status'] == 'open' for w in data['workers'].values()) == 1
    # The new Worker's own launch may have been cut off too, which is launched again within the same bound.
    done = [e['how'] for e in data['events'] if e['kind'] == 'worker.recovered']
    assert len(data['workers']) == 2 and done.count('replaced') == 1 and len(done) <= policy.LIMIT


# ---------------------------------------------------------------------- late reports


def test_a_late_report_is_kept_shown_and_never_the_current_one(r):
    r.die()
    r.service(passes=3)
    r.fox('recover', 'W1')
    r.service(passes=3)
    artifact = r.p.folder / r.w()['artifact']
    artifact.parent.mkdir(parents=True, exist_ok=True)
    for text in ('late', 'later'):
        artifact.write_text(text)
        r.local.here.session = r.worker
        relay_command(r.local, 'worker', 'report', '--summary', f'Finished {text}', code=3)
        r.local.here.session = None
    late = r.w()['late_reports']
    assert [k['summary'] for k in late] == ['Finished late', 'Finished later']
    assert [(r.p.folder / k['artifact']).read_text() for k in late] == ['late', 'later']
    assert not r.w('W2')['rounds'][-1].get('reported_at') and r.w('W2')['status'] == 'open'
    assert len(project_status(Projects.find('pilot'))['recovery']['late_reports']) == 2
    r.service(passes=3)
    told = [m for m in r.data()['messages'].values() if 'Late report from W1' in m['text']]
    # Fox is told although W1 is closed, which drops a Worker's other messages.
    assert len(told) == 2 and not any(delivery.stale(r.data(), m) for m in told)
    assert len(r.events('worker.late-report')) == 2


# ---------------------------------------------------------------------- the manual way


def test_inspect_changes_nothing_and_says_what_each_choice_does(r):
    before = r.data()
    found = r.fox('inspect', 'W1')
    assert r.data() == before
    assert not found['proven_ended'] and 'still runs' in found['still_running'][0]
    assert set(found['choices']) == {'wait', 'steer', 'stop', 'give_up'}


def test_a_live_worker_is_never_recovered_whatever_is_said(r):
    r.fox('recover', 'W1', code=3)
    token = r.fox('inspect', 'W1')['seen']
    r.fox('recover', 'W1', '--ended', 'I saw it end', '--seen', token, code=3)
    assert len(r.data()['workers']) == 1
    refused = r.events('worker.recovery-refused')
    assert len(refused) == 2 and 'still runs' in refused[0]['evidence']


def test_without_proof_a_statement_about_what_was_shown_is_needed_and_kept(r):
    r.left = remains.Found(unsure=[{'pid': 71, 'name': 'node', 'started': 6, 'why': 'it hides its environment'}])
    r.die()
    r.service(passes=12)
    r.fox('recover', 'W1', code=3)
    r.fox('recover', 'W1', '--ended', 'Owner: that node is mine', code=2)
    found = r.fox('inspect', 'W1')
    assert found['cannot_tell'] and found['seen'] in found['choices']['recover']
    # Something else turned up since the owner was asked.
    r.left.unsure.append({'pid': 72, 'name': 'vim', 'started': 7, 'why': 'it hides its environment'})
    r.fox('recover', 'W1', '--ended', 'Owner: that node is mine', '--seen', found['seen'], code=3)
    r.left.unsure.pop()
    r.fox('recover', 'W1', '--ended', 'Owner: that node is mine', '--seen', found['seen'])
    statement = r.w()['end_statement']
    assert statement['text'] == 'Owner: that node is mine' and statement['accepted'][0]['pid'] == 71 and statement['by'] == r.p.fox
    r.service(passes=3)
    assert r.w('W2')['launch'] == 'started'
    assert r.events('worker.end-stated') and records.actions(records.plan(r.data()))['M1A1']['push_backs'] == 0


# ---------------------------------------------------------------------- records and cost


def test_every_reader_of_status_finds_recovery_in_the_same_place(stored):
    r = stored
    r.die()
    r.service(passes=3)
    project = Projects.find('pilot')
    found = {' '.join(args): relay_command(r.local, 'status', *args, '--project', 'pilot') for args in ((), ('W1',), ('--history',))}
    found['app'] = project_status(project)
    if json.loads((project.meta_dir / 'relay.json').read_text())['schema_version'] == 2:
        r.local.here.session = r.p.fox
        relay_command(r.local, 'rebuild-index')
        r.local.here.session = None
        found['index'] = project_status(project)
    found['a command'] = r.fox('confirm', '--action', 'M1A2', '--question', 'Which way?', '--recommend', 'Left')['status']
    r.local.here.session = r.p.fox
    alone = relay_command(r.local, 'recovery')
    assert alone['automatic'] is True and alone['pending']['W1']['cause'] == 'agent_ended'
    for name, status_ in found.items():
        keys = list(status_)
        assert keys[keys.index('recovery') - 1:][:3] == ['usage', 'recovery', 'lineage'], name
        assert status_['recovery'] == alone, name


def test_older_projects_and_records(r):
    project = Projects.find('pilot')
    assert 'auto_recovery' not in project.settings and recovery.automatic(project)

    def older(data):
        for key in ('process_mark', 'recovery', 'recoveries'):
            data['workers']['W1'].pop(key, None)
    r.edit(older)
    r.service(passes=3)
    assert status.recovery(r.data(), recovery.automatic(project))['pending'] == {}
    project.save(settings={**project.settings, 'auto_recovery': 'yes'})
    assert not recovery.automatic(Projects.find('pilot'))


def test_the_records_stay_json(r):
    r.die()
    r.service(passes=12)
    json.dumps(r.data())
    assert harnesses.get_agent('codex') and SCREENS


@pytest.mark.unverified_saves
def test_a_pass_with_nothing_to_recover_costs_almost_nothing(r, monkeypatch):
    def many(data):
        for n in range(2, 211):
            live = n <= 10
            data['workers'][f'W{n}'] = {**data['workers']['W1'], 'id': f'W{n}', 'session': f'live-{n}' if live else f'old-{n}',
                                        **({} if live else {'status': 'accepted', 'stopped': True})}
            if live:
                r.local.live[f'live-{n}'] = 0
    r.edit(many)
    r.service(passes=3)
    monkeypatch.setattr(proving, 'prove', lambda *a, **k: pytest.fail('looked for processes'))
    monkeypatch.setattr(recovery.snapshot, 'copy', lambda *a: pytest.fail('copied the state'))
    project, data, shared = Projects.find('pilot'), r.data(), relay.sweep(r.found)
    began = time.perf_counter()
    for _ in range(100):
        recovery.look(project, shared)
        recovery.advance(project, data, shared, launching.retry)
    each = (time.perf_counter() - began) / 100
    print(f'recovery: {each * 1e6:.0f} us a pass with 10 live and 200 finished Workers')
    assert each < 0.005 and not r.reads
