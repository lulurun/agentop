import asyncio
import json
import shutil
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_project_relay
from test_project_relay import (
    PAIR_ARGS,
    pilot,
    relay_command,
    served_after_startup,
    snapshot,
)

from agentop import coordinator, ops
from agentop.core import Project, Projects
from agentop.core import records as registry

local = test_project_relay.local

instructions = import_module('agentop.plugins.project-relay.role_instructions')
relay = import_module('agentop.plugins.project-relay.relay')


def create(local):
    local.set_flags(**{'project-relay': True})
    return relay_command(local, 'create', 'pilot', *PAIR_ARGS)


def test_skills_and_selector_exist_before_launch_and_startup_uses_the_same_body(local, monkeypatch):
    original = ops.start
    observed = []

    def launch(tool, cwd, short_name, params, **kwargs):
        folder = Path(cwd)
        for role, filename in instructions.FILES.items():
            assert (folder / filename).read_text().strip() == instructions.body(role)
            assert instructions.body(role) in (folder / 'AGENTS.md').read_text()
        selector = (folder / 'AGENTS.md').read_text()
        assert 'current_role' in selector
        assert 'token-saving optimization for Fox' in selector
        assert 'requires no acknowledgement from another role' in selector
        assert (folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'
        observed.append(short_name)
        return original(tool, cwd, short_name, params, **kwargs)

    monkeypatch.setattr(ops, 'start', launch)
    result = create(local)
    assert observed == ['Paxton']
    assert instructions.body('paxton') in local.prompts[result['paxton_session']]
    assert 'after /clear or context compaction' in local.prompts[result['paxton_session']]
    assert not local.clears


def test_clear_keeps_registered_role_and_workers_do_not_inherit_it(local):
    p = pilot(local, count=1)
    for role, session in [('paxton', p.paxton), ('fox', p.fox)]:
        local.here.session = session
        assert relay_command(local, 'status')['current_role'] == role
        local.confirm_clear(session)
        assert relay_command(local, 'status')['current_role'] == role
        assert instructions.body(role) in relay.orientation(Projects.find('pilot'), role)
    registry.upsert_session('lookalike', {'project': 'pilot', 'managed': True, 'tool': 'codex',
                                        'display_name': 'Paxton', 'status': 'running'})
    local.here.session = 'lookalike'
    assert relay_command(local, 'status')['current_role'] is None
    local.here.session = None
    assert relay_command(local, 'status', '--project', 'pilot')['current_role'] is None
    assert '`null`: you are a Worker' in (p.folder / 'AGENTS.md').read_text()


def test_legacy_owner_text_moves_to_existing_guide_without_loss(local):
    result = create(local)
    project = Projects.find('pilot')
    folder = Path(result['folder'])
    (folder / '.project' / instructions.MANIFEST).unlink()
    before = 'Owner: follow our style guide.\n'
    after = '\nOwner: preserve this trailing preference.\n'
    (folder / 'AGENTS.md').write_text(before + instructions._with_rules('') + after)
    claude = '@AGENTS.md\nOwner: run the relevant checks.\n'
    (folder / 'CLAUDE.md').write_text(claude)
    guide = folder / instructions.GUIDE
    existing = '# Local memory\n\nKeep this unchanged.\n'
    guide.write_text(existing)
    instructions.write(project)
    memory = guide.read_text()
    assert memory.startswith(existing) and before in memory and after in memory
    assert 'Owner: run the relevant checks.' in memory and 'Claude Code-specific guidance' in memory
    assert '@AGENTS.md' not in memory and instructions.BEGIN not in memory
    assert (folder / 'AGENTS.md').read_text() == instructions.bundle()['AGENTS.md']
    assert (folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'
    saved = snapshot(folder)
    instructions.write(project)
    assert snapshot(folder) == saved


def test_same_bundle_never_repairs_edits_or_missing_managed_files(local):
    result = create(local)
    project = Projects.find('pilot')
    folder = Path(result['folder'])
    (folder / 'PAXTON_SKILL.md').write_text('An accidental edit must not be silently repaired.\n')
    (folder / 'FOX_SKILL.md').unlink()
    files = [folder / name for name in ('AGENTS.md', 'CLAUDE.md', 'PAXTON_SKILL.md')]
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    instructions.write(project)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before
    assert not (folder / 'FOX_SKILL.md').exists()
    guide = folder / instructions.GUIDE
    guide.unlink()
    instructions.write(project)
    assert guide.read_text() == instructions.GUIDE_TEMPLATE
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before
    assert not (folder / 'FOX_SKILL.md').exists()


def test_shipped_bundle_change_installs_once_and_preserves_guide(local, monkeypatch):
    result = create(local)
    project = Projects.find('pilot')
    folder = Path(result['folder'])
    guide = folder / instructions.GUIDE
    memory = 'Project-specific habit: verify results before reporting.\n'
    guide.write_text(memory)
    old_manifest = (folder / '.project' / instructions.MANIFEST).read_bytes()
    (folder / 'PAXTON_SKILL.md').write_text('Obsolete generated skill')
    original_body = instructions.body
    monkeypatch.setattr(instructions, 'body', lambda role: original_body(role) + '\nUpdated shipped role guidance.')
    instructions.write(project)
    assert guide.read_text() == memory
    assert (folder / '.project' / instructions.MANIFEST).read_bytes() != old_manifest
    for filename in ('AGENTS.md', 'PAXTON_SKILL.md', 'FOX_SKILL.md'):
        assert 'Updated shipped role guidance.' in (folder / filename).read_text()
    files = [folder / name for name in instructions.bundle()]
    files.extend([guide, folder / '.project' / instructions.MANIFEST])
    times = {path: path.stat().st_mtime_ns for path in files}
    instructions.write(project)
    assert {path: path.stat().st_mtime_ns for path in files} == times



def test_interrupted_upgrade_preserves_owner_memory_once_on_retry(local, monkeypatch):
    result = create(local)
    project = Projects.find('pilot')
    folder = Path(result['folder'])
    owner = 'Owner: keep reviews concise.\n'
    claude_owner = 'Owner: use Claude-specific review settings.\n'
    (folder / 'AGENTS.md').write_text(instructions._with_rules(owner))
    (folder / 'CLAUDE.md').write_text('@AGENTS.md\n' + claude_owner)
    guide = folder / instructions.GUIDE
    existing = '# Existing guide\n\n' + owner
    guide.write_text(existing)
    manifest = folder / '.project' / instructions.MANIFEST
    previous = manifest.read_bytes()
    monkeypatch.setattr(instructions, 'RULES', instructions.RULES + '\nNew shipped recovery rule.\n')
    original_write = instructions._write
    failing = True
    def interrupted(path, text):
        if path.name == 'CLAUDE.md' and failing:
            raise OSError('simulated interruption before manifest commit')
        original_write(path, text)
    monkeypatch.setattr(instructions, '_write', interrupted)
    with pytest.raises(OSError, match='simulated interruption'):
        instructions.write(project)
    assert manifest.read_bytes() == previous
    assert 'New shipped recovery rule.' in (folder / 'AGENTS.md').read_text()
    memory = guide.read_text()
    assert memory.startswith(existing) and memory.count(owner) == 2 and memory.count(claude_owner) == 1
    failing = False
    instructions.write(project)
    assert guide.read_text() == memory and manifest.read_bytes() != previous
    assert (folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'


def test_migration_never_drops_scoped_owner_rule_due_to_guide_substring(local, monkeypatch):
    result = create(local)
    folder = Path(result['folder'])
    project = Projects.find('pilot')
    (folder / 'AGENTS.md').write_text('prefer X.\n')
    guide = folder / instructions.GUIDE
    guide.write_text('Do not prefer X.\n')
    monkeypatch.setattr(instructions, 'RULES', instructions.RULES + '\nUpdated template.\n')
    instructions.write(project)
    memory = guide.read_text()
    assert memory.startswith('Do not prefer X.\n')
    assert '## Preserved from AGENTS.md\n\nprefer X.\n' in memory
    # A previously preserved, complete source section is not appended again.
    (folder / 'AGENTS.md').write_text('prefer X.\n')
    monkeypatch.setattr(instructions, 'RULES', instructions.RULES + '\nAnother template update.\n')
    instructions.write(project)
    assert guide.read_text() == memory

def test_bundle_and_manifest_are_portable_with_editable_guide(local):
    result = create(local)
    folder = Path(result['folder'])
    memory = 'Prefer concise owner reports.\n'
    (folder / instructions.GUIDE).write_text(memory)
    copied = Projects.folder('copied')
    shutil.copytree(folder, copied)
    before = snapshot(copied)
    instructions.write(Project('copied', {'owner': coordinator.RELAY}))
    assert snapshot(copied) == before
    assert (copied / instructions.GUIDE).read_text() == memory
    for filename in instructions.bundle():
        text = (copied / filename).read_text()
        assert str(folder) not in text and str(copied) not in text
        if filename != 'CLAUDE.md':
            assert 'PROJECT_GUIDE.md' in text and ('Do not edit' in text or 'must not edit' in text)
    manifest = json.loads((copied / '.project' / instructions.MANIFEST).read_text())
    assert set(manifest) == {'schema_version', 'template_sha256'}


def test_service_startup_migrates_legacy_projects_without_starting_or_prompting_roles(local):
    result = create(local)
    folder = Path(result['folder'])
    (folder / '.project' / instructions.MANIFEST).unlink()
    for filename in ('CLAUDE.md', *instructions.FILES.values()):
        (folder / filename).unlink()
    (folder / 'AGENTS.md').write_text('Keep the project requirements.\n')
    state_before = (folder / '.project/relay.json').read_bytes()
    launches, prompts = len(local.launches), dict(local.prompts)
    assert result['paxton_session'] in served_after_startup(local.live)
    assert (folder / 'PAXTON_SKILL.md').exists() and (folder / 'FOX_SKILL.md').exists()
    assert 'Keep the project requirements.' in (folder / instructions.GUIDE).read_text()
    assert (folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'
    assert len(local.launches) == launches and local.prompts == prompts
    assert (folder / '.project/relay.json').read_bytes() == state_before
    assert not local.clears and not local.restores


def test_corrupt_manifest_or_markers_preserve_all_files(local):
    result = create(local)
    folder = Path(result['folder'])
    manifest = folder / '.project' / instructions.MANIFEST
    manifest.write_text('invalid json')
    before = snapshot(folder)
    with pytest.raises(ValueError):
        instructions.write(Projects.find('pilot'))
    assert snapshot(folder) == before
    manifest.unlink()
    (folder / 'AGENTS.md').write_text('Owner preference\n' + instructions.BEGIN)
    before = snapshot(folder)
    with pytest.raises(ValueError, match='malformed'):
        instructions.write(Projects.find('pilot'))
    assert snapshot(folder) == before


def test_service_tick_does_not_install_or_edit_guidance(local, monkeypatch):
    create(local)
    plugin = import_module('agentop.plugins.project-relay')
    http = import_module('agentop.plugins.project-relay.http')
    monkeypatch.setattr(http, 'register_routes', lambda api: None)
    monkeypatch.setattr(plugin, 'role_instructions', instructions)
    installs = []
    monkeypatch.setattr(instructions, 'write', lambda project: installs.append(project.name))
    tasks = []
    api = SimpleNamespace(task=tasks.append, log=SimpleNamespace(warning=lambda *args: None))
    plugin.register(api)
    assert installs == ['pilot']
    class FinishedTick(Exception):
        pass
    async def finish(_):
        raise FinishedTick
    monkeypatch.setattr(asyncio, 'sleep', finish)
    with pytest.raises(FinishedTick):
        asyncio.run(tasks[0]())
    assert installs == ['pilot']


def test_role_files_do_not_modify_legacy_projects(local):
    project = Projects.create('legacy', owner='projects')
    before = snapshot(Projects.folder('legacy'))
    instructions.write(project)
    assert snapshot(Projects.folder('legacy')) == before


def close_kept_session(local):
    result = create(local)
    data = relay.state('pilot')
    data.update(run_state='closed', closed_by='Paxton')
    relay.save('pilot', data)
    return result['paxton_session']


def test_fresh_context_has_full_conditional_skills_without_initial_prompt(local):
    p = pilot(local, count=1)
    for role, session in [('paxton', p.paxton), ('fox', p.fox)]:
        local.here.session = session
        local.confirm_clear(session)
        local.prompts.clear()
        local.messages.clear()
        for filename in ('AGENTS.md', 'CLAUDE.md'):
            text = (p.folder / filename).read_text()
            if text.strip() == '@AGENTS.md':
                text = (p.folder / 'AGENTS.md').read_text()
            assert instructions.body(role) in text
            assert 'Before every request' in text and 'compaction' in text
            assert 'only the section matching' in text and '`null`, neither section applies' in text
            start = f'<project-relay-skill when-current-role="{role}">\n'
            section = text.split(start)[1].split('</project-relay-skill>')[0]
            assert section.strip() == (p.folder / instructions.FILES[role]).read_text().strip()
            assert 'Run `agentop project-relay status --json`' in section
        assert relay_command(local, 'status')['current_role'] == role
    assert not local.restores


def test_reopen_live_paxton_delivers_recovery_once_without_touching_fox_clear(local):
    session = close_kept_session(local)
    local.here.transcript = True
    data = relay.state('pilot')
    uncertain = {'event_id': 'old-clear', 'kind': 'clear', 'target': 'fox',
                 'attempted_session': 'old-fox', 'delivery_state': 'unknown'}
    data['deliveries']['old-clear'] = uncertain.copy()
    relay.save('pilot', data)
    launches = len(local.launches)
    folder = Path(str(Projects.get('pilot').dir))
    before = {name: ((folder / name).read_bytes(), (folder / name).stat().st_mtime_ns)
              for name in instructions.bundle()}
    reopened = relay.reopen_project('pilot')
    assert {name: ((folder / name).read_bytes(), (folder / name).stat().st_mtime_ns)
            for name in instructions.bundle()} == before
    assert reopened['paxton_session'] == session and len(local.launches) == launches
    data = relay.state('pilot')
    assert data['run_state'] == 'idle' and data['deliveries']['old-clear'] == uncertain
    item, = [d for d in data['deliveries'].values() if d['kind'] == 'role-recovery']
    assert item['delivery_state'] == 'confirmed' and item['recovery_session'] == session
    assert instructions.body('paxton') in local.wakes[-1][1]
    assert 'run is idle' in local.wakes[-1][1]
    count = len(local.messages[session])
    recovery = import_module('agentop.plugins.project-relay.recovery')
    recovery.reconcile('pilot', data)
    assert len(local.messages[session]) == count
    assert not local.clears and not local.restores


def test_reopen_recovery_waits_for_owner_draft_and_does_not_retry_uncertain_submission(local):
    session = close_kept_session(local)
    local.drafts[session] = 'Owner draft'
    before = list(local.messages[session])
    relay.reopen_project('pilot')
    recovery = import_module('agentop.plugins.project-relay.recovery')
    data = relay.state('pilot')
    item, = [d for d in data['deliveries'].values() if d['kind'] == 'role-recovery']
    assert item['delivery_state'] == 'queued'
    assert local.messages[session] == before and local.drafts[session] == 'Owner draft'
    local.drafts.pop(session)
    local.here.drop_wake = True
    recovery.reconcile('pilot', data)
    assert item['delivery_state'] == 'unknown'
    attempts = len(local.wakes)
    recovery.reconcile('pilot', data)
    assert len(local.wakes) == attempts
    assert local.messages[session] == before


def test_reopen_stopped_paxton_uses_only_startup_orientation(local):
    session = close_kept_session(local)
    del local.live[session]
    reopened = relay.reopen_project('pilot')
    new = reopened['paxton_session']
    assert new != session and local.launches[-1].resumed
    assert instructions.body('paxton') in local.prompts[new]
    assert len(local.messages[new]) == 1 and not local.wakes
    assert not any(d['kind'] == 'role-recovery' for d in relay.state('pilot')['deliveries'].values())


def test_reopen_recovery_never_retargets_a_replacement_role(local):
    session = close_kept_session(local)
    local.drafts[session] = 'Owner draft'
    relay.reopen_project('pilot')
    data = relay.state('pilot')
    item, = [d for d in data['deliveries'].values() if d['kind'] == 'role-recovery']
    data['roles']['paxton']['session'] = 'replacement'
    recovery = import_module('agentop.plugins.project-relay.recovery')
    recovery.reconcile('pilot', data)
    assert item['delivery_state'] == 'superseded' and not local.wakes
