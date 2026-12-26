"""Which model Relay recommends and why: the order of authority, past outcomes, requested models and the dry run."""

import copy
import json
import random
from types import SimpleNamespace

import pytest

from agentop import harnesses
from agentop.harnesses import session_files
from agentop.harnesses.base import Model
from agentop.plugins.relay import (
    budget,
    delivery,
    engine,
    errors,
    outcomes,
    progress,
    provider_policy,
    recommend,
    relay,
    selecting,
    store,
)
from agentop.plugins.relay.quota_readers import QuotaReading, QuotaWindow
from tests.integration.agentop.plugins.relay.test_provider_policy import (
    SET,
    execute,
    fox,
    host,
    install,
    owner,
    report,
    worker,
)
from tests.support.relay import local, relay_command, snapshot

__all__ = ['host', 'local']

NOW = 1_800_000_000.0
DAY = 24 * 3600
MODELS = {'claude': 'c-std', 'codex': 'x-std', 'antigravity': 'g-std'}


@pytest.fixture
def tools(monkeypatch):
    """Three installed tools, each listing a standard model of its own, a complex one and one they share."""
    agents = {name: SimpleNamespace(name=name) for name in MODELS}
    for name, standard in MODELS.items():
        agent = harnesses.get_agent(name)
        monkeypatch.setattr(agent, '_models', (
            Model(standard, standard, 'standard'), Model(f'{standard}-max', f'{standard}-max', 'complex'),
            *([Model('Shared', 'shared', 'standard')] if name != 'claude' else [])))
        monkeypatch.setattr(agent, 'executable', f'/fake/{name}')
    present = list(agents)
    monkeypatch.setattr(harnesses, 'installed',
                        lambda given=None: [harnesses.get_agent(n) for n in present
                                            if given is None or n in {a.name for a in given}])
    monkeypatch.setattr(engine.time, 'time', lambda: NOW)
    return present


def quota_of(**used):
    """Each tool's reading; one left out is unknown."""
    return {name: {'reading': QuotaReading((QuotaWindow('5h', used[name]),), NOW - 60, 'test', current_signin=True)
                   if name in used else QuotaReading(reason='unread')} for name in MODELS}


def past(tool, verdicts, *, tier='standard', age=2 * DAY, model=None, start=1, step=60, **fields):
    """Workers of one tool, oldest first: `y` signed off at once, `n` after a push-back, `g` given up."""
    found = {}
    for i, verdict in enumerate(verdicts):
        wid = f'W{start + i}'
        at = NOW - age + i * step
        rounds = [{'round': 1, 'sent_at': at, 'reported_at': at + 10}]
        if verdict == 'n':
            rounds[0]['feedback_kind'] = 'gap'
            rounds.append({'round': 2, 'sent_at': at + 20, 'reported_at': at + 30})
        ended = ({'status': 'failed'} if verdict == 'g' else
                 {'status': 'accepted', 'acceptance_decision': {'reason': 'signoff'}})
        found[wid] = {'id': wid, 'plan': 'P1', 'action': f'M1A{start + i}', 'coordinator': 'fox', 'tool': tool,
                      'model': model or MODELS[tool], 'launch': 'started', 'opened_at': at, 'closed_at': at + 40,
                      'rounds': rounds, 'selection_basis': {'mode': 'auto', 'tier': tier, 'providers': {}},
                      **ended, **fields}
    return found


def choose(workers=None, tier='standard', *, used=None, policy=None, data=None, **kwargs):
    data = {'workers': workers or {}, **(data or {})}
    lists = provider_policy.Policy(**{k: tuple(v) for k, v in (policy or {}).items()}, configured=bool(policy), token='t')
    return selecting.choose(data, tier=tier, evidence=quota_of(**(used or {})), policy=lists, **kwargs)


def reasons(got):
    return {c['provider']: c['reason'] for c in got['basis']['choice']['considered']}


def record_of(workers, tool, tier='standard', **data):
    return outcomes.gather({'workers': workers, **data}, tier, NOW).get((tool, MODELS[tool]))


# Codex behind Claude: 2 of 10 against 10 of 10, with its last Worker the newest.
CLAUDE_AHEAD = {**past('claude', 'y' * 10, age=3 * DAY), **past('codex', 'yynnnnnggn', start=11)}
TWO = {'exclude': ('antigravity',)}


def test_a_tool_at_its_limit_is_left_whatever_was_measured(tools):
    assert choose(CLAUDE_AHEAD, policy=TWO)['tool'] == 'claude'
    got = choose(CLAUDE_AHEAD, policy=TWO, avoid='claude')
    assert got['tool'] == 'codex'
    left = next(c for c in got['basis']['choice']['considered'] if c['provider'] == 'claude')
    assert left['reason'] == 'unavailable' and left['detail'] == 'its Worker reached the usage limit'


# ---------------------------------------------------------------------- the order of authority


def test_each_step_of_authority_beats_the_next(tools):
    # The fixed order, with nothing else to go by.
    bare = choose()
    assert bare['tool'] == 'codex' and bare['basis']['choice']['decided_by'] == 'order'
    # Outcomes beat rotation and the fixed order.
    got = choose(CLAUDE_AHEAD, policy=TWO)
    assert got['tool'] == 'claude' and got['basis']['choice']['decided_by'] == 'outcomes'
    assert reasons(got) == {'claude': None, 'codex': 'weaker-outcomes', 'antigravity': 'excluded'}
    today = {'W30': {'tool': 'claude', 'opened_at': NOW - 100, 'rounds': []}}
    assert choose({**CLAUDE_AHEAD, **today}, policy=TWO)['tool'] == 'claude'
    # Quota, and a launch which just failed, beat outcomes.
    got = choose(CLAUDE_AHEAD, policy=TWO, used={'claude': 60, 'codex': 10})
    assert got['tool'] == 'codex' and got['basis']['choice']['decided_by'] == 'quota'
    assert reasons(got)['claude'] == 'more-used'
    failed = {'events': [{'kind': 'worker.launch-denied', 'tool': 'claude', 'at': NOW - 60}]}
    got = choose(CLAUDE_AHEAD, policy=TWO, data=failed)
    assert got['tool'] == 'codex' and reasons(got)['claude'] == 'recent-launch-failure'
    # Preference beats outcomes and lower use; a tool which cannot run is not preferred.
    order = {'prefer': ('codex',), 'fallback': ('claude',)}
    got = choose(CLAUDE_AHEAD, policy=order, used={'claude': 5, 'codex': 80})
    assert got['tool'] == 'codex' and got['basis']['choice']['decided_by'] == 'preference'
    assert choose(CLAUDE_AHEAD, policy=order, used={'claude': 5, 'codex': 95})['tool'] == 'claude'
    # A named tool beats preference, quota and outcomes.
    got = choose(CLAUDE_AHEAD, policy={'prefer': ('claude',)}, used={'claude': 5, 'codex': 100}, tool='codex')
    assert got['tool'] == 'codex' and got['basis']['choice']['decided_by'] == 'named'
    # An exclusion beats a named tool.
    with pytest.raises(provider_policy.Refused, match='excluded'):
        choose(policy={'exclude': ('codex',)}, tool='codex')


def test_exhausted_providers_are_ruled_out_before_outcomes_and_the_tier_falls_back(tools):
    got = choose(CLAUDE_AHEAD, used={'claude': 97, 'codex': 40, 'antigravity': 95})
    assert got['tool'] == 'codex' and reasons(got) == {'claude': 'near-limit', 'codex': None, 'antigravity': 'near-limit'}
    everything = choose(CLAUDE_AHEAD, used={'claude': 97, 'codex': 99, 'antigravity': 98})
    assert everything['tool'] == 'claude' and everything['basis']['choice']['decided_by'] == 'exhausted'
    with pytest.raises(provider_policy.Refused, match='No provider this project allows'):
        choose(CLAUDE_AHEAD, policy=TWO, used={'claude': 100, 'codex': 100})


def test_unknown_quota_stays_unknown_and_still_competes(tools):
    got = choose(CLAUDE_AHEAD, policy=TWO, used={'codex': 0})
    assert got['tool'] == 'claude'
    claude, codex, _ = got['basis']['choice']['considered']
    assert claude['quota'] == {'state': 'unknown', 'used_percent': None, 'reason': 'unread', 'source': None, 'age_seconds': None}
    assert codex['quota']['used_percent'] == 0 and codex['quota']['age_seconds'] == 60
    assert 'its quota is unknown (unread)' in got['basis']['choice']['sentence']


# ---------------------------------------------------------------------- outcomes earn their influence


@pytest.mark.parametrize('workers', [
    {**past('claude', 'y' * 10), **past('codex', 'n' * 7, start=11)},
    {**past('claude', 'y' * 7), **past('codex', 'n' * 10, start=11)},
    {**past('claude', 'y' * 10), **past('codex', 'n' * 10, start=11, age=31 * DAY)},
    {**past('claude', 'y' * 10), **past('codex', 'n' * 10, start=11, tier='complex')},
    {**past('claude', 'y' * 10), **past('codex', 'n' * 10, start=11, model='x-older')},
], ids=['few-behind', 'few-ahead', 'old', 'other-tier', 'other-model'])
def test_few_old_or_other_samples_change_nothing_and_the_reason_says_so(tools, workers):
    got = choose(workers)
    assert (got['tool'], got['why'], got['basis']['choice']['decided_by']) == ('codex', choose()['why'], 'order')
    said = got['basis']['choice']['sentence']
    assert 'past outcomes not used: two tools need 8 comparable Workers each, and there are claude' in said


@pytest.mark.parametrize('codex, aside', [('yyyyyynnnn', True), ('yyyyyyynnn', False)])
def test_only_a_clear_gap_counts(tools, codex, aside):
    got = choose({**past('claude', 'y' * 10, age=3 * DAY), **past('codex', codex, start=11)}, policy=TWO)
    assert (got['tool'] == 'claude') is aside
    assert ('past outcomes did not decide' in got['basis']['choice']['sentence']) is not aside


def test_a_tool_with_no_samples_is_neither_ahead_nor_behind(tools):
    got = choose(CLAUDE_AHEAD)
    # Codex steps aside; Antigravity is unknown, not zero, and stays in the running.
    assert got['tool'] == 'claude' and reasons(got) == {'claude': None, 'codex': 'weaker-outcomes', 'antigravity': 'not-its-turn'}
    entry = next(c for c in got['basis']['choice']['considered'] if c['provider'] == 'antigravity')
    assert entry['outcomes'] is None
    today = {'W40': {'tool': 'claude', 'opened_at': NOW - 100, 'rounds': []}}
    assert choose({**CLAUDE_AHEAD, **today})['tool'] == 'antigravity'


def test_a_tool_set_aside_is_tried_again_and_recovers(tools):
    """A bad start costs turns, never the tool: every sixth Worker goes to it, and good work brings it back."""
    workers = {**past('claude', 'y' * 10, age=3 * DAY), **past('codex', 'n' * 10, start=11)}
    clock, taken = NOW - DAY, []
    for i in range(100):
        got = choose(workers, policy=TWO)
        taken.append((got['tool'], got['basis']['choice']['decided_by']))
        found = past(got['tool'], 'y', start=100 + i, age=NOW - clock)
        workers.update(found)
        clock += 600
    assert taken[:12] == [*[('claude', 'outcomes')] * 5, ('codex', 'retry')] * 2
    back = next(i for i, (_, by) in enumerate(taken) if by not in ('outcomes', 'retry'))
    assert sum(tool == 'codex' for tool, _ in taken[:back]) == 7, 'seven good Workers bring 0 of 10 within the gap'
    # Rotation first evens out the day's turns, then both take theirs.
    assert taken[back] == ('codex', 'rotation') and {tool for tool, _ in taken[-10:]} == {'claude', 'codex'}


def test_old_failures_age_out_with_no_new_work(tools):
    workers = {**past('claude', 'y' * 10, age=5 * DAY), **past('codex', 'n' * 10, start=11, age=29 * DAY)}
    assert record_of(workers, 'codex')['counted'] == 10
    later = {k: {**w, 'closed_at': w['closed_at'] - 2 * DAY} for k, w in workers.items()}
    aged = record_of(later, 'codex')
    assert aged['counted'] == 0 and aged['share'] is None and aged['left_out'] == {'old': 10}


def test_the_latest_are_those_closed_last(tools):
    slow = past('codex', 'y' * 10, age=3 * DAY)
    for w in slow.values():
        w['closed_at'] += 2 * DAY
    assert record_of({**slow, **past('codex', 'n' * 10, start=11)}, 'codex')['share'] == 100


# ---------------------------------------------------------------------- what counts


def one(verdict='g', **fields):
    return past('codex', verdict, **fields)


REPLACED = {'status': 'replaced', 'rounds': [{'reported_at': NOW - DAY, 'feedback_kind': 'gap'}]}


@pytest.mark.parametrize('workers, data, expected', [
    (one('y'), {}, 'first_round'),
    (one('n'), {}, 'later_round'),
    (one(), {}, 'given_up'),
    (one(**REPLACED), {}, 'replaced'),
    (one('y', rounds=[{'reported_at': NOW - DAY, 'feedback_kind': 'checkpoint'}]), {}, 'first_round'),
    (one('n', status='failed', budget_stop={'outcome': 'terminated'}), {}, 'given_up'),
    (one(launch='failed', rounds=[{}], launch_failure={'reason': 'shell_not_ready'}), {}, 'never-started'),
    (one(launch='failed', rounds=[{}], launch_failure={'reason': 'provider_excluded'}), {}, 'never-started'),
    (one(launch='withdrawn', rounds=[{}]), {}, 'never-started'),
    (one(launch='operator-stopped', rounds=[{}], operator_stop={'outcome': 'not-started'}), {}, 'never-started'),
    (one(budget_stop={'outcome': 'terminated'}), {}, 'budget-stopped'),
    (one(operator_stop={'outcome': 'terminated'}), {}, 'stopped'),
    (one(rounds=[{'sent_at': NOW - DAY}]), {}, 'no-report'),
    (one(rounds=[{'reported_at': NOW - DAY, 'blocked': True}]), {}, 'blocked'),
    (one(), {'events': [{'kind': 'paxton.close', 'at': NOW - 2 * DAY + 20}]}, 'direction-changed'),
    (one(), {'plans': {'P2': {'id': 'P2', 'created_at': NOW - 2 * DAY + 20}}}, 'direction-changed'),
    (one('y', status='open'), {}, 'unfinished'),
    (one('y', acceptance_decision={'reason': 'accepted-partial'}), {}, 'unfinished'),
    (one('y', replaces='W0'), {}, 'inherited'),
    (one('y', selection_basis={'mode': 'explicit', 'tier': 'standard'}), {}, 'tier-not-given'),
    (one('y', closed_at=None), {}, 'damaged'),
], ids=lambda value: value if isinstance(value, str) else '')
def test_what_a_worker_says_about_its_model(tools, workers, data, expected):
    found = record_of(workers, 'codex', **data)
    if expected in outcomes.COUNTED:
        assert found['counted'] == found[expected] == 1 and found['left_out'] == {}
        assert found['share'] == (100 if expected == 'first_round' else 0)
    else:
        assert found['counted'] == 0 and found['share'] is None and found['left_out'] == {expected: 1}


def test_a_second_attempt_inherits_unless_the_first_never_ran(tools):
    second = past('claude', 'y', start=2, action='M1A1', age=DAY)
    assert record_of({**one(), **second}, 'claude')['left_out'] == {'inherited': 1}
    unstarted = one(launch='failed', rounds=[{}])
    assert record_of({**unstarted, **second}, 'claude')['first_round'] == 1


def test_a_model_the_tool_chose_itself_is_not_compared(tools):
    workers = past('codex', 'y' * 10)
    for w in workers.values():
        w['model'] = None
    assert outcomes.gather({'workers': workers}, 'standard', NOW)[('codex', None)]['left_out'] == {'model-not-recorded': 10}


def test_tokens_and_time_of_signed_off_work_keep_unknown_apart_from_zero(tools):
    def row(attempt, count):
        return {'tool': 'codex', 'at': NOW, 'tokens': {'noncached': count}, 'assignment': {'attempt': attempt}}

    rows = [row('W1', 100), row('W1', 50), row('W2', 0), row('W3', 70), row('W3', None), row('W9', 5)]
    data = {'usage_v1': {'rows': dict(enumerate(rows))}}
    found = record_of(past('codex', 'yynyg'), 'codex', **data)
    assert found['signed_off_tokens'] == {'median': 75, 'known': 2, 'of': 4}
    # 10 s of work in each round; the wait for Fox between them is not counted.
    assert found['signed_off_seconds'] == {'median': 10, 'known': 4, 'of': 4}
    assert record_of(past('codex', 'y'), 'codex')['signed_off_tokens'] == {'median': None, 'known': 0, 'of': 1}


# ---------------------------------------------------------------------- deterministic, and safe with any record


def test_the_same_records_give_the_same_answer_in_any_order(tools):
    usage = {'rows': {f'r{i}': {'tool': 'claude', 'at': NOW - 10 * i, 'tokens': {'noncached': i},
                                'assignment': {'attempt': f'W{i}'}} for i in range(1, 20)}}
    data = {'events': [{'kind': 'worker.launch-denied', 'tool': 'antigravity', 'at': NOW - 9000 + i} for i in range(5)],
            'usage_v1': usage, 'plans': {f'P{i}': {'created_at': NOW - 40 * DAY + i} for i in range(1, 4)}}
    # Workers closed in the same instant are told apart by number.
    workers = {**past('claude', 'yynyynyyyyyy', step=0), **past('codex', 'ynnnnnnnnnnn', start=13, step=0)}
    want, dice, order = None, random.Random(7), list(tools)

    def shuffled(mapping):
        items = list(mapping.items())
        dice.shuffle(items)
        return dict(items)

    for _ in range(40):
        dice.shuffle(tools)
        events = dice.sample(data['events'], len(data['events']))
        got = selecting.choose({'workers': shuffled(workers), 'events': events, 'plans': shuffled(data['plans']),
                             'usage_v1': {'rows': shuffled(usage['rows'])}},
                            tier='standard', evidence=shuffled(quota_of(claude=10, codex=15)))
        want = want or got
        assert json.dumps(got) == json.dumps(want)
    assert want['tool'] != 'codex' and reasons(want)['codex'] == 'weaker-outcomes'
    assert sorted(tools) == sorted(order)


DAMAGE = [None, 7, 'text', [], {}, {'coordinator': 'fox'}, {'tool': ['codex'], 'opened_at': NOW - 5},
          {'tool': 'codex', 'opened_at': 'yesterday'}, {'tool': 'codex', 'opened_at': float('nan')},
          {'tool': 'codex', 'opened_at': NOW - 5, 'rounds': None, 'launch_failure': 'x'},
          {**past('codex', 'n')['W1'], 'model': {'a': 1}}, {**past('codex', 'n')['W1'], 'rounds': [None, 3]},
          {**past('codex', 'n')['W1'], 'closed_at': NOW + 90 * DAY}, {**past('codex', 'n')['W1'], 'status': 'later'},
          {**past('codex', 'n')['W1'], 'selection_basis': 'x'},
          {**past('codex', 'n')['W1'], 'selection_basis': {'choice': {'requested': 3}, 'tier': []}}]


def test_damaged_records_do_not_break_or_sway_a_choice(tools):
    data = {'workers': {**CLAUDE_AHEAD, **{f'X{i}': w for i, w in enumerate(DAMAGE)}},
            'events': [None, 3, {}, {'kind': 'worker.launch-denied', 'tool': 'claude', 'at': None},
                       {'kind': 'worker.launch-denied', 'tool': [], 'at': NOW},
                       {'kind': 'worker.launch-denied', 'tool': 'claude', 'at': NOW + 90 * DAY},
                       {'kind': 'paxton.close'}],
            'plans': {'P1': None, 'P2': {'created_at': 'x'}},
            'usage_v1': {'rows': {'a': None, 'b': {'tool': 'codex', 'at': 'x'}, 'c': {'tool': 'codex', 'at': NOW - 5},
                                  'd': {'assignment': {'attempt': []}, 'tokens': 4}}}}
    got = selecting.choose(copy.deepcopy(data), evidence=quota_of(), policy=provider_policy.Policy(**TWO, configured=True, token='t'))
    assert got['tool'] == 'claude' and got['basis']['choice']['decided_by'] == 'outcomes'


def test_records_from_before_outcomes_are_read(tools):
    old = {k: {key: v for key, v in w.items() if key not in ('launch', 'acceptance_decision')}
           for k, w in {**past('claude', 'y' * 10, age=3 * DAY), **past('codex', 'n' * 10, start=11)}.items()}
    assert choose(old, policy=TWO)['basis']['choice']['decided_by'] == 'outcomes'
    for w in old.values():
        w.pop('selection_basis')
    got = choose(old, policy=TWO)
    assert got['basis']['choice']['decided_by'] == 'order'
    assert got['basis']['choice']['considered'][0]['outcomes']['left_out'] == {'tier-not-given': 10}


def test_choosing_reads_no_transcript(tools, monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail('a choice read a transcript')

    for name in ('request_usage', 'transcript_records'):
        monkeypatch.setattr(session_files, name, refuse)
    monkeypatch.setattr(relay, 'collect_usage', refuse)
    assert choose(CLAUDE_AHEAD, policy=TWO)['tool'] == 'claude'


# ---------------------------------------------------------------------- a requested model


def test_a_model_named_alone_is_used_or_refused_never_swapped(tools):
    got = choose(model='C-STD-MAX', used={'claude': 99, 'codex': 0})
    assert (got['tool'], got['model']) == ('claude', 'c-std-max')
    assert got['basis']['choice']['decided_by'] == 'model' and got['basis']['choice']['requested']['model'] == 'C-STD-MAX'
    with pytest.raises(errors.Conflict, match="No installed tool lists the model 'x-9'.*claude: c-std"):
        choose(model='x-9')
    tools.remove('claude')
    with pytest.raises(errors.Conflict, match='No installed tool lists'):
        choose(model='c-std')


def test_a_model_several_tools_list_is_chosen_among_them_by_the_usual_rules(tools):
    got = choose(model='shared', used={'claude': 0, 'codex': 70, 'antigravity': 20})
    assert (got['tool'], got['model']) == ('antigravity', 'shared')
    assert reasons(got) == {'claude': 'unavailable', 'codex': 'more-used', 'antigravity': None}
    assert 'does not list shared' in got['basis']['choice']['sentence']
    behind = {**past('antigravity', 'y' * 10, model='shared', age=3 * DAY), **past('codex', 'n' * 10, model='shared', start=11)}
    got = choose(behind, model='shared')
    assert got['tool'] == 'antigravity' and got['basis']['choice']['decided_by'] == 'outcomes'
    # With no tier given, nobody said how demanding the work is: outcomes stay out of it.
    assert choose(behind, tier=None, model='shared')['basis']['choice']['decided_by'] == 'order'


def test_a_requested_model_and_a_policy(tools):
    order = {'prefer': ('claude',), 'fallback': ('codex',), 'exclude': ('antigravity',)}
    # The exclusion leaves one tool which lists it: that one, though the project prefers another.
    got = choose(model='shared', policy=order, used={'claude': 0, 'codex': 80})
    assert (got['tool'], got['model']) == ('codex', 'shared')
    with pytest.raises(provider_policy.Refused, match='listed only by antigravity, excluded') as refused:
        choose(model='g-std', policy=order)
    assert refused.value.reason == 'provider_excluded' and '--allow-excluded' in str(refused.value)
    got = choose(tool='antigravity', model='g-std', policy=order, approval='The owner said so')
    assert got['override']['approval'] and 'approved for this one Worker' in got['basis']['choice']['sentence']
    # Preference among those which list it.
    order = {'prefer': ('claude',), 'fallback': ('antigravity',)}
    got = choose(model='shared', policy=order, used={'antigravity': 80, 'codex': 5})
    assert got['tool'] == 'antigravity' and reasons(got)['claude'] == 'unavailable'


def test_only_the_tools_which_list_a_requested_model_are_asked_for_quota(host):
    claude = harnesses.get_agent('claude').listed_models()[0]
    w = execute(host, 'M1A1', '--model', claude.id)
    assert (w['tool'], w['model']) == ('claude', claude.id) and host.asked == []
    refused = fox(host, 'execute', 'M1A2', '--brief', 'Work', '--model', 'nothing-like-it', code=3)
    assert 'No installed tool lists the model' in refused.err and len(store.load('pilot')['workers']) == 1


def test_a_replacement_keeps_the_requested_model_or_says_why_not(host):
    w = execute(host, 'M1A1', '--tool', 'antigravity', '--model', 'gemini', '--tier', 'complex')
    delivery.tick('pilot')
    report(host, w)
    owner(host, *SET)
    refused = fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'More', code=3)
    assert 'gemini is listed only by antigravity' in refused.err and worker(w['id'])['status'] == 'open'


def test_a_replacement_chosen_again_keeps_the_tier(host):
    w = execute(host, 'M1A1', '--tool', 'antigravity', '--tier', 'complex')
    delivery.tick('pilot')
    report(host, w)
    owner(host, *SET)
    fresh = worker(fox(host, 'push-back', 'M1A1', '--fresh', '--gap', 'More')['worker'])
    choice = fresh['selection_basis']['choice']
    assert choice['requested']['tier'] == 'complex' and choice['sentence'].startswith(f'fresh replacement of {w["id"]}')


def test_a_tool_which_cannot_turn_off_subagents_is_not_recommended_for_it(host, monkeypatch):
    host.used.update(claude=80, codex=80, antigravity=0)
    assert execute(host, 'M1A1')['tool'] == 'antigravity'
    w = execute(host, 'M1A2', '--no-subagents')
    assert w['tool'] != 'antigravity'
    assert next(c for c in w['selection_basis']['choice']['considered'] if c['provider'] == 'antigravity')['detail'] \
        == selecting.NO_SUBAGENTS_OPTION


# ---------------------------------------------------------------------- budgets, the dry run and where the reason shows


def spend(p, action, tokens):
    """One measured sample in the action's scope, as the meter records it."""
    data = store.load('pilot')
    w = next(w for w in data['workers'].values() if w['action'] == action)
    data.setdefault('usage_v1', {}).setdefault('rows', {})['r1'] = {
        'id': 'r1', 'tool': w['tool'], 'account_scope': 'a', 'thread': 't', 'request': 'q', 'at': w['opened_at'], 'interval_start': None,
        'turn': None, 'effect': None, 'source': 'rollout',
        'tokens': {'input': tokens, 'cache_read': 0, 'cache_creation': 0, 'output': 0, 'noncached': tokens},
        'assignment': {'plan': 'P1', 'action': action, 'attempt': w['id'], 'role': 'worker', 'round': 1, 'session': w['session']}}
    store.save('pilot', data)


def advise(p, *args, code=0):
    return owner(p, 'recommend', *args, code=code)


def test_a_dry_run_says_what_execute_would_do_and_changes_nothing(host):
    owner(host, *SET)
    host.used.update(claude=95, codex=30)
    before = snapshot(host.folder)
    got = advise(host, 'M1A1', '--tier', 'complex')
    assert snapshot(host.folder) == before
    w = execute(host, 'M1A1', '--tier', 'complex')
    assert got['dry_run'] and (got['tool'], got['model']) == (w['tool'], w['model'])
    kept = w['selection_basis']['choice']
    assert [c['reason'] for c in got['considered']] == [c['reason'] for c in kept['considered']]
    assert got['sentence'].startswith('codex (') and 'antigravity (excluded by the project policy)' in got['sentence']
    host.local.here.session = None
    shown = host.local.run('relay', 'recommend', '--project', 'pilot').out
    assert 'Nothing was started or recorded.' in shown and 'no comparable past Worker' in shown
    assert 'cannot start' in advise(host, 'M1A1', code=3).err, 'an action already being worked on'


def test_a_budget_refuses_the_recommendation_as_it_refuses_the_start(host):
    host.local.here.session = host.paxton
    relay_command(host.local, 'paxton', 'budget', '--plan', 'P1', '--limit', '1000')
    first = execute(host, 'M1A1')
    scope, = first['selection_basis']['choice']['budget']
    assert (scope['scope'], scope['limit'], scope['mode'], scope['observed']) == ('P1', 1000, budget.CONTROL, 0)
    spend(host, 'M1A1', 400)
    got = advise(host, 'M1A2')
    assert got['budget'][0]['observed'] == 400 and 'budget P1: 400 of 1000 noncached tokens observed' in got['sentence']
    spend(host, 'M1A1', 1000)
    before = snapshot(host.folder)
    # No model gets round it, named or not.
    for args in ([], ['--tool', 'claude'], ['--tier', 'light']):
        assert 'P1 is exhausted: 1000 of 1000' in advise(host, 'M1A2', *args, code=3).err
        assert snapshot(host.folder) == before
        assert 'P1 is exhausted' in fox(host, 'execute', 'M1A2', '--brief', 'Work', *args, code=3).err
        before = snapshot(host.folder)


def test_execute_consult_status_and_the_app_show_the_reason(host):
    hired = fox(host, 'execute', 'M1A1', '--brief', 'Work on it')
    choice = hired['selection']
    assert choice['sentence'] and {c['provider'] for c in choice['considered']} == set(MODELS)
    record = owner(host, 'status', hired['worker'])['record']
    assert record['selection_basis']['choice']['sentence'] == choice['sentence']
    row = next(r for r in progress.read('pilot')['active'] if r['id'] == hired['worker'])
    assert row['selection_basis']['choice']['sentence'] == choice['sentence']
    host.local.here.session = host.paxton
    asked = relay_command(host.local, 'paxton', 'consult', '--recommend', 'Do it', '--tool', 'claude')
    assert asked['selection']['decided_by'] == 'named' and asked['selection']['tool'] == 'claude'


def test_work_signed_off_by_the_real_commands_is_counted(host):
    for action, pushed in (('M1A1', False), ('M1A2', True)):
        w = execute(host, action, '--tool', 'claude', '--tier', 'standard')
        delivery.tick('pilot')
        report(host, w)
        if pushed:
            fox(host, 'push-back', action, '--gap', 'More')
            delivery.tick('pilot')
            report(host, w)
        fox(host, 'signoff', action, '--checked', 'Checked')
    execute(host, 'M1A3', '--tool', 'claude')
    fox(host, 'give-up', 'M1A3', '--learned', 'Not needed')
    found = outcomes.gather(store.load('pilot'), 'standard', engine.time.time())[('claude', w['model'])]
    assert (found['counted'], found['first_round'], found['later_round']) == (2, 1, 1)
    assert found['left_out'] == {'never-started': 1}


def test_a_missing_tool_is_named_as_not_installed(host):
    install('claude')
    got = advise(host)
    assert got['decided_by'] == 'only' and {c['provider']: c['detail'] for c in got['considered']}['codex'] == 'not installed'


def test_the_fixed_order_of_tools_does_not_follow_how_they_were_found():
    assert recommend.ordered(['zeta', 'codex', 'alpha', 'claude']) == ['claude', 'codex', 'alpha', 'zeta']
