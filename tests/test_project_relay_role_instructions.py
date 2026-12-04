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
