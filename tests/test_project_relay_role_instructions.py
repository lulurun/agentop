from importlib import import_module
from pathlib import Path

from agentop import ops, projects, registry
from test_project_relay import PAIR_ARGS, local, pilot, relay_command, served_after_startup, snapshot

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
        assert 'current_role' in (folder / 'AGENTS.md').read_text()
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
        assert instructions.body(role) in relay.orientation(projects.get('pilot'), role)
    registry.upsert_session('lookalike', {'project': 'pilot', 'managed': True, 'tool': 'codex',
                                        'display_name': 'Paxton', 'status': 'running'})
    local.here.session = 'lookalike'
    assert relay_command(local, 'status')['current_role'] is None
    local.here.session = None
    assert relay_command(local, 'status', '--project', 'pilot')['current_role'] is None
    assert '`null`: you are a Worker' in (p.folder / 'AGENTS.md').read_text()


def test_custom_instructions_survive_refresh_and_unchanged_files_are_not_rewritten(local, monkeypatch):
    result = create(local)
    project = projects.get('pilot')
    folder = Path(result['folder'])
    (folder / 'AGENTS.md').write_text('Owner: follow our style guide.\n')
    (folder / 'CLAUDE.md').write_text('Owner: run the relevant checks.\n')
    instructions.write(project)
    assert (folder / 'AGENTS.md').read_text().startswith('Owner: follow our style guide.')
    assert (folder / 'CLAUDE.md').read_text().startswith('Owner: run the relevant checks.')
    for filename in ('AGENTS.md', 'CLAUDE.md'):
        assert (folder / filename).read_text().count(instructions.BEGIN) == 1
    (folder / 'PAXTON_SKILL.md').write_text('Obsolete generated skill')
    monkeypatch.setattr(instructions, 'RULES', instructions.RULES + '\nUpdated role recovery rule.\n')
    instructions.write(project)
    assert (folder / 'PAXTON_SKILL.md').read_text().strip() == instructions.body('paxton')
    for filename in ('AGENTS.md', 'CLAUDE.md'):
        text = (folder / filename).read_text()
        assert text.count(instructions.BEGIN) == 1 and 'Updated role recovery rule.' in text
    files = [folder / name for name in ('AGENTS.md', 'CLAUDE.md', *instructions.FILES.values())]
    times = {path: path.stat().st_mtime_ns for path in files}
    instructions.write(project)
    assert {path: path.stat().st_mtime_ns for path in files} == times


def test_service_startup_backfills_existing_projects_without_starting_or_prompting_roles(local):
    result = create(local)
    folder = Path(result['folder'])
    for filename in ('AGENTS.md', 'CLAUDE.md', *instructions.FILES.values()):
        (folder / filename).unlink()
    (folder / 'AGENTS.md').write_text('Keep the project requirements.\n')
    (folder / 'CLAUDE.md').write_text('Keep the Claude preferences.\n')
    state_before = (folder / '.project/relay.json').read_bytes()
    launches, prompts = len(local.launches), dict(local.prompts)
    assert result['paxton_session'] in served_after_startup(local.live)
    assert (folder / 'PAXTON_SKILL.md').exists() and (folder / 'FOX_SKILL.md').exists()
    assert 'Keep the project requirements.' in (folder / 'AGENTS.md').read_text()
    assert 'Keep the Claude preferences.' in (folder / 'CLAUDE.md').read_text()
    assert len(local.launches) == launches and local.prompts == prompts
    assert (folder / '.project/relay.json').read_bytes() == state_before
    assert not local.clears and not local.restores


def test_role_files_do_not_modify_legacy_projects(local):
    project = projects.create('legacy', 'projects')
    before = snapshot(projects.folder('legacy'))
    instructions.write(project)
    assert snapshot(projects.folder('legacy')) == before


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
    reopened = relay.reopen_project('pilot')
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
