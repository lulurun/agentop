import asyncio
import json
import re
import shutil
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentop import ops
from agentop.core import Project, Projects
from agentop.core import records as registry
from tests.support.relay import (
    PAIR_ARGS,
    local,
    pilot,
    relay_command,
    served_after_startup,
    snapshot,
)

__all__ = ["local"]

instructions = import_module('agentop.plugins.relay.role_instructions')
relay = import_module('agentop.plugins.relay.relay')


def create(local):
    local.set_flags(relay=True)
    return relay_command(local, 'create', 'pilot', *PAIR_ARGS)


def test_skills_and_selector_exist_before_launch_and_startup_uses_the_same_body(local, monkeypatch):
    original = ops.start
    observed = []

    def launch(tool, cwd, short_name, params, **kwargs):
        folder = Path(cwd)
        for role, filename in instructions.FILES.items():
            assert (folder / filename).read_text().strip() == instructions.body(role)
            assert instructions.body(role) not in (folder / 'AGENTS.md').read_text()
        selector = (folder / 'AGENTS.md').read_text()
        assert 'current_role' in selector
        assert (folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'
        observed.append(short_name)
        return original(tool, cwd, short_name, params, **kwargs)

    monkeypatch.setattr(ops, 'start', launch)
    result = create(local)
    assert observed == ['Paxton']
    prompt = local.prompts[result['paxton_session']]
    assert f"{result['folder']}/PAXTON_SKILL.md" in prompt and instructions.body('paxton') not in prompt
    assert 'after /clear or context compaction' in prompt
    assert not local.clears


def test_clear_keeps_registered_role_and_workers_do_not_inherit_it(local):
    p = pilot(local, count=1)
    for role, session in [('paxton', p.paxton), ('fox', p.fox)]:
        local.here.session = session
        assert relay_command(local, 'status')['current_role'] == role
        local.confirm_clear(session)
        assert relay_command(local, 'status')['current_role'] == role
        assert instructions.FILES[role] in relay.orientation(Projects.find('pilot'), role)
    registry.upsert_session('lookalike', {'project': 'pilot', 'managed': True, 'tool': 'codex',
                                        'display_name': 'Paxton', 'status': 'running'})
    local.here.session = 'lookalike'
    assert relay_command(local, 'status')['current_role'] is None
    local.here.session = None
    assert relay_command(local, 'status', '--project', 'pilot')['current_role'] is None
    assert "session outside Relay's roles" in ' '.join((p.folder / 'AGENTS.md').read_text().split())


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
    for filename in ('PAXTON_SKILL.md', 'FOX_SKILL.md'):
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
    instructions.write(Project('copied', {'owner': 'relay'}))
    assert snapshot(copied) == before
    assert (copied / instructions.GUIDE).read_text() == memory
    for filename in instructions.bundle():
        text = (copied / filename).read_text()
        assert str(folder) not in text and str(copied) not in text
        if filename != 'CLAUDE.md':
            assert 'PROJECT_GUIDE.md' in text and ('regenerates' in text or 'regenerated' in text)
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
    shutil.rmtree(folder / 'track')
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
    plugin = import_module('agentop.plugins.relay')
    http = import_module('agentop.plugins.relay.http')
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


def test_reopen_drops_pending_messages_and_keeps_plan_idle(local):
    session = close_kept_session(local)
    data = relay.state('pilot')
    data['messages']['old'] = {'state':'queued', 'target':'fox', 'text':'Old work'}
    relay.save('pilot', data)
    reopened = relay.reopen_project('pilot')
    assert reopened['paxton_session'] == session
    data = relay.state('pilot')
    assert data['run_state'] == 'idle' and data['messages']['old']['state'] == 'dropped'
    assert not local.clears


def routes(text):
    """The router's bullet for each role context."""
    found = re.split(r'^- ', text.split('## Relay roles')[1].split('\n\nWhen you are about')[0], flags=re.MULTILINE)[1:]
    assert len(found) == 4
    return {key: ' '.join(bullet.split()) for key, bullet in zip(('paxton', 'fox', 'worker', 'external'), found)}


def old_router(owner_before, owner_after):
    """A generated AGENTS.md as installed before the short router, with both skills embedded."""
    sections = ''.join(f'<relay-skill when-current-role="{role}">\n{instructions.body(role)}\n</relay-skill>\n'
                       for role in instructions.FILES)
    return f'{owner_before}{instructions.BEGIN}\n## Relay roles\n\n{sections}{instructions.END}{owner_after}'


def assert_no_skill_bodies(text):
    assert '<relay-skill' not in text
    for role in instructions.FILES:
        for paragraph in instructions.body(role).split('\n\n'):
            assert paragraph.startswith('When an operation is') or paragraph not in text


def test_short_router_preserves_role_specific_context_and_owner_text(local, monkeypatch):
    p = pilot(local, count=1)
    project = Projects.find('pilot')
    agents = p.folder / 'AGENTS.md'
    router = agents.read_text()
    assert len(router.splitlines()) <= 40 and len(router.encode()) <= 2500
    assert (p.folder / 'CLAUDE.md').read_text() == '@AGENTS.md\n'
    assert_no_skill_bodies(router)

    route = routes(router)
    for role, other, session in (('paxton', 'fox', p.paxton), ('fox', 'paxton', p.fox)):
        local.here.session = session
        assert relay_command(local, 'status')['current_role'] == role
        assert 'PROJECT_GUIDE.md' in route[role] and instructions.FILES[role] in route[role]
        assert instructions.FILES[other] not in route[role]
        first = relay.orientation(project, role)
        assert f'{p.folder}/{instructions.FILES[role]}' in first and f'{p.folder}/PROJECT_GUIDE.md' in first
        assert instructions.FILES[other] not in first
        assert_no_skill_bodies(first)

    local.here.session = p.fox
    relay_command(local, 'fox', 'execute', 'M1A1', '--brief', 'Do it')
    engine_module = import_module('agentop.plugins.relay.engine')
    worker = engine_module.load('pilot')['workers']['W1']
    delivery = import_module('agentop.plugins.relay.delivery')
    delivery.tick('pilot')
    brief = local.prompts[worker['session']]
    local.here.session = worker['session']
    assert relay_command(local, 'status')['current_role'] is None
    assert 'You are Worker W1' in brief and f'in {p.folder}.' in brief
    assert 'Paxton and Fox coordinate the project' in brief and 'agentop relay worker report' in brief
    assert f'Write the result to {p.folder.resolve() / worker["artifact"]}.' in brief
    assert 'SKILL.md' not in brief
    assert 'You are Worker W' in route['worker'] and 'Paxton and Fox' in route['worker']
    assert 'PROJECT_GUIDE.md' in route['worker'] and 'SKILL.md' not in route['worker']

    local.here.session = None
    local.run('relay', 'status', '--json', code=2)
    assert relay_command(local, 'status', '--project', 'pilot')['current_role'] is None
    assert 'failed status command' in route['external'] and "outside Relay's roles" in route['external']
    assert 'SKILL.md' not in route['external'] and 'PROJECT_GUIDE.md' not in route['external']

    state = (p.folder / '.project/relay.json').read_bytes()
    manifest = p.folder / '.project' / instructions.MANIFEST
    manifest.unlink()
    before, after = 'Owner: follow our style guide.\n', '\n@docs/claude-only.md\nOwner: keep this preference.\n'
    agents.write_text(old_router(before, after))
    (p.folder / 'CLAUDE.md').write_text('@AGENTS.md\n@docs/review.md\nOwner: Claude review rule.\n')
    instructions.write(project)
    memory = (p.folder / instructions.GUIDE).read_text()
    assert before in memory and after in memory
    assert 'Claude Code-specific guidance' in memory and '@docs/review.md\nOwner: Claude review rule.\n' in memory
    assert_no_skill_bodies(memory)
    assert agents.read_text() == router and (p.folder / '.project/relay.json').read_bytes() == state

    saved = snapshot(p.folder)
    instructions.write(project)
    instructions.write(project)
    assert snapshot(p.folder) == saved

    manifest.unlink()
    begin, stop = instructions.BEGIN, instructions.END
    for broken in (f'Owner\n{begin}\n', f'Owner\n{stop}\n', f'{stop}\nOwner\n{begin}\n',
                   f'{begin}\n{stop}\nOwner\n{begin}\nsecond\n{stop}\n'):
        agents.write_text(broken)
        saved = snapshot(p.folder)
        with pytest.raises(ValueError, match='malformed'):
            instructions.write(project)
        assert snapshot(p.folder) == saved
    agents.write_text(router)
    instructions.write(project)

    for session in (p.paxton, p.fox):
        local.here.session = session
        role = relay_command(local, 'status')['current_role']
        local.confirm_clear(session)
        assert relay_command(local, 'status')['current_role'] == role
    data = relay.state('pilot')
    data.update(run_state='closed', closed_by='Paxton')
    relay.save('pilot', data)
    saved = {name: (p.folder / name).read_bytes() for name in (*instructions.bundle(), instructions.GUIDE)}
    local.here.session = None
    relay.reopen_project('pilot')
    assert {name: (p.folder / name).read_bytes() for name in saved} == saved


def test_reset_reads_matching_skill_and_guide_with_targeted_workarounds(local):
    p = pilot(local, count=1)
    project = Projects.find('pilot')
    workarounds = p.folder / 'WORKAROUNDS.md'
    router = (p.folder / 'AGENTS.md').read_text()
    assert not workarounds.exists()
    lookup = ' '.join(router.split())
    assert 'search `WORKAROUNDS.md` in the project root for that operation or error if the file exists' in lookup
    assert 'not needed at startup or after a reset' in lookup and 'a missing file is normal' in lookup
    assert 'context compaction' in lookup

    delivery = import_module('agentop.plugins.relay.delivery')
    route = routes(router)
    for role, session in (('paxton', p.paxton), ('fox', p.fox)):
        local.here.session = session
        local.confirm_clear(session)
        assert relay_command(local, 'status')['current_role'] == role
        assert re.findall(r'[A-Z_]+\.md', route[role]) == ['PROJECT_GUIDE.md', instructions.FILES[role]]
        startup = relay.orientation(project, role)
        assert 'WORKAROUNDS' not in startup and '/clear or context compaction' in startup
        skill = ' '.join((p.folder / instructions.FILES[role]).read_text().split())
        assert '`$project_folder/code/` as the code root' in skill
        assert 'clone or initialize Git repositories there' in skill
        assert 'search `WORKAROUNDS.md`' in skill and 'do not read it at startup or after a reset' in skill
    assert 'FOX_SKILL.md' in delivery.CONTINUE and 'PROJECT_GUIDE.md' in delivery.CONTINUE
    assert 'PAXTON_SKILL' not in delivery.CONTINUE and 'WORKAROUNDS' not in delivery.CONTINUE

    log = '## push fails\nUse the other remote.\n'
    workarounds.write_text(log)
    old = '# Project guide\n\n## Old section\n\nKeep every line, even stale ones.\n'
    (p.folder / instructions.GUIDE).write_text(old)
    (p.folder / '.project' / instructions.MANIFEST).unlink()
    (p.folder / 'AGENTS.md').write_text(old_router('Owner: an old rule.\n', ''))
    instructions.write(project)
    memory = (p.folder / instructions.GUIDE).read_text()
    assert memory.startswith(old) and 'Owner: an old rule.' in memory
    assert workarounds.read_text() == log
    for filename in (*instructions.bundle(), instructions.GUIDE):
        assert 'Use the other remote.' not in (p.folder / filename).read_text()
    workarounds.unlink()
    instructions.write(project)
    assert not workarounds.exists()
