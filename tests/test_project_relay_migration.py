import json
from importlib import import_module

import pytest
from test_project_relay import local, publish, relay_command  # noqa: F401 (a fixture)

from agentop import coordinator
from agentop.core import Projects, ProjectState
from agentop.core import records as registry
from agentop.plugins.projects import track
from agentop.results import OpsError

migration = import_module('agentop.plugins.project-relay.migration')
relay = import_module('agentop.plugins.project-relay.relay')
SELECTIONS = {'paxton': {'tool': 'codex', 'model': None}, 'fox': {'tool': 'claude', 'model': None}}


def closed_legacy(local):
    local.set_flags(**{'project-relay': True})
    project = Projects.create('pilot', owner='projects', instructions='Keep the owner constraints.')
    coordinator.write_instructions(project)
    folder = Projects.folder('pilot')
    (folder / 'AGENTS.md').write_text((folder / 'AGENTS.md').read_text() + '\nUse the owner style guide.\n')
    (folder / 'brief.md').write_text('A preserved project brief.\n')
    (folder / 'code/repository').mkdir()
    (folder / 'code/repository/source.txt').write_text('Source content.\n')
    registry.upsert_session('old-coordinator', {'project': 'pilot', 'managed': True, 'tool': 'codex',
                                              'display_name': 'Coordinator', 'status': 'exited'})
    Projects.get('pilot').set_layout({'version': 1, 'mid-panel': {
        'left': {'open': True, 'tabs': [{'id': 'coord', 'content': {
            'kind': 'plugin', 'plugin': 'projects', 'view': 'coordinator', 'key': 'pilot'}}]},
        'right': {'open': False, 'tabs': [{'id': 'progress', 'content': {
            'kind': 'plugin', 'plugin': 'projects', 'view': 'progress', 'key': 'pilot'}}]},
    }})
    track.mark('pilot', 'closed', 'Coordinator')
    Projects.get('pilot').close(while_running=True)
    return folder


def test_migration_preserves_context_history_and_legacy_plans_and_opens_only_paxton(local):
    folder = closed_legacy(local)
    instructions = (folder / 'AGENTS.md').read_bytes()
    plan = (folder / 'track/1/PLAN.md').read_bytes()
    old_record = registry.load(closed=True)['sessions']['old-coordinator']
    before = len(local.launches)
    assert [p['name'] for p in migration.closed_projects()] == ['pilot']
    assert len(local.launches) == before
    result = migration.migrate('pilot', SELECTIONS)
    assert Projects.get('pilot').owner == coordinator.RELAY
    assert Projects.get('pilot').settings == SELECTIONS
    assert Projects.list(owner='projects', state=ProjectState.CLOSED) == []
    assert migration.closed_projects() == []
    assert [r.role for r in local.launches] == ['Paxton']
    assert result['paxton_session'] in local.live
    data = relay.state('pilot')
    assert data['run_state'] == 'idle' and data['approved_revision'] is None
    assert data['initial_generation'] == 2
    assert (folder / '.project/legacy-projects/AGENTS.md').read_bytes() == instructions
    assert 'agentop coordinator yield' not in (folder / 'AGENTS.md').read_text()
    assert 'Read the preserved project instructions' in local.prompts[result['paxton_session']]
    assert (folder / 'brief.md').read_text() == 'A preserved project brief.\n'
    assert (folder / 'code/repository/source.txt').read_text() == 'Source content.\n'
    assert registry.load()['sessions']['old-coordinator'] == {**old_record, 'project': 'pilot'}
    layout = Projects.get('pilot').layout()
    assert layout['mid-panel']['left']['tabs'][0]['content']['plugin'] == coordinator.RELAY
    assert not layout['mid-panel']['right']['open']
    assert migration.migrate('pilot', SELECTIONS)['paxton_session'] == result['paxton_session']
    assert len(local.launches) == 1
    local.here.session = result['paxton_session']
    document = {'schema_version': 1, 'direction': 'Continue with a new Relay plan', 'milestones': [
        {'title': 'Next step', 'actions': [{'title': 'Check preserved work', 'goal': 'Verify it', 'acceptance': ['Verified']}]}]}
    _, _, approved = publish(local, document, 'none', 'initial')
    assert approved['published_revision'] == 'P2R1'
    assert (folder / 'track/1/PLAN.md').read_bytes() == plan
    assert (folder / 'track/2/PLAN.md').exists()
    assert [r.role for r in local.launches] == ['Paxton']
    assert relay_command(local, 'status')['run_state'] == 'idle'


def test_migration_recognizes_old_folders_and_invalid_tools_do_not_change_them(local):
    folder = closed_legacy(local)
    (folder / '.project/closed.json').unlink()
    original = (folder / 'AGENTS.md').read_bytes()
    with pytest.raises(ValueError, match='not installed'):
        migration.migrate('pilot', {**SELECTIONS, 'fox': {'tool': 'antigravity', 'model': None}})
    assert not Projects.exists('pilot')
    assert not (folder / '.project/relay.json').exists()
    assert (folder / 'AGENTS.md').read_bytes() == original
    migration.migrate('pilot', SELECTIONS)
    assert Projects.get('pilot').record['migration']['from'] == 'projects'


def test_migration_refuses_other_owners_open_projects_and_unresolved_tasks(local):
    Projects.create('dialogue', owner='dialogue')
    Projects.get('dialogue').close(while_running=True)
    with pytest.raises(relay.Conflict, match='No such closed'):
        migration.migrate('dialogue', SELECTIONS)
    Projects.create('open', owner='projects')
    with pytest.raises(relay.Conflict, match='Only closed'):
        migration.migrate('open', SELECTIONS)
    folder = closed_legacy(local)
    (folder / '.project/tasks.json').write_text(json.dumps({'tasks': [{'id': 'old', 'status': 'open'}]}))
    with pytest.raises(relay.Conflict, match='open tasks'):
        migration.migrate('pilot', SELECTIONS)
    assert not Projects.exists('pilot')
    assert not (folder / '.project/relay.json').exists()


def test_migration_refuses_live_sessions_hidden_by_legacy_close(local):
    closed_legacy(local)
    local.live['old-coordinator'] = 0
    assert 'old-coordinator' not in registry.load()['sessions']
    with pytest.raises(relay.Conflict, match='running sessions'):
        migration.migrate('pilot', SELECTIONS)
    assert not Projects.exists('pilot')


def test_failed_paxton_start_can_be_retried_without_overwriting_legacy_backup(local):
    folder = closed_legacy(local)
    original = (folder / 'AGENTS.md').read_bytes()
    local.here.fail_prompt = True
    with pytest.raises(OpsError, match='simulated missing prompt'):
        migration.migrate('pilot', SELECTIONS)
    assert Projects.get('pilot').owner == coordinator.RELAY
    local.live.clear()
    local.here.fail_prompt = False
    recovered = migration.migrate('pilot', SELECTIONS)
    assert recovered['paxton_session'] in local.live
    assert (folder / '.project/legacy-projects/AGENTS.md').read_bytes() == original
    with pytest.raises(relay.Conflict, match='different tool/model'):
        migration.migrate('pilot', {**SELECTIONS, 'fox': {'tool': 'codex', 'model': None}})
