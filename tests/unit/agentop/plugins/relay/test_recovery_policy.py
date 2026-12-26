"""Recovery decisions as tables: records and facts in, a plain decision out, with no process, clock, disk or saved state."""

import builtins
import copy
import os
import subprocess
import time

import pytest

from agentop.plugins.relay import recovery_policy as policy
from agentop.plugins.relay.proving import Proof
from agentop.plugins.relay.wording import clock

NOW = 1_000_000.0
HOUR, DAY = 3600, 86400


def ask(decide, *args, **options):
    """The decision, made with everything outside it out of reach. It changes nothing it is given."""
    def refuse(*_, **__):
        raise AssertionError('A decision looked outside what it was handed')
    before = copy.deepcopy((args, options))
    with pytest.MonkeyPatch.context() as patch:
        for owner, names in ((time, ('time', 'time_ns', 'monotonic', 'sleep')), (builtins, ('open',)), (subprocess, ('Popen',)),
                             (os, ('open', 'stat', 'kill', 'listdir', 'scandir'))):
            for name in names:
                patch.setattr(owner, name, refuse)
        found = decide(*args, **options)
    assert (args, options) == before
    return found


def worker(wid='W1', **fields):
    return {'id': wid, 'plan': 'P1', 'action': 'M1A1', 'coordinator': 'fox', 'status': 'open', 'launch': 'started', 'tool': 'codex',
            'session': f'{wid}-s', 'rounds': [{'round': 1}], **fields}


def planned(cause='agent_ended', **fields):
    return {'cause': cause, 'state': 'waiting', 'because': 'spacing', 'text': None, 'found_at': NOW - 60, 'due_at': NOW, 'told': [],
            **fields}


def state(*workers, **fields):
    return {'run_state': 'running', 'current_plan': 'P1', 'queued_plan': None, 'workers': {w['id']: w for w in workers}, **fields}


def seen(name, detail='', *, since=NOW - 60, **fields):
    return {'state': name, 'detail': detail, 'since': since, 'observed_at': NOW, **fields}


def failed(reason='shell_not_ready', confirmed=True):
    return worker(launch='failed', launch_failure={'reason': reason, 'confirmed': confirmed})


def held(hold):
    return hold and (hold.because, hold.state, hold.tell)


# ---------------------------------------------------------------------- causes


@pytest.mark.parametrize(('w', 'health', 'cause'), [
    (worker(), seen('disconnected'), 'agent_ended'),
    (worker(), seen('quota_exhausted'), 'quota'),
    (worker(), seen('disconnected', since=NOW - policy.SETTLED), 'agent_ended'),
    *((failed(reason), None, reason) for reason in
      ('shell_not_ready', 'shell_exited', 'interrupted', 'agent_exited', 'not_prepared')),
    # Silence, doubt and a dialog are none, however long they last.
    (worker(), None, None),
    *((worker(), seen(name, since=0), None) for name in ('active', 'unknown', 'possibly_stalled', 'waiting_permission')),
    # Not settled yet.
    (worker(), seen('disconnected', since=NOW - policy.SETTLED + 0.1), None),
    (worker(), seen('quota_exhausted', since=NOW), None),
    # A launch which failed for certain, but for which another try is no cure, or which may still start.
    *((failed(reason), None, None) for reason in ('tool_missing', 'worktree', 'refused', 'provider_excluded', 'agent_not_seen')),
    (failed(confirmed=False), None, None),
    (worker(launch='failed'), None, None),
    # Not started: what health says of its session is not about this attempt.
    *((worker(launch=launch), seen('disconnected'), None) for launch in ('uncertain', 'queued', 'starting', 'withdrawn')),
])
def test_only_what_is_confirmed_is_a_cause(w, health, cause):
    assert ask(policy.cause, w, health) == cause


@pytest.mark.parametrize(('stop_asked', 'fields', 'cause'), [
    (None, {}, 'agent_ended'), (NOW, {}, 'closed'),
    # Relay's own stop, to move its work.
    (NOW, {'moved_at': NOW}, 'agent_ended'),
])
def test_a_session_a_person_closed_has_a_cause_of_its_own(stop_asked, fields, cause):
    assert ask(policy.ended_by, worker(**fields), stop_asked) == cause


@pytest.mark.parametrize(('fields', 'why'), [
    ({}, None),
    ({'rounds': [{'round': 1, 'reported_at': NOW}]}, 'reported'),
    ({'rounds': [{'round': 1, 'reported_at': NOW}, {'round': 2}]}, None),
    ({'operator_stop': {'outcome': 'terminated'}}, 'stopped'),
    ({'budget_stop': {'outcome': 'stopping'}}, 'stopped'),
    ({'stopped': True}, 'stopped'),
])
def test_a_report_or_a_stop_leaves_nothing_to_recover(fields, why):
    found = ask(policy.settled, worker(**fields))
    assert (found and found[0]) == why


@pytest.mark.parametrize(('w', 'health', 'looks'), [
    (worker(), None, False), (worker(), seen('active'), False), (worker(), seen('waiting_permission'), False),
    (worker(), seen('disconnected'), True), (worker(), seen('quota_exhausted'), True), (worker(), seen('unknown'), True),
    (failed(), None, True), (worker(recovery=planned()), None, True), (worker(resumed={'at': NOW}), None, True),
    (worker(unknown_notice={'at': NOW}), seen('active'), True),
])
def test_a_worker_with_nothing_wrong_is_not_looked_at_further(w, health, looks):
    assert ask(policy.needed, w, health) is looks


@pytest.mark.parametrize(('found', 'launch', 'cause', 'health', 'answer'), [
    (planned(), 'started', 'agent_ended', seen('disconnected'), 'fits'),
    # An unclear look changes nothing; seen at work again, it does.
    (planned(), 'started', None, None, 'unclear'), (planned(), 'started', None, seen('unknown'), 'unclear'),
    (planned(), 'started', None, seen('active'), 'changed'), (planned('closed'), 'started', None, seen('unknown'), 'unclear'),
    (planned('quota'), 'started', None, seen('active'), 'limit-over'), (planned('quota'), 'started', None, seen('unknown'), 'unclear'),
    (planned('quota'), 'started', 'agent_ended', seen('disconnected'), 'changed'),
    # Relay has begun to end it, so its end is no change.
    (planned('quota', state='stopping'), 'started', 'agent_ended', seen('disconnected'), 'fits'),
    (planned('quota', state='stopping'), 'started', None, seen('active'), 'fits'),
    (planned('shell_not_ready'), 'started', None, seen('active'), 'changed'),
    (planned('shell_not_ready'), 'failed', 'shell_exited', None, 'changed'),
])
def test_whether_a_planned_recovery_still_fits(found, launch, cause, health, answer):
    assert ask(policy.standing, worker(launch=launch, recovery=found), cause, health) == answer


@pytest.mark.parametrize(('fields', 'health', 'step'), [
    ({}, seen('unknown', since=NOW - 1800), 'tell'), ({}, seen('unknown', since=NOW - 1799), None),
    ({'unknown_notice': {'at': 1}}, seen('unknown', since=0), None), ({'unknown_notice': {'at': 1}}, None, None),
    ({'unknown_notice': {'at': 1}}, seen('active'), 'forget'), ({}, seen('active'), None),
])
def test_what_stays_unknown_is_told_once_after_half_an_hour(fields, health, step):
    assert ask(policy.unknown, worker(**fields), health, NOW) == step


# ---------------------------------------------------------------------- bounds and controls


def recovered(*autos, wid='W1', **fields):
    return worker(wid, recoveries=[{'how': 'replaced', 'auto': auto} for auto in autos], **fields)


@pytest.mark.parametrize(('others', 'used'), [
    ([], 0), ([recovered(True)], 1), ([recovered(True, status='replaced'), recovered(True, wid='W2', status='replaced')], 2),
    ([recovered(True, True)], 2), ([recovered(True, True, True)], 3),
    # By hand, going on after a limit, another action and another plan do not count.
    ([recovered(False, False, True)], 1), ([recovered(True, True, action='M1A2')], 0), ([recovered(True, True, plan='P0')], 0),
])
def test_two_recoveries_of_an_action_over_all_its_workers(others, used):
    mine = worker('W9', recovery=planned())
    data = state(*others, mine)
    assert ask(policy.used, data, mine) == used
    assert held(ask(policy.exhausted, data, mine)) == (('exhausted', 'refused', True) if used >= 2 else None)


@pytest.mark.parametrize(('done', 'wait'), [(0, 60), (1, 300), (2, 300), (7, 300)])
def test_the_second_waits_longer_than_the_first(done, wait):
    assert ask(policy.due_at, done, NOW) == NOW + wait


@pytest.mark.parametrize(('due', 'because', 'answer'), [
    (NOW, 'spacing', None), (NOW - 1, 'question', None), (NOW + 0.1, 'question', ('spacing', 'waiting', False)),
])
def test_it_waits_until_it_is_due(due, because, answer):
    assert held(ask(policy.spaced, planned(due_at=due, because=because), NOW)) == answer


def test_waiting_on_for_the_same_reason_records_nothing_new():
    assert ask(policy.spaced, planned(due_at=NOW + 1), NOW) is policy.STAY


@pytest.mark.parametrize(('value', 'on'), [
    (True, True), (False, False), (None, False), ('yes', False), ('true', False), (1, False), ([True], False), ({}, False)])
def test_only_a_plain_true_turns_it_on(value, on):
    assert ask(policy.automatic, {'auto_recovery': value}) is on


@pytest.mark.parametrize(('cause', 'auto', 'fields', 'answer'), [
    ('agent_ended', True, {}, None), ('quota', True, {}, None),
    ('agent_ended', False, {}, ('off', 'refused', False)),
    ('agent_ended', True, {'run_state': 'paused'}, ('paused', 'waiting', False)),
    ('agent_ended', True, {'run_state': 'idle'}, ('paused', 'waiting', False)),
    ('agent_ended', True, {'run_state': 'closing'}, ('closing', 'withdrawn', True)),
    ('agent_ended', True, {'run_state': 'closed'}, ('closing', 'withdrawn', True)),
    ('agent_ended', True, {'queued_plan': 'P2'}, ('plan_replaced', 'withdrawn', True)),
    ('agent_ended', True, {'current_plan': 'P2'}, ('plan_replaced', 'withdrawn', True)),
    # Closing comes before a pause or a new plan, and what a person did to the session or the setting before all.
    ('agent_ended', True, {'run_state': 'closing', 'queued_plan': 'P2'}, ('closing', 'withdrawn', True)),
    ('agent_ended', True, {'run_state': 'paused', 'queued_plan': 'P2'}, ('plan_replaced', 'withdrawn', True)),
    ('agent_ended', False, {'run_state': 'closing'}, ('off', 'refused', False)),
    ('closed', True, {}, ('closed', 'refused', True)), ('closed', False, {'run_state': 'paused'}, ('closed', 'refused', True)),
])
def test_what_a_person_decided_comes_first(cause, auto, fields, answer):
    w = worker(recovery=planned(cause))
    assert held(ask(policy.forbidden, state(w, **fields), w, auto)) == answer


QUESTION = {'id': 'Q1', 'plan': 'P1', 'action': 'M1A1'}


@pytest.mark.parametrize(('questions', 'qid'), [
    ([], None), ([QUESTION], 'Q1'), ([{**QUESTION, 'answer': 'Left'}], None), ([{**QUESTION, 'action': 'M1A2'}], None),
    ([{**QUESTION, 'plan': 'P0'}], None), ([{**QUESTION, 'answer': 'Left'}, {**QUESTION, 'id': 'Q2'}], 'Q2')])
def test_an_open_question_about_the_action_holds_it(questions, qid):
    hold = ask(policy.unanswered, worker(), questions)
    assert ask(policy.open_question, worker(), questions) == qid
    assert held(hold) == (('question', 'waiting', False) if qid else None) and (not hold or qid in hold.text)


def test_a_reached_budget_holds_it_and_is_told():
    assert ask(policy.over_budget, None) is None
    assert ask(policy.over_budget, 'P1 is exhausted') == policy.Hold('budget', 'P1 is exhausted', 'waiting', tell=True)


# ---------------------------------------------------------------------- an end not proven


@pytest.mark.parametrize(('found', 'due'), [
    (planned(), True), (planned(state='held', changed_at=NOW - 20, checked_at=NOW - 10), True),
    (planned(state='held', changed_at=NOW - 20, checked_at=NOW - 9), False),
    # Once a minute after five.
    (planned(state='held', changed_at=NOW - 300, checked_at=NOW - 59), False),
    (planned(state='held', changed_at=NOW - 300, checked_at=NOW - 60), True),
    (planned(state='waiting', changed_at=NOW, checked_at=NOW), True),
])
def test_a_missing_proof_is_looked_for_again(found, due):
    assert ask(policy.again, found, NOW) is due


@pytest.mark.parametrize(('fields', 'tell'), [({}, False), ({'changed_at': NOW - 59}, False), ({'changed_at': NOW - 60}, True)])
def test_a_proof_missing_for_a_minute_is_told_with_what_stands_against_it(fields, tell):
    hold = ask(policy.unproven, planned(**fields), 'make, PID 70', NOW)
    assert held(hold) == ('unproven', 'held', tell) and hold.text.endswith('could still write: make, PID 70')


# ---------------------------------------------------------------------- a usage limit


def limited(until, *, by_name=False, **fields):
    basis = {'choice': {'requested': {'tool': 'codex'} if by_name else {}}}
    return worker(selection_basis=basis, recovery=planned('quota', until=until, **fields))


@pytest.mark.parametrize(('w', 'answer'), [
    (limited(NOW + 60), ('limit', 'waiting', False)), (limited(NOW - 60), ('limit', 'waiting', False)),
    (limited(NOW + 6 * HOUR), ('limit', 'waiting', False)), (limited(NOW + 6 * HOUR + 1), None), (limited(NOW + 5 * DAY), None),
    (limited(None), ('no_reset_time', 'refused', False)),
    (limited(NOW + 5 * DAY, by_name=True), ('tool_named', 'held', True)),
    # A near end is waited for and an unknown one asked about, whoever named the tool.
    (limited(NOW + 60, by_name=True), ('limit', 'waiting', False)), (limited(None, by_name=True), ('no_reset_time', 'refused', False)),
    # Once it is being ended there is no way back.
    (limited(NOW + 60, state='stopping'), None), (limited(None, state='stopping'), None),
    (limited(NOW + 5 * DAY, by_name=True, state='stopping'), None),
])
def test_a_limit_is_waited_for_or_left(w, answer):
    assert held(ask(policy.waits_for_limit, state(w), w, NOW)) == answer


@pytest.mark.parametrize(('chain', 'named'), [
    ([{}], False), ([{'choice': {'requested': {'tool': 'codex'}}}], True), ([{'choice': {'requested': {}}}], False),
    # A replacement keeps what was asked of the first attempt; a choice of its own comes first.
    ([{}, {'choice': {'requested': {'tool': 'codex'}}}], True),
    ([{'choice': {'requested': {}}}, {'choice': {'requested': {'tool': 'codex'}}}], False),
])
def test_a_tool_asked_for_by_name_is_known_through_replacements(chain, named):
    attempts = [worker(f'W{n}', selection_basis=basis, replaces=f'W{n + 1}') for n, basis in enumerate(chain)]
    assert ask(policy.named, state(*attempts), attempts[0]) is named


def test_a_tool_is_chosen_only_by_quota_read_lately():
    assert [ask(policy.readable, age) for age in (-1, 0, 599, 600)] == [False, True, True, False]
    assert held(ask(policy.unread, planned('quota', until=NOW + 5 * DAY))) == ('reading_quota', 'waiting', False)
    assert ask(policy.unread, planned('quota', state='stopping')) is policy.STAY


@pytest.mark.parametrize(('tool', 'verdict', 'why'), [
    ('claude', {'state': 'known'}, None), ('claude', {'state': 'unknown'}, 'claude is unknown'),
    ('claude', {'state': 'unavailable'}, 'claude is unavailable'), ('claude', {'state': 'excluded'}, 'claude is excluded'),
    ('claude', None, 'claude is not measured'), ('codex', {'state': 'known'}, 'codex is known')])
def test_only_another_tool_with_measured_room_will_do(tool, verdict, why):
    selection = {'tool': tool, 'basis': {'providers': {tool: verdict} if verdict else {}}}
    assert ask(policy.no_room, worker(), selection) == why


def test_without_such_a_tool_it_waits_asks_and_looks_again_after_a_minute():
    until = NOW + 5 * DAY
    hold = ask(policy.nowhere, planned('quota', until=until), 'claude is unknown')
    assert held(hold) == ('no_other_tool', 'held', True) and 'claude is unknown' in hold.text and clock(until) in hold.text
    found = planned('quota', because='no_other_tool')
    assert ask(policy.looked_elsewhere, {**found, 'checked_at': NOW - 59}, NOW)
    assert not ask(policy.looked_elsewhere, {**found, 'checked_at': NOW - 60}, NOW)
    assert not ask(policy.looked_elsewhere, {**found, 'because': 'limit', 'checked_at': NOW}, NOW)


@pytest.mark.parametrize(('changed', 'checked', 'told', 'due', 'tell'), [
    (0, None, [], True, False), (30, 5, [], False, False), (30, 10, [], True, False), (60, 10, [], True, True),
    (90, 10, ['unproven'], True, False)])
def test_ending_the_old_attempt_is_tried_again_and_told_once(changed, checked, told, due, tell):
    found = planned('quota', state='stopping', changed_at=NOW - changed, told=told,
                    **({} if checked is None else {'checked_at': NOW - checked}))
    assert (ask(policy.stop_due, found, NOW), ask(policy.stop_told, found, NOW)) == (due, tell)


def resumes(count):
    return [{'how': 'resumed', 'auto': False}] * count


@pytest.mark.parametrize(('found', 'detail', 'auto', 'fields', 'before', 'step', 'said'), [
    ({}, 'working', True, {}, 0, 'resumed', None), ({}, 'background', False, {'run_state': 'paused'}, 9, 'resumed', None),
    # A minute after the later of its reset and when it was seen to be over.
    ({}, 'idle', True, {}, 0, 'wait', None), ({'over_at': NOW - 59}, 'idle', True, {}, 0, 'wait', None),
    ({'over_at': NOW - 90, 'until': NOW - 59}, 'idle', True, {}, 0, 'wait', None),
    ({'over_at': NOW - 60, 'until': NOW - 90}, 'idle', True, {}, 0, 'tell', None),
    ({'over_at': NOW - 60, 'until': None}, 'idle', True, {}, 4, 'tell', None),
    ({'over_at': NOW - 60}, 'idle', True, {}, 5, 'leave', 'it was told 5 times already'),
    ({'over_at': NOW - 60}, 'idle', False, {}, 0, 'leave', 'automatic recovery is off'),
    ({'over_at': NOW - 60}, 'idle', True, {'run_state': 'closing'}, 0, 'leave', 'the project is closing'),
    ({'over_at': NOW - 60}, 'idle', True, {'queued_plan': 'P2'}, 0, 'leave', 'a new plan is waiting for running work to end'),
    ({'over_at': NOW - 60}, 'idle', False, {'run_state': 'paused'}, 5, 'hold', policy.Hold('paused', 'the plan is paused', 'waiting')),
])
def test_going_on_after_a_limit(found, detail, auto, fields, before, step, said):
    w = worker(recovery=planned('quota', **found), recoveries=resumes(before))
    assert ask(policy.limit_over, state(w, **fields), w, seen('active', detail), auto, NOW) == (step, said)


@pytest.mark.parametrize(('message', 'at', 'came'), [
    ({'state': 'queued'}, NOW - 599, 'waiting'), ({'state': 'queued'}, NOW - 600, 'stuck'), ({'state': 'sent'}, NOW, 'over'),
    ({'state': 'dropped'}, 0, 'over'), ({}, NOW, 'over')])
def test_a_message_to_go_on_which_stays_behind_a_draft_or_a_dialog(message, at, came):
    assert ask(policy.told_to_go_on, message, at, NOW) == came


# ---------------------------------------------------------------------- one writer, and by hand

AGENT = {'code': 'agent', 'text': 'its agent, PID 9, still runs', 'pid': 9}
MAKE = {'code': 'process', 'text': 'make, PID 70', 'pid': 70, 'started': 5}
NODE = {'code': 'process', 'text': 'node, PID 71', 'pid': 71, 'started': 6}


@pytest.mark.parametrize(('old', 'before', 'why'), [
    (worker('W1', status='replaced', stopped=True), True, None),
    (worker('W1', status='failed', launch='starting'), True, 'launching'),
    (worker('W1', status='replaced'), True, 'not_stopped'),
    (worker('W1', status='replaced', stopped=False, stop_error='tmux'), True, 'not_stopped'),
    (worker('W1'), False, 'not_stopped'), (worker('W1', status='replaced', action='M1A2'), False, 'not_stopped'),
    (worker('W1', status='replaced', plan='P0'), False, 'not_stopped'),
])
def test_an_earlier_attempt_which_is_not_over_holds_a_launch(old, before, why):
    assert ask(policy.came_before, worker('W2', launch='queued'), old) is before
    found = ask(policy.not_over, old)
    assert (found and found[0]) == why


@pytest.mark.parametrize(('new', 'proof', 'accepted', 'against'), [
    ({}, Proof(), None, None), ({}, Proof(running=[MAKE]), None, 'make, PID 70'),
    # "Cannot tell" holds only a recovery's replacement, which nobody looked at.
    ({}, Proof(unsure=[NODE]), None, None), ({'recovered_from': 'W1'}, Proof(unsure=[NODE]), None, 'node, PID 71'),
    ({'recovered_from': 'W1'}, Proof(running=[MAKE], unsure=[NODE]), None, 'make, PID 70; node, PID 71'),
    # The owner's statement covers what was shown, and nothing which came later.
    ({'recovered_from': 'W1'}, Proof(running=[MAKE], unsure=[NODE]), [MAKE, NODE], None),
    ({'recovered_from': 'W1'}, Proof(running=[{**MAKE, 'started': 8}]), [MAKE], 'make, PID 70'),
])
def test_what_an_earlier_attempt_left_holds_a_launch(new, proof, accepted, against):
    old = worker('W1', status='replaced', **({'end_statement': {'accepted': accepted}} if accepted else {}))
    found = ask(policy.left_writing, worker('W2', **new), old, proof)
    assert found == (against and ('remains', f'W1 left something which could still write: {against}'))


@pytest.mark.parametrize(('proof', 'ended', 'token', 'said'), [
    (Proof(), None, None, None), (Proof(), 'I saw it end', 'any', None),
    (Proof(running=[AGENT]), None, None, 'still runs, so nothing takes its place'),
    (Proof(running=[AGENT]), 'I saw it end', True, 'still runs, so nothing takes its place'),
    (Proof(unsure=[NODE]), None, None, 'cannot show that W1 has ended'),
    (Proof(unsure=[NODE]), 'That node is mine', True, None),
    (Proof(unsure=[NODE]), 'That node is mine', 'older', 'changed since it was inspected'),
])
def test_by_hand_it_takes_a_proof_or_a_statement_about_what_was_shown(proof, ended, token, said):
    w = worker()
    found = ask(policy.refusal, w, proof, ended, proof.token(w) if token is True else token)
    assert found is None if said is None else said in found
    assert ('--seen' in ask(policy.recover_command, w, proof)) is not proof.proven


# ---------------------------------------------------------------------- what is told


@pytest.mark.parametrize(('health', 'auto', 'done', 'closed', 'says'), [
    (seen('disconnected'), True, 0, False, 'replaces it by itself'), (seen('disconnected'), True, 1, False, 'replaces it by itself'),
    (seen('disconnected'), True, 2, False, None), (seen('disconnected'), False, 0, False, None),
    (seen('disconnected'), True, 0, True, None),
    (seen('quota_exhausted', resets_at=NOW + 60), True, 2, False, 'waits and then tells it to go on'),
    (seen('quota_exhausted', resets_at=NOW + 5 * DAY), True, 0, False, 'moves the work to another allowed tool'),
    (seen('quota_exhausted', resets_at=None), True, 0, False, 'decide whether to wait'),
    (seen('quota_exhausted', resets_at=NOW + 60), False, 0, False, None),
    (seen('waiting_permission'), True, 0, False, None), (seen('possibly_stalled'), True, 0, False, None),
])
def test_advice_promises_only_what_relay_does(health, auto, done, closed, says):
    w = worker()
    replaced = ask(policy.will_replace, health, auto, done) and not closed
    text, commands = ask(policy.advice, w, health, auto, replaced, NOW), ask(policy.commands, w)
    assert text.endswith(commands) and 'fox inspect W1' in commands and 'fox give-up M1A1' in commands
    assert text == commands if says is None else says in text


@pytest.mark.parametrize(('fields', 'auto', 'done', 'says'), [
    ({}, True, 0, 'in about 60 s (automatic recovery 1 of 2)'), ({}, True, 1, 'in about 300 s (automatic recovery 2 of 2)'),
    ({}, True, 2, None), ({}, False, 0, None), ({'coordinator': 'paxton'}, True, 0, None), ({'action': None}, True, 0, None),
    ({'launch_failure': {'reason': 'tool_missing', 'confirmed': True}}, True, 0, None),
    ({'launch_failure': {'reason': 'shell_not_ready', 'confirmed': False}}, True, 0, None),
])
def test_a_failed_launch_says_when_it_is_tried_again(fields, auto, done, says):
    found = ask(policy.launch_advice, {**failed(), **fields}, auto, done, 'agentop relay fox relaunch M1A1')
    assert found is None if says is None else says in found and '`agentop relay fox relaunch M1A1` does it now' in found
