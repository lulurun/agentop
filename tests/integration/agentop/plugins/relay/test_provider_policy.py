"""A project's provider policy: preferred, fallback and excluded tools, on every path which picks or starts an agent."""

import json
import re

import pytest
from fastapi.testclient import TestClient

from agentop import harnesses, ops
from agentop.core import OpsError, Projects, project_records
from agentop.harnesses import catalogue
from agentop.harnesses.base import Model
from agentop.harnesses.base import QuotaWindow as ToolWindow
from agentop.plugins.relay import (
    chooser,
    delivery,
    engine,
    launching,
    provider_policy,
    providers,
    quota,
    records,
    relay,
    selecting,
    storage,
    store,
)
from agentop.plugins.relay.quota_readers import QuotaReading, QuotaWindow
from tests.integration.agentop.plugins.relay.test_narrow_reads_and_progress_locks import (
    _make_app,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

OWNER_POLICY = {'prefer': ['claude'], 'fallback': ['codex'], 'exclude': ['antigravity']}
SET = ('providers', '--prefer', 'claude', '--fallback', 'codex', '--exclude', 'antigravity')


@pytest.fixture
def host(local, monkeypatch):
    """The pilot project with all three tools installed, and each tool's measured use to set (None: unknown)."""
    p = pilot(local, count=4)
    p.used = {'claude': 10, 'codex': 10, 'antigravity': 0}
    p.asked = []

    def quota_of(agent):
        def read():
            p.asked.append(agent.name)
            used = p.used[agent.name]
            return [] if used is None else [ToolWindow('5h', used)]
        return read

    for agent in harnesses.AGENTS:
        monkeypatch.setattr(agent, 'quota', quota_of(agent), raising=False)
    # Listing a model of the tier, it is chosen like the others when nothing excludes it.
    monkeypatch.setattr(harnesses.get_agent('antigravity'), 'models', (Model('gemini', 'Gemini', 'standard'),))
    install('claude', 'codex', 'antigravity')
    p.local = local
    return p


def install(*names):
    tools = {name: {'tool': name, 'installed': name in names, 'executable': f'/fake/{name}', 'status': 'ok', 'models': []}
             for name in ('claude', 'codex', 'antigravity')}
    catalogue.path().write_text(json.dumps({'version': 1, 'tools': tools}))


def owner(p, *args, code=0):
    p.local.here.session = None
    return relay_command(p.local, *args, '--project', 'pilot', code=code)


def fox(p, *args, code=0):
    p.local.here.session = p.fox
    return relay_command(p.local, 'fox', *args, code=code)


def execute(p, action='M1A1', *args, code=0):
    result = fox(p, 'execute', action, '--brief', 'Work on it', *args, code=code)
    return result if code else worker(result['worker'])


def worker(wid):
    return store.load('pilot')['workers'][wid]


def report(p, w):
    path = p.folder / w['artifact']
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('result\n')
    p.local.here.session = w['session']
    relay_command(p.local, 'worker', 'report', '--summary', 'Done')


def started(p):
    return [launch.tool for launch in p.local.launches if re.fullmatch(r'W\d+', launch.role)]


def write_policy(value, **settings):
    """project.json as a hand edit or a damaged write leaves it."""
    project_records.save('pilot', settings={**Projects.get('pilot').settings, **settings, 'providers': value})


def lose_policy():
    settings = Projects.get('pilot').settings
    project_records.save('pilot', settings={k: v for k, v in settings.items() if k != 'providers'})


def considered(w):
    return {c['provider']: (c['outcome'], c['reason']) for c in w['selection_basis']['policy']['considered']}


# ---------------------------------------------------------------------- the owner's case, on each path


def test_execute_prefers_claude_falls_back_to_codex_and_never_takes_antigravity(host):
    owner(host, *SET)
    host.used.update(claude=80, codex=5, antigravity=0)
    first = execute(host, 'M1A1')
    # Preference, not the least used: Codex and Antigravity both have more left.
    assert first['tool'] == 'claude' and first['selection_basis']['policy']['fallback'] is False
    assert considered(first) == {'claude': ('chosen', None), 'codex': ('not-needed', 'lower-preference'),
                                 'antigravity': ('ruled-out', 'excluded')}
    assert 'antigravity' not in host.asked, 'an excluded tool is not even run for its quota'

    host.used['claude'] = 97
    second = execute(host, 'M1A2')
    policy = second['selection_basis']['policy']
    assert second['tool'] == 'codex' and policy['fallback'] is True and policy['role'] == 'fallback'
    assert considered(second)['claude'] == ('ruled-out', 'near-limit')
    assert 'codex (fallback) by the project policy; claude (preferred): at 97%' in second['selection']

    install('codex', 'antigravity')
    third = execute(host, 'M1A3')
    assert third['tool'] == 'codex' and considered(third)['claude'] == ('ruled-out', 'not-installed')
    delivery.tick('pilot')
    assert started(host) == ['claude', 'codex', 'codex']


def test_consult_follows_the_policy_and_refuses_an_excluded_name(host):
    owner(host, *SET)
    host.used['claude'] = 100
    host.local.here.session = host.paxton
    got = relay_command(host.local, 'paxton', 'consult', '--recommend', 'Do it')
    w = worker(got['worker'])
    assert w['tool'] == 'codex' and considered(w)['claude'] == ('ruled-out', 'limit-reached')
    refused = relay_command(host.local, 'paxton', 'consult', '--recommend', 'Do it', '--tool', 'antigravity', code=3)
    assert "antigravity is excluded by this project's provider policy" in refused.err
    assert len(store.load('pilot')['workers']) == 1


def test_nothing_allowed_and_available_stops_naming_each_provider(host):
    owner(host, *SET)
    host.used.update(claude=100, antigravity=0)
    install('claude', 'antigravity')
    refused = execute(host, code=3)
    for part in ('claude (preferred): at 100%', 'codex (fallback): not installed', 'antigravity: excluded',
                 'never used instead'):
        assert part in refused.err
    assert store.load('pilot')['workers'] == {}
    # Named by the caller, an allowed provider is tried even so.
    assert execute(host, 'M1A1', '--tool', 'claude')['tool'] == 'claude'


@pytest.mark.parametrize('used, expected', [
    ({'claude': None, 'codex': 0}, 'claude'),    # unknown quota is not a reason against
    ({'claude': 95, 'codex': 100}, 'claude'),    # near its limit, but the other is at its own
    ({'claude': 95, 'codex': 92}, 'claude'),     # neither has room: the owner's order
    ({'claude': 95, 'codex': None}, 'codex'),
    ({'claude': 89, 'codex': 0}, 'claude'),
])
def test_quota_only_moves_the_choice_when_a_preferred_provider_has_no_room(host, used, expected):
    owner(host, *SET)
    host.used.update(used)
    assert execute(host)['tool'] == expected


def test_a_recent_failed_launch_moves_to_the_fallback_until_there_is_no_other(host):
    owner(host, *SET)
    with store.locked('pilot'):
        data = store.load('pilot')
        records.event(data, 'worker.launch-denied', tool='claude')
        store.save('pilot', data)
    got = execute(host)
    assert got['tool'] == 'codex' and considered(got)['claude'] == ('ruled-out', 'recent-launch-failure')
    install('claude', 'antigravity')
    assert execute(host, 'M1A2')['tool'] == 'claude'


def test_exclusions_alone_leave_todays_choice_among_the_rest(host):
    owner(host, 'providers', '--exclude', 'antigravity')
    host.used.update(claude=60, codex=10)
    first = execute(host)
    assert first['tool'] == 'codex' and 'clearly less measured use' in first['selection']
    assert first['selection_basis']['policy']['fallback'] is False
    host.used['claude'] = 10
    assert execute(host, 'M1A2')['tool'] == 'claude', 'rotation by history goes on'


# ---------------------------------------------------------------------- naming a provider


def test_a_named_provider_beats_the_preference_but_not_an_exclusion(host):
    owner(host, *SET)
    w = execute(host, 'M1A1', '--tool', 'codex')
    assert w['tool'] == 'codex' and w['selection_basis']['policy']['named'] and 'provider_override' not in w
    assert 'fallback, though the project prefers claude' in w['selection']
    for extra in ((), ('--model', 'anything')):
        refused = execute(host, 'M1A2', '--tool', 'antigravity', *extra, code=3)
        assert 'Allowed: claude (preferred) or codex (fallback)' in refused.err and '--allow-excluded' in refused.err
    assert len(store.load('pilot')['workers']) == 1


def test_an_approved_exception_is_recorded_shown_and_ends_with_its_worker(host):
    owner(host, *SET)
    w = execute(host, 'M1A1', '--tool', 'antigravity', '--allow-excluded', 'Owner: yes, once, for the Gemini check')
    override = w['provider_override']
    assert (override['provider'], override['approval'], override['by']) == (
        'antigravity', 'Owner: yes, once, for the Gemini check', host.fox)
    shown = owner(host, 'status')['provider_policy']
    assert [(o['worker'], o['provider']) for o in shown['overrides']] == [(w['id'], 'antigravity')]
    assert shown['excluded_open'] == [w['id']]
    assert [e['worker'] for e in store.load('pilot')['events'] if e['kind'] == 'provider.exclusion-overridden'] == [w['id']]
    delivery.tick('pilot')
    assert worker(w['id'])['launch'] == 'started' and started(host) == ['antigravity']

    # A replacement is a later attempt: it goes to an allowed provider, and says why.
    report(host, w)
    fresh = worker(fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'More')['worker'])
    assert fresh['tool'] == 'claude' and 'provider_override' not in fresh and fresh['replaces'] == w['id']
    assert 'antigravity is excluded by the project policy' in fresh['selection']
    # So is another execute.
    execute(host, 'M1A2', '--tool', 'antigravity', code=3)
    fox(host, 'give-up', 'M1A1', '--learned', 'x')
    execute(host, 'M1A1', '--tool', 'antigravity', code=3)
    delivery.tick('pilot')
    delivery.tick('pilot')
    assert started(host).count('antigravity') == 1


def test_an_exception_needs_an_excluded_name_and_an_approval(host):
    owner(host, *SET)
    execute(host, 'M1A1', '--allow-excluded', 'Owner said so', code=2)
    execute(host, 'M1A1', '--tool', 'codex', '--allow-excluded', 'Owner said so', code=2)
    execute(host, 'M1A1', '--tool', 'antigravity', '--allow-excluded', ' ', code=2)
    owner(host, 'providers', '--clear')
    execute(host, 'M1A1', '--tool', 'antigravity', '--allow-excluded', 'Owner said so', code=2)
    assert store.load('pilot')['workers'] == {}


def test_an_exception_lapses_when_the_policy_changes_before_the_launch(host):
    owner(host, *SET)
    w = execute(host, 'M1A1', '--tool', 'antigravity', '--allow-excluded', 'Owner: once')
    owner(host, 'providers', '--fallback', 'none')
    delivery.tick('pilot')
    failed = worker(w['id'])
    assert failed['launch'] == 'failed' and 'policy has changed since' in failed['launch_failure']['message']
    assert started(host) == []


# ---------------------------------------------------------------------- a change while work is under way


def test_a_worker_queued_when_its_provider_is_excluded_does_not_start(host, monkeypatch):
    w = execute(host, 'M1A1', '--tool', 'antigravity')
    owner(host, *SET)
    with monkeypatch.context() as patch:
        patch.setattr(launching, 'run_launch', lambda *a: pytest.fail('its launch, and any worktree, is not begun'))
        delivery.tick('pilot')
    failed = worker(w['id'])
    assert started(host) == [] and (failed['launch'], failed['launch_failure']['reason']) == ('failed', 'provider_excluded')
    assert failed['launch_failure']['confirmed'] is True
    told = [m['text'] for m in store.load('pilot')['messages'].values() if m['target'] == 'fox' and w['id'] in m['text']]
    assert any('is excluded by this project' in t and 'execute M1A1 again' in t for t in told)
    shown = owner(host, 'status')['launch_failures'][w['id']]
    assert shown['reason'] == 'provider_excluded'

    # Neither retry starts it, and the policy is no mark against the tool.
    assert 'excluded' in fox(host, 'relaunch', 'M1A1', code=3).err
    owner(host, 'providers', '--clear')
    past = quota.history(store.load('pilot'), ['antigravity'], relay.time.time())['antigravity']
    assert past['failed'] == 0
    assert fox(host, 'relaunch', 'M1A1')['launch'] == 'queued'
    delivery.tick('pilot')
    assert started(host) == ['antigravity']


def test_a_launch_already_claimed_is_stopped_before_its_session_is_made(host, monkeypatch):
    w = execute(host, 'M1A1', '--tool', 'antigravity')
    real = launching.run_launch

    def excluded_meanwhile(project, plan):
        assert worker(w['id'])['launch'] == 'starting'
        providers.change(project, OWNER_POLICY)
        return real(project, plan)

    monkeypatch.setattr(launching, 'run_launch', excluded_meanwhile)
    delivery.tick('pilot')
    assert started(host) == [] and worker(w['id'])['launch_failure']['reason'] == 'provider_excluded'


def test_running_work_goes_on_and_only_its_replacement_moves(host):
    w = execute(host, 'M1A1', '--tool', 'antigravity')
    delivery.tick('pilot')
    changed = owner(host, *SET)
    assert changed['excluded_open'] == [w['id']]
    delivery.tick('pilot')
    assert w['session'] in host.local.live and worker(w['id'])['launch'] == 'started' and host.local.stops == []
    # Its session takes steers, reports and push-backs as before.
    fox(host, 'steer', 'M1A1', '--text', 'Mind the edge')
    host.local.signal(w['session'], 'Stop')
    delivery.tick('pilot')
    assert 'Mind the edge' in host.local.prompts[w['session']]
    report(host, w)
    assert fox(host, 'push-back', 'M1A1', '--gap', 'More')['worker'] == w['id']
    delivery.tick('pilot')
    report(host, w)
    host.used['claude'] = 99
    host.asked.clear()
    fresh = worker(fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'Again')['worker'])
    assert fresh['tool'] == 'codex' and fresh['selection_basis']['policy']['fallback'] is True
    assert set(host.asked) == {'claude', 'codex'}
    for _ in range(2):
        delivery.tick('pilot')
    assert started(host) == ['antigravity', 'codex']


def test_a_pending_replacement_is_checked_again_when_it_launches(host):
    w = execute(host, 'M1A1', '--tool', 'antigravity')
    delivery.tick('pilot')
    report(host, w)
    fresh = worker(fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'More')['worker'])
    assert fresh['tool'] == 'antigravity' and fresh['selection'] == f'fresh replacement of {w["id"]}'
    owner(host, *SET)
    for _ in range(3):
        delivery.tick('pilot')
    assert started(host) == ['antigravity'] and worker(fresh['id'])['launch_failure']['reason'] == 'provider_excluded'
    assert 'excluded' in fox(host, 'push-back', 'M1A1', '--fresh', code=3).err


def test_an_allowed_provider_is_kept_by_its_replacement_whatever_is_preferred(host):
    owner(host, *SET)
    w = execute(host, 'M1A1', '--tool', 'codex')
    delivery.tick('pilot')
    report(host, w)
    host.asked.clear()
    assert worker(fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'More')['worker'])['tool'] == 'codex'
    assert host.asked == []


def test_no_worker_is_recorded_for_an_excluded_provider_however_it_was_picked(host):
    """A caller which forgets the policy, as a future automatic replacement could, is refused."""
    owner(host, *SET)
    data = store.load('pilot')
    with pytest.raises(provider_policy.Refused) as refused:
        engine.execute(Projects.get('pilot'), data, 'M1A1', 'brief', selecting.choose(data, 'antigravity'))
    assert refused.value.reason == 'provider_excluded' and data['workers'] == {}


# ---------------------------------------------------------------------- Paxton and Fox


def restart_fox(p):
    p.local.live.pop(store.load('pilot')['roles']['fox']['session'])
    with store.locked('pilot'):
        relay.ensure_role(Projects.get('pilot'), store.load('pilot'), 'fox')
    return p.local.launches[-1]


def test_a_roles_provider_cannot_be_excluded_until_it_is_changed(host):
    assert restart_fox(host).resumed, 'on the same tool its conversation goes on'
    host.fox = store.load('pilot')['roles']['fox']['session']
    refused = owner(host, 'providers', '--exclude', 'claude', code=3)
    assert 'Fox is set to claude' in refused.err and 'agentop relay role fox --tool TOOL' in refused.err
    changed = owner(host, 'role', 'fox', '--tool', 'codex')
    assert (changed['tool'], changed['running_tool']) == ('codex', 'claude')
    owner(host, 'providers', '--exclude', 'claude')
    # The running Fox is left alone; its next start takes the new tool, without the other tool's conversation.
    delivery.tick('pilot')
    assert host.fox in host.local.live and host.local.stops == []
    fresh = restart_fox(host)
    assert (fresh.tool, fresh.resumed) == ('codex', None)
    assert 'excluded' in owner(host, 'role', 'fox', '--tool', 'claude', code=3).err


@pytest.mark.parametrize('role', ['paxton', 'fox'])
def test_a_role_set_to_an_excluded_provider_by_hand_does_not_start(host, role):
    write_policy({'exclude': ['antigravity']}, **{role: {'tool': 'antigravity', 'model': None}})
    session = getattr(host, role)
    before = len(host.local.launches)
    with store.locked('pilot'):
        # Its running session is still the role's.
        assert relay.ensure_role(Projects.get('pilot'), store.load('pilot'), role)['session'] == session
        host.local.live.pop(session)
        with pytest.raises(provider_policy.Refused, match=f'agentop relay role {role} --tool'):
            relay.ensure_role(Projects.get('pilot'), store.load('pilot'), role)
    assert len(host.local.launches) == before


def test_restarting_and_reopening_check_the_policy_before_they_stop_or_change_anything(host, monkeypatch):
    write_policy({'exclude': ['antigravity']}, fox={'tool': 'antigravity', 'model': None})
    monkeypatch.setattr('agentop.plugins.relay.role_instructions.bundle', lambda: {'AGENTS.md': 'changed'})
    monkeypatch.setattr('agentop.plugins.relay.role_instructions.write', lambda project: None)
    data = store.load('pilot')
    with pytest.raises(provider_policy.Refused):
        from agentop.plugins.relay import upgrade
        upgrade._restart(Projects.get('pilot'), data, 'fox', {})
    assert host.fox in host.local.live and host.local.stops == []
    data['run_state'] = 'closed'
    store.save('pilot', data)
    with pytest.raises(provider_policy.Refused):
        relay.reopen_project('pilot')
    assert store.load('pilot')['run_state'] == 'closed'


# ---------------------------------------------------------------------- sessions started by hand


def test_a_plain_session_obeys_exclusions_only(host, monkeypatch):
    began = []
    monkeypatch.setattr(ops.Sessions, 'start', lambda tool, *a, **k: began.append(tool) or (_ for _ in ()).throw(OpsError('stop here')))
    owner(host, *SET)
    with pytest.raises(OpsError, match='antigravity is excluded'):
        ops.start_session('pilot', 'antigravity', 'helper')
    with pytest.raises(OpsError, match='stop here'):
        ops.start_session('pilot', 'codex', 'helper')
    lose_policy()
    with pytest.raises(OpsError, match='cannot be read'):
        ops.start_session('pilot', 'codex', 'helper')
    owner(host, 'providers', '--clear')
    with pytest.raises(OpsError, match='stop here'):
        ops.start_session('pilot', 'antigravity', 'helper')
    assert began == ['codex', 'antigravity']


def test_resuming_an_ended_session_obeys_exclusions(host, monkeypatch):
    from types import SimpleNamespace

    resumed = []
    past = SimpleNamespace(tool='antigravity', work_dir=str(host.folder), display_name='W9', project='pilot',
                           resume=lambda **k: resumed.append(k))
    monkeypatch.setattr(ops, '_past', lambda *a: past)
    owner(host, *SET)
    with pytest.raises(OpsError, match='antigravity is excluded'):
        ops.resume_past_session('W9')
    assert resumed == []


# ---------------------------------------------------------------------- setting, storing and losing it


@pytest.mark.parametrize('value, message', [
    ({'prefer': ['gemini']}, "Unknown provider 'gemini'"),
    ({'prefer': ['claude', 'claude']}, 'named twice in prefer'),
    ({'prefer': ['claude'], 'exclude': ['claude']}, 'both preferred and excluded'),
    ({'prefer': ['claude'], 'fallback': ['claude']}, 'both preferred and fallback'),
    ({'exclude': ['claude', 'codex', 'antigravity']}, 'Every provider is excluded'),
    ({'fallback': ['codex']}, 'needs a preferred provider'),
    ({'prefer': [], 'exclude': []}, 'names no provider'),
    ({'exclude': 'antigravity'}, 'must be a list'),
    ({'exclude': [None]}, 'must be a list'),
    ({'excluded': ['antigravity']}, 'has no excluded'),
    (['antigravity'], 'is an object'),
    (None, 'is an object'),
])
def test_an_invalid_policy_is_refused_when_set_and_stops_every_start_when_found(host, value, message):
    with pytest.raises(ValueError, match=message):
        provider_policy.parse(value)
    write_policy(value)
    for args in ((), ('--tool', 'claude'), ('--tool', 'antigravity', '--allow-excluded', 'Owner: yes')):
        refused = execute(host, 'M1A1', *args, code=3)
        assert 'cannot be read' in refused.err and message.split(' provider')[0] in refused.err
    assert host.asked == []
    shown = owner(host, 'providers')
    assert shown['problem'] and {row['reason'] for row in shown['providers']} == {'policy-unreadable'}
    assert owner(host, 'status')['provider_policy']['problem']


def test_a_policy_which_goes_missing_stops_starts_instead_of_lifting_the_exclusion(host):
    owner(host, *SET)
    queued = execute(host)
    lose_policy()
    refused = execute(host, 'M1A2', '--tool', 'antigravity', code=3)
    assert 'is missing' in refused.err and 'excluded antigravity' in refused.err
    delivery.tick('pilot')
    assert worker(queued['id'])['launch_failure']['reason'] == 'provider_policy_unreadable' and started(host) == []
    # One list is not enough to replace what was lost.
    assert 'All three lists' in owner(host, 'providers', '--prefer', 'claude', code=3).err
    owner(host, *SET)
    fox(host, 'relaunch', 'M1A1')
    delivery.tick('pilot')
    assert started(host) == ['claude']


def test_an_unreadable_project_file_during_a_pass_starts_nothing(host, monkeypatch):
    w = execute(host, 'M1A1', '--tool', 'antigravity')
    project = Projects.get('pilot')
    monkeypatch.setattr(providers.Projects, 'find', staticmethod(lambda name: None))
    refused = providers.launch_refusal(project, store.load('pilot'), w)
    assert refused['reason'] == 'provider_policy_unreadable' and refused['confirmed']


def test_a_list_given_replaces_that_list_and_keeps_the_exclusions(host):
    first = owner(host, *SET)
    assert first['changed'] and first['revision'] == 1
    second = owner(host, 'providers', '--fallback', 'none')
    assert (second['prefer'], second['fallback'], second['exclude']) == (['claude'], [], ['antigravity'])
    assert owner(host, 'providers', '--fallback', 'none')['changed'] is False
    assert 'both preferred and excluded' in owner(host, 'providers', '--prefer', 'antigravity', code=2).err
    owner(host, 'providers', '--clear', '--prefer', 'claude', code=2)
    cleared = owner(host, 'providers', '--clear')
    assert not cleared['configured'] and cleared['problem'] is None and cleared['revision'] == 3
    changes = [e for e in store.load('pilot')['events'] if e['kind'] == 'providers.policy-changed']
    assert [c['policy'] and c['policy']['exclude'] for c in changes] == [['antigravity'], ['antigravity'], None]
    assert changes[1]['previous'] == OWNER_POLICY


@pytest.mark.parametrize('schema', [2, 3])
def test_the_policy_survives_storage_and_the_other_settings(host, schema):
    write_policy({'exclude': ['antigravity']}, push_backs=2)
    if schema == 3:
        relay_command(host.local, 'migrate-storage', '--apply', '--project', 'pilot')
    owner(host, *SET)
    assert records.settings(Projects.get('pilot'))['push_backs'] == 2
    assert Projects.get('pilot').settings['fox'] == {'tool': 'claude', 'model': 'claude-sonnet-5-5'}
    execute(host, 'M1A1', '--tool', 'antigravity', code=3)
    lose_policy()
    assert 'is missing' in execute(host, 'M1A1', code=3).err


def test_a_status_index_does_not_hide_a_change(host):
    storage.rebuild(Projects.get('pilot'))
    assert owner(host, 'status')['provider_policy'] == {'configured': False}
    write_policy({'exclude': ['antigravity']})
    assert owner(host, 'status')['provider_policy']['exclude'] == ['antigravity']


def test_the_report_explains_each_unavailable_provider(host):
    owner(host, *SET)
    host.used['claude'] = 97
    execute(host)
    install('claude')
    rows = {row['tool']: row for row in owner(host, 'providers')['providers']}
    assert list(rows) == ['claude', 'codex', 'antigravity']
    assert (rows['claude']['reason'], rows['claude']['used_by']) == ('near-limit', ['Fox'])
    assert rows['claude']['detail'].startswith('at 97%') and rows['claude']['detail'].endswith('0 min ago')
    assert rows['codex']['reason'] == 'not-installed' and rows['antigravity']['reason'] == 'excluded'
    install('antigravity')
    assert owner(host, 'providers')['warnings'] == ['No provider this policy allows is installed, so no Worker can start']


def test_the_routes_read_change_and_clear_it(host):
    with TestClient(_make_app()) as client:
        url = '/relay/projects/pilot/providers'
        found = client.get(url).json()
        assert not found['configured'] and found['token'] == 'none' and all(r['available'] for r in found['providers'])
        summary = client.get('/relay/projects/pilot/status/summary').json()
        assert 'provider_policy' not in summary
        # A list left out is refused, not taken as empty.
        assert client.post(url, json={'prefer': ['claude']}).status_code == 422
        bad = client.post(url, json={'prefer': ['claude'], 'fallback': [], 'exclude': ['claude']})
        assert bad.status_code == 400 and 'both preferred and excluded' in bad.json()['detail']
        saved = client.post(url, json={**OWNER_POLICY, 'token': 'none'}).json()
        assert saved['changed'] and saved['exclude'] == ['antigravity']
        assert client.get('/relay/projects/pilot/status/summary').json()['provider_policy'] == saved['token']
        # Someone else's change meanwhile is not overwritten.
        late = client.post(url, json={'prefer': [], 'fallback': [], 'exclude': ['antigravity'], 'token': 'none'})
        assert late.status_code == 409 and client.get(url).json()['prefer'] == ['claude']
        assert client.delete(url, params={'token': 'none'}).status_code == 409
        assert client.delete(url, params={'token': saved['token']}).json()['configured'] is False
        assert 'provider_policy' not in client.get('/relay/projects/pilot/status/summary').json()
        client.post(url, json=OWNER_POLICY)
        lose_policy()
        assert client.get('/relay/projects/pilot/status/summary').json()['provider_policy'] == 'lost'
        assert client.get('/relay/projects/nope/providers').status_code == 404


# ---------------------------------------------------------------------- with no policy


def window(used):
    return None if used is None else QuotaReading((QuotaWindow('5h', used),), 999.0, 'test', current_signin=True)


@pytest.mark.usefixtures('listed')
@pytest.mark.parametrize('tier', ['light', 'standard', 'complex'])
@pytest.mark.parametrize('used', [(None, None, None), (100, None, None), (30, 25, None), (70, 10, 50), (95, 96, 97), (0, 0, 0)])
@pytest.mark.parametrize('installed', [('codex', 'claude', 'antigravity'), ('claude', 'antigravity'), ('codex',)])
def test_with_no_policy_the_choice_is_the_choosers_own(tier, used, installed):
    seen = {name: window(u) for name, u in zip(('codex', 'claude', 'antigravity'), used)}
    past = {'codex': {'admissions': 3, 'last_failed': 990.0}, 'claude': {'admissions': 1}}
    for name in (None, *installed):
        expected = chooser.choose(tier, installed, seen, named_tool=name, history=past, now=1000.0)
        assert provider_policy.choose(provider_policy.NONE, tier, installed, seen, named_tool=name, history=past, now=1000.0) == expected


def test_a_project_without_a_policy_starts_what_it_did(host):
    host.used.update(claude=60, codex=50, antigravity=0)
    w = execute(host)
    assert w['tool'] == 'antigravity' and 'policy' not in w['selection_basis'] and 'policy' not in w['selection']
    assert 'provider_policy' not in store.load('pilot') and 'providers' not in Projects.get('pilot').settings
    assert set(host.asked) == {'claude', 'codex', 'antigravity'}
