"""Workers are native interactive sessions of their CLI: start, steer, read, stop, with optional owner controls."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from agentop import harnesses
from agentop.core import Projects
from agentop.plugins.relay import budget, delivery, engine, relay
from tests.support.fixtures import catalogue_from_path
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

# The interactive launch of each tool as e17cea5 built it, before the Worker sandbox existed.
E17CEA5_LAUNCH = {
    'claude': 'claude --dangerously-skip-permissions --model sonnet',
    'codex': 'codex --dangerously-bypass-hook-trust --dangerously-bypass-approvals-and-sandbox --model sonnet',
    'antigravity': 'agy --dangerously-skip-permissions --model sonnet',
}
SANDBOX_TOOLS = ('bwrap', 'sandbox-exec')


def git_only_path(local, monkeypatch):
    """PATH with the fake CLIs and Git, and no sandbox program."""
    tools = local.root / 'git-bin'
    tools.mkdir(exist_ok=True)
    (tools / 'git').symlink_to(shutil.which('git', path='/usr/bin:/bin:/usr/local/bin'))
    monkeypatch.setenv('PATH', f'{local.root / "bin"}:{tools}')
    assert not any(shutil.which(name) for name in SANDBOX_TOOLS)


def install_antigravity(local):
    binary = local.root / 'bin' / 'missing-antigravity-relay-test'
    binary.write_text('#!/bin/sh\nexit 99\n')
    binary.chmod(0o755)
    catalogue_from_path(harnesses.AGENTS)


def execute(local, p, *args, tool='codex', session=None, code=0):
    local.here.session = session or p.fox
    return relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Work', '--tool', tool, *args, code=code)


@pytest.mark.parametrize('tool', sorted(E17CEA5_LAUNCH))
def test_interactive_launch_is_the_native_command_unchanged_since_e17cea5(tool, monkeypatch):
    agent = harnesses.get_agent(tool)
    monkeypatch.setattr(agent, '_dir_flag', lambda: '', raising=False)
    params = relay.start_params({'model': 'sonnet'})
    assert agent._build_cmd(agent.launch_cmd, params) == E17CEA5_LAUNCH[tool]
    # The owner's choice of no subagents adds only the tool's own option for it; nothing else changes.
    if agent.can_disable_subagents:
        off = agent._build_cmd(agent.launch_cmd, {**params, 'no_subagents': True})
        assert off == f'{E17CEA5_LAUNCH[tool]} {agent.no_subagents_flags}'
        assert 'sandbox' not in agent.no_subagents_flags and 'approval' not in agent.no_subagents_flags


@pytest.mark.parametrize('tool', ['codex', 'claude', 'antigravity'])
@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_workers_of_every_tool_start_as_native_sessions_without_sandbox_programs(local, monkeypatch, tool, platform):
    git_only_path(local, monkeypatch)
    install_antigravity(local)
    monkeypatch.setattr(sys, 'platform', platform)
    p = pilot(local)
    wid = execute(local, p, tool=tool)['worker']
    delivery.tick('pilot')
    worker = engine.load('pilot')['workers'][wid]
    launch = local.launches[-1]
    assert worker['launch'] == 'started' and launch.tool == tool and launch.name == worker['session']
    # Relay hands the session no environment, home or config of its own: it runs with the owner's sign-in.
    assert launch.params == relay.start_params({'model': worker['model']}) and launch.cwd == str(p.folder)
    assert 'controlled' not in worker and 'protection' not in worker
    assert any('You are Worker' in text for text in local.messages[worker['session']])


def test_no_subagents_and_worktree_start_the_interactive_session_in_its_checkout(local, monkeypatch):
    git_only_path(local, monkeypatch)
    p = pilot(local)
    repo = p.folder / 'code' / 'repo'
    repo.mkdir(parents=True)
    for command in (['init', '-q', '-b', 'main'], ['-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q',
                                                   '--allow-empty', '-m', 'base']):
        subprocess.run(['git', *command], cwd=repo, check=True)
    wid = execute(local, p, '--worktree', 'code/repo', '--no-subagents', tool='claude')['worker']
    delivery.tick('pilot')
    data = engine.load('pilot')
    tree = data['worktrees'][wid]
    launch = local.launches[-1]
    assert launch.cwd == tree['path'] and launch.params == {'model': launch.model, 'no_subagents': True}
    assert tree['state'] == 'ready' and (p.folder / 'relay-worktrees' / wid / '.git').is_file()
    assert 'worktree.created' in [e['kind'] for e in data['events']]
    assert subprocess.run(['git', 'symbolic-ref', '--short', 'HEAD'], cwd=tree['path'], capture_output=True, check=True,
                          text=True).stdout.strip() == tree['branch']
    # The Worker commits in its checkout; cleanup records the commit and removes the clean tree.
    subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '--allow-empty', '-m', 'work'],
                   cwd=tree['path'], check=True)
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'enough')
    for _ in range(2):
        delivery.tick('pilot')
    tree = engine.load('pilot')['worktrees'][wid]
    assert tree['state'] == 'removed' and tree['final_commit'] and not (p.folder / 'relay-worktrees' / wid).exists()
    head = subprocess.run(['git', 'rev-parse', tree['branch']], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()
    assert head == tree['final_commit']


def test_no_subagents_names_a_tool_without_that_option(local):
    install_antigravity(local)
    p = pilot(local)
    before = engine.load('pilot')
    refused = execute(local, p, '--no-subagents', tool='antigravity', code=3)
    assert 'no option to turn off subagents' in refused.err
    assert engine.load('pilot')['workers'] == before['workers']


def test_stop_worker_stops_the_exact_session_from_any_caller(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    local.here.session = p.paxton
    early = relay_command(local, 'fox', 'stop-worker', wid, '--reason', 'Before start')
    assert early['outcome'] == 'not-started' and not local.stops
    local.here.session = p.fox
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'stopped early')
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    local.here.session = p.paxton
    result = relay_command(local, 'fox', 'stop-worker', wid, '--reason', 'Wrong track')
    worker = engine.load('pilot')['workers'][wid]
    assert result['outcome'] == 'terminated' and local.stops == [session]
    assert worker['stopped'] and worker['launch'] == 'operator-stopped' and worker['status'] == 'open'


def test_tail_reads_the_session_conversation_and_changes_nothing(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    local.record(session, 'assistant says \x1b[31mred\x1b[0m')
    path = Projects.meta_dir('pilot') / 'relay.json'
    before = path.read_bytes()
    local.here.session = session  # A Worker may read too: nothing is gated by role.
    view = relay_command(local, 'worker', 'tail', wid, '--lines', '1')
    assert view['read_only'] and view['source'] == 'live session' and view['worker'] == wid
    assert len(view['lines']) == 1 and 'red' in view['lines'][0] and all(c.isprintable() for c in view['lines'][0])
    assert view['warnings'] == ['truncated: only the last 1 messages are shown']
    assert path.read_bytes() == before


def test_tail_marks_a_long_message_it_cuts(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    local.record(session, 'x' * 600 + 'END')
    view = relay_command(local, 'worker', 'tail', wid, '--lines', '1')
    line, = view['lines']
    assert 'END' not in line
    assert '[cut: ' in line and '--raw shows the whole message' in line
    whole, = relay_command(local, 'worker', 'tail', wid, '--lines', '1', '--raw')['lines']
    assert whole.endswith('x' * 600 + 'END') and '[cut' not in whole


@pytest.mark.parametrize('mode', ['stop-after-observation', 'observation-only'])
def test_an_owner_budget_stops_the_session_once_observed_usage_reaches_it(local, monkeypatch, mode):
    p = pilot(local)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--action', 'M1A1', '--limit', '100', '--mode', mode)
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    monkeypatch.setattr(budget, 'coverage', lambda data, pid, aid=None: (130, 1))
    delivery.tick('pilot')
    data = engine.load('pilot')
    worker = data['workers'][wid]
    if mode == 'observation-only':
        assert not local.stops and 'budget_stop' not in worker
        return
    assert local.stops == [session] and worker['launch'] == 'budget-stopped' and worker['stopped']
    stop = worker['budget_stop']
    assert (stop['observed'], stop['limit'], stop['overshoot_lower_bound'], stop['unknown']) == (130, 100, 30, 1)
    assert {'budget.exhausted', 'worker.stopped'} <= {e['kind'] for e in data['events']}
    assert any(f'{wid} was stopped' in m['text'] for m in data['messages'].values() if m['target'] == 'fox')
    delivery.tick('pilot')
    assert local.stops == [session]
    local.here.session = p.fox
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'over budget')
    assert 'exhausted' in execute(local, p, code=3).err


def test_strict_budgets_are_refused_at_admission(local):
    p = pilot(local)
    local.here.session = p.paxton
    relay_command(local, 'paxton', 'budget', '--plan', 'P1', '--limit', '100', '--mode', 'strict')
    assert 'Strict budgets' in execute(local, p, code=3).err


def legacy_state(p):
    """Records the removed sandbox, grant broker and headless runtime left in a project."""
    data = engine.load('pilot')
    worker = data['workers']['W1']
    worker.update(controlled=True, launch='controlled-queued',
                  protection={'version': 2, 'platform': 'linux-bwrap', 'tool': 'codex'})
    worker['rounds'][0].update(reservation='a' * 32, reported_at=2.0)
    base = {'project': 'pilot', 'plan': 'P1', 'action': 'M1A1', 'worker': 'W1', 'round': 1, 'created_at': 1.0,
            'amounts': {}, 'stale_seconds': 60}
    data['supervised'] = {'a' * 32: {'id': 'a' * 32, **base, 'state': 'reserved'},
                          'b' * 32: {'id': 'b' * 32, **base, 'state': 'settled'}}
    grant = {'operation': 'git-push', 'argv': ['git', 'push'], 'digest': 'd' * 64, 'requested_at': 1.0}
    data['grants'] = {'G1': {'id': 'G1', **grant, 'state': 'requested'},
                      'G2': {'id': 'G2', **grant, 'state': 'issued', 'expires_at': 9e9, 'execution_id': 'e'},
                      'G3': {'id': 'G3', **grant, 'state': 'used', 'used_at': 2.0}}
    data['work_areas'] = [{'path': str(p.folder.parent), 'mode': 'ro', 'at': 1.0}]
    engine.save('pilot', data)


def test_legacy_sandbox_records_stay_readable_and_nothing_pending_runs(local, monkeypatch):
    p = pilot(local)
    execute(local, p)
    legacy_state(p)
    launches = len(local.launches)
    delivery.tick('pilot')
    data = engine.load('pilot')
    assert len(local.launches) == launches and not local.stops
    assert [data['grants'][g]['state'] for g in ('G1', 'G2', 'G3')] == ['retired', 'retired', 'used']
    assert data['grants']['G2']['retired']['from'] == 'issued' and data['grants']['G2']['execution_id'] == 'e'
    assert data['supervised']['a' * 32]['state'] == 'rejected'
    assert data['supervised']['a' * 32]['retired']['from'] == 'reserved'
    assert data['supervised']['b' * 32]['state'] == 'settled'
    worker = data['workers']['W1']
    assert worker['launch'] == 'legacy-retired' and worker['stopped'] and worker['protection']['platform'] == 'linux-bwrap'
    kinds = [e['kind'] for e in data['events']]
    assert kinds.count('grant.retired') == 2 and 'grant.executed' not in kinds and 'worker.legacy-retired' in kinds
    delivery.tick('pilot')
    assert engine.load('pilot')['events'] == data['events']

    local.here.session = p.fox
    history = relay_command(local, 'status', '--history')
    assert [g['id'] for g in history['legacy']['grants']] == ['G1', 'G2', 'G3']
    assert history['legacy']['work_areas'] == data['work_areas'] and history['legacy']['headless_workers'] == ['W1']
    assert relay_command(local, 'status', 'G1')['record']['state'] == 'retired'
    # Storage cutover and rollback keep these records as they are.
    before = engine.load('pilot')
    relay_command(local, 'migrate-storage', '--project', 'pilot', '--apply')
    relay_command(local, 'migrate-storage', '--project', 'pilot', '--rollback')
    after = engine.load('pilot')
    for section in ('grants', 'work_areas', 'supervised'):
        assert after[section] == before[section]
    assert after['workers']['W1'] == before['workers']['W1']
    refused = relay_command(local, 'fox', 'push-back', 'M1A1', '--gap', 'x', code=3)
    assert 'removed headless runtime' in refused.err
    relay_command(local, 'fox', 'give-up', 'M1A1', '--learned', 'legacy')
    assert engine.load('pilot')['workers']['W1']['status'] == 'failed'


def test_run_script_runs_on_the_host_with_a_record(local, monkeypatch):
    p = pilot(local)
    local.here.session = p.paxton
    result = relay_command(local, 'fox', 'run-script', 'M1A1', '--env', 'FOO=bar', '--cmd', '/bin/sh', '-c',
                           'echo "$HOME $FOO"; pwd > where')
    assert result['state'] == 'finished' and result['exit'] == 0 and not result['timed_out']
    assert result['stdout_tail'].strip() == f'{os.environ["HOME"]} bar'
    assert (p.folder / 'where').read_text().strip() == str(p.folder.resolve())
    assert result['hashes'] and result['stdout']['sha256'] and result['env'] == {'FOO': 'bar'}
    slow = relay_command(local, 'fox', 'run-script', 'M1A1', '--timeout', '1', '--cmd',
                         sys.executable, '-c', 'import time; time.sleep(30)')
    assert slow['timed_out'] and slow['exit'] is None
    data = json.loads((Projects.meta_dir('pilot') / 'relay.json').read_text())
    assert [s['state'] for s in data['scripts'].values()] == ['finished', 'finished']


def test_owner_answers_and_corrections_are_typed_into_the_current_worker_only(local):
    p = pilot(local)
    wid = execute(local, p)['worker']
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    other = relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'Other', '--tool', 'claude')['worker']
    delivery.tick('pilot')
    other_session = engine.load('pilot')['workers'][other]['session']
    question = relay_command(local, 'fox', 'confirm', '--question', 'Which format?', '--recommend', 'JSON',
                             '--action', 'M1A1')['id']
    local.here.session = p.paxton
    for answer in ('Use JSON', 'Use YAML instead'):
        relay_command(local, 'paxton', 'answer', question, answer, '--by', 'owner')
        for _ in range(3):
            local.signal(session, 'Stop')
            local.signal(other_session, 'Stop')
            delivery.tick('pilot')
    typed = [text for text in local.messages[session] if 'Use JSON' in text or 'Use YAML' in text]
    assert len(typed) == 2 and 'Use JSON' in typed[0] and 'Use YAML instead' in typed[1]
    assert 'replaces answer revision 1' in typed[1]
    assert not any('Use JSON' in text or 'YAML' in text for text in local.messages[other_session])
    kinds = [(e['kind'], e.get('worker')) for e in engine.load('pilot')['events']]
    assert kinds.count(('decision.forwarded', wid)) == 2 and ('decision.forwarded', other) not in kinds
