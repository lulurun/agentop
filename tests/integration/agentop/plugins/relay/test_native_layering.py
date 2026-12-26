"""The session harness stands alone, and Relay's shipped guidance describes coordination without adding restrictions."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentop.plugins.relay import engine, role_instructions
from tests.support.boundaries import check_unresolved, ratchet, within
from tests.support.imports import scan
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

SRC = Path(__file__).resolve().parents[5] / 'src' / 'agentop'
HARNESS = ('core', 'harnesses', 'ops.py')
# Found by the dependency scan of M1A1: loads by name which the older check, of import statements only, did not see.
# ops asks Relay, for a Relay project alone, about its provider policy and pending input. It only shrinks.
FOUND_BY_NEW_SCAN = {
    ('agentop.ops', 'agentop.plugins.relay.providers'),
    ('agentop.ops', 'agentop.plugins.relay.relay'),
}
# The clear helper loads the guard its job names, which a plugin wrote; core's loader is reviewed in test_boundaries.
FOUND_BY_NEW_SCAN_UNRESOLVED = [('agentop.core', 'importlib.import_module(module)'),
                                ('agentop.ops', 'importlib.import_module(module)')]
# Phrases of the removed sandbox, approval layer and role bans, in any shipped template.
REMOVED_PHRASES = (
    'never write the code, document or fix yourself', 'Workers do all the work', 'Workers run in a sandbox',
    'Every Worker runs protected', 'OS sandbox', 'unsandboxed', 'keeps the sandbox', 'relay owner approve', 'relay owner attach',
    'owner detach PATH', 'Never run any owner command', 'never start an unprotected session', 'worker effect',
    'Never kill a Worker by process name', 'no ambient variables or network', 'Load no role skill',
    'do not coordinate', 'no other role skill', 'do not act as a coordinator', 'Fox cannot loosen',
    'Never run code a Worker wrote', 'Coordinators never run Worker-written code', 'Never edit', 'Do not edit them',
    'never the HTTP API', 'Do not switch Workers to evade', 'requested` grant', 'brokers provider access',
    'headless', 'inbox',
)


def harness_files():
    for part in HARNESS:
        path = SRC / part
        yield from [path] if path.is_file() else sorted(path.rglob('*.py'))


def test_the_harness_imports_nothing_from_relay_or_any_plugin():
    tree = scan(SRC)
    packages = tuple('agentop.' + part.removesuffix('.py') for part in HARNESS)
    plugins = {(i.source, i.target) for i in tree.imports
               if i.kind in ('static', 'dynamic') and any(within(i.source, p) for p in packages)
               and 'plugins' in i.target.split('.')}
    ratchet(plugins, FOUND_BY_NEW_SCAN, 'The harness imports a plugin', 'No longer imported; take them off the list')
    check_unresolved(tree, packages, FOUND_BY_NEW_SCAN_UNRESOLVED)
    probe = ('import sys, agentop.ops, agentop.core, agentop.harnesses; '
             'print(sorted(m for m in sys.modules if m.startswith("agentop.plugin")))')
    loaded = subprocess.run([sys.executable, '-c', probe],
                            capture_output=True, text=True, check=True).stdout
    assert loaded.strip() == '[]'


# Relay concerns which must not be in the harness: quota and budget logic, provider selection, Relay records.
HARNESS_FORBIDDEN = ('quota_reading', 'QuotaReading', 'quota_probe', 'budget', 'chooser', 'select_provider',
                     'guard_request', 'guard_role', 'clear_requested', "'workers'", '"workers"', 'coordinator')


def test_the_harness_holds_no_quota_budget_selection_or_relay_record_logic():
    assert not (SRC / 'harnesses' / 'quota_probe.py').exists()
    for path in harness_files():
        text = path.read_text()
        assert not [word for word in HARNESS_FORBIDDEN if word in text], path


def test_the_harness_offers_start_send_read_and_stop():
    from agentop import ops
    from agentop.core import Session, read_conversation
    assert callable(ops.start) and callable(ops.stop_session) and callable(read_conversation)
    assert callable(Session.send) and callable(Session.messages)


def shipped_templates(folder):
    texts = {name: (folder / name).read_text() for name in role_instructions.bundle()}
    texts['RULES'] = role_instructions.RULES
    for role in role_instructions.FILES:
        texts[role] = role_instructions.body(role)
    return texts


def test_shipped_templates_carry_none_of_the_removed_restrictions(local):
    p = pilot(local, count=1)
    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Do it')
    from agentop.plugins.relay import delivery
    delivery.tick('pilot')
    session = engine.load('pilot')['workers']['W1']['session']
    texts = {**shipped_templates(p.folder), 'worker brief': '\n'.join(local.messages[session])}
    for name, text in texts.items():
        flat = ' '.join(text.split())
        for phrase in REMOVED_PHRASES:
            assert phrase.lower() not in flat.lower(), (name, phrase)
    assert 'Relay adds no restriction of its own' in ' '.join(texts['RULES'].split())
    for role in role_instructions.FILES:
        assert "owner's" in texts[role] and 'Relay adds no sandbox' in texts[role]


ROLE_GATE_PHRASES = (
    "commands are refused from any other agent session", 'role commands refuse', 'refuse other managed sessions',
    'only fox may', 'only paxton may', 'workers do not read each other',
)


def test_relay_docs_describe_no_removed_role_gate():
    docs = SRC.parents[1] / 'docs'
    for name in ('0_13_01_relay.md', '0_08_cli.md', '0_06_security.md'):
        flat = ' '.join((docs / name).read_text().split()).lower()
        for phrase in ROLE_GATE_PHRASES:
            assert phrase not in flat, (name, phrase)
    assert "not gated by the caller's role" in ' '.join((docs / '0_13_01_relay.md').read_text().split())


@pytest.mark.parametrize('caller', ['paxton', 'fox', 'worker', 'external'])
def test_cli_commands_run_from_any_session_of_the_project(local, caller):
    """No command checks which role the caller has; only state decides."""
    p = pilot(local, count=2)
    local.here.session = p.fox
    wid = relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Do it', '--tool', 'codex')['worker']
    from agentop.plugins.relay import delivery
    delivery.tick('pilot')
    session = engine.load('pilot')['workers'][wid]['session']
    local.here.session = {'paxton': p.paxton, 'fox': p.fox, 'worker': session, 'external': None}[caller]
    scope = ('--project', 'pilot') if caller == 'external' else ()
    relay_command(local, 'worker', 'tail', wid, *scope)
    relay_command(local, 'fox', 'steer', 'M1A1', '--text', 'Look again', *scope)
    relay_command(local, 'fox', 'run-script', 'M1A1', *scope, '--cmd', sys.executable, '-c', 'pass')
    relay_command(local, 'paxton', 'append', 'M1', '--title', 'More', '--goal', 'g', '--accept', 'a', *scope)
    relay_command(local, 'fox', 'execute', 'M1A2', '--brief', 'Do it', '--tool', 'claude', *scope)
    relay_command(local, 'fox', 'stop-worker', wid, '--reason', 'enough', *scope)
    assert engine.load('pilot')['workers'][wid]['stopped']


def test_the_deferred_clear_guard_is_relays_and_counts_only_its_coordinators_open_workers(tmp_path):
    from agentop.plugins.relay import delivery
    records = tmp_path / 'relay.json'

    def guard(data, **args):
        records.write_text(json.dumps(data))
        return delivery.clear_guard('fox-1', file=str(records), **args)

    assert guard({'workers': {}})
    assert not guard({'workers': {'W1': {'status': 'open'}}})
    assert guard({'workers': {'X': {'status': 'open', 'coordinator': 'paxton'}}}, role='fox')
    assert not guard({'workers': {'X': {'status': 'open', 'coordinator': 'fox'}}}, role='fox')
    for invalid in (None, {'storage': 'pointer'}, {'workers': []}, {'workers': {'W1': {}}}):
        assert not guard(invalid)
    roles = {'fox': {'session': 'fox-1', 'generation': 'g'}}
    clear = {'id': 'c1', 'session': 'fox-1', 'generation': 'g'}
    assert guard({'workers': {}, 'roles': roles, 'clear_requested': clear}, role='fox', request='c1')
    assert not guard({'workers': {}, 'roles': roles, 'clear_requested': clear}, role='fox', request='c2')
    assert not guard({'workers': {}, 'roles': roles, 'clear_requested': {**clear, 'generation': 'h'}},
                     role='fox', request='c1')
    assert not delivery.clear_guard('fox-1', file=str(tmp_path / 'missing.json'))


def test_a_fresh_cli_process_loads_the_relay_commands(tmp_path):
    """The CLI imports cli.py without the plugin's __init__.py, so in an order no in-process test has."""
    (tmp_path / 'state').mkdir()
    (tmp_path / 'state/plugins.json').write_text('{"relay": {"enabled": true}}')
    ran = subprocess.run([sys.executable, '-m', 'agentop.cli', 'relay', 'status', '--project', 'none'],
                         env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path), 'HOME': str(tmp_path),
                              'AGENTOP_HOME': str(tmp_path), 'AGENTOP_TMUX_SOCKET': 'agentop-test-no-server', 'TMUX': ''},
                         capture_output=True, text=True, check=False)
    assert 'none is not a Relay project' in ran.stdout + ran.stderr
