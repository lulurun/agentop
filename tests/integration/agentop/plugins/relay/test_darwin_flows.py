"""Relay archive, GC, restore and upgrade flows with hostos on its darwin branch.

FIXTURE EVIDENCE ONLY, NOT NATIVE macOS EVIDENCE. The platform name, libc (`renameatx_np`, `sysctlbyname`) and
`lsof` are stand-ins: these tests show that the flows go through the darwin adapter and handle its results, not
that macOS, APFS or the system `lsof` behave as the stand-ins do.
"""

import ctypes
import errno
import fcntl
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agentop.core import Projects
from agentop.plugins.relay import archive, engine, hostos, relay, upgrade
from agentop.plugins.relay import role_instructions as instructions
from tests.integration.agentop.plugins.relay.test_storage_archive import scratch_setup
from tests.integration.agentop.plugins.relay.test_upgrade import (
    LEGACY_BYTES,
    Crash,
    running,
    ship_new_instructions,
    upgrade_events,
    without,
)
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

BOOT = '3F2504E0-4F89-11D3-9A0C-0305E82C3301'

# Answers as `lsof -F p -- PATH` does, from a table the test writes, and logs every path asked about.
LSOF_SHIM = '''#!{python}
import json, sys
from pathlib import Path
here = Path(__file__).parent
table = json.loads((here / 'lsof.json').read_text())
path = sys.argv[-1]
with (here / 'lsof.log').open('a') as log:
    log.write(json.dumps(sys.argv[1:]) + chr(10))
if table['error']:
    sys.exit('lsof: status error')
pids = table['holders'].get(path, [])
for pid in pids:
    print(f'p{{pid}}')
sys.exit(0 if pids else 1)
'''


class DarwinLibc:
    """The two libc calls the darwin branch makes. It has no `renameat2`, so the Linux branch cannot use it."""

    def __init__(self):
        self.renames, self.sysctls, self.fail = [], [], None
        # A plain function, as the real symbol is, so hostos can set its argtypes.
        self.renameatx_np = lambda *args: self._rename(*args)

    def sysctlbyname(self, name, buffer, size, new, new_size):
        self.sysctls.append(name.decode())
        if name != b'kern.bootsessionuuid':
            ctypes.set_errno(errno.ENOENT)
            return -1
        data = BOOT.encode() + b'\0'
        if buffer is None:
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t)).contents.value = len(data)
        else:
            ctypes.memmove(buffer, data, len(data))
        return 0

    def _rename(self, source_fd, name, target_fd, destination, flags):
        assert flags == hostos.RENAME_EXCL
        call = os.fsdecode(name), os.fsdecode(destination)
        # A test hook: it may raise, create the destination first, or return an errno to report.
        if self.fail and (number := self.fail(len(self.renames), *call, target_fd)):
            ctypes.set_errno(number)
            return -1
        self.renames.append(call)
        try:
            os.lstat(destination, dir_fd=target_fd)
        except FileNotFoundError:
            os.rename(name, destination, src_dir_fd=source_fd, dst_dir_fd=target_fd)
            return 0
        ctypes.set_errno(errno.EEXIST)
        return -1


class Darwin:
    def __init__(self, monkeypatch, folder):
        self.libc, self.folder = DarwinLibc(), folder
        monkeypatch.setattr(hostos, 'system', lambda: 'darwin')
        monkeypatch.setattr(hostos, '_libc', lambda: self.libc)
        # Found by hostos.lsof() on PATH, which the `local` fixture limits to this folder.
        tool = folder / 'lsof'
        tool.write_text(LSOF_SHIM.format(python=sys.executable))
        tool.chmod(0o755)
        self.holders()

    def holders(self, holders=None, *, error=False):
        (self.folder / 'lsof.json').write_text(json.dumps(
            {'error': error, 'holders': {str(k): v for k, v in (holders or {}).items()}}))

    def asked(self):
        log = self.folder / 'lsof.log'
        return [json.loads(line)[-1] for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def darwin(local, monkeypatch):
    found = Darwin(monkeypatch, local.root / 'bin')
    assert hostos.lsof() == str(found.folder / 'lsof') and not hostos.pidfd()
    return found


def crash_at(number):
    def fail(done, *call):
        if done == number:
            raise Crash()
    return fail


@pytest.fixture
def scratch(local, darwin, monkeypatch):
    """A project with a closed Worker's two scratch files, saved and ready for `relay gc`."""
    pilot(local, count=1)
    project = Projects.find('pilot')
    data, closed, _ = scratch_setup(project, monkeypatch)
    contents = {'a': b'a\0\r', 'b': b'b\xff'}
    for name, content in contents.items():
        (closed / name).write_bytes(content)
    relay.save(project.name, data)
    dry = relay_command(local, 'gc')
    manifest = local.root / 'gc.json'
    manifest.write_text(json.dumps(dry))
    darwin.libc.renames.clear()
    apply = ('gc', '--apply', str(manifest))
    restore = ('gc', '--restore', dry['sha256'])
    folder = project.dir.joinpath(*archive.ROOT, dry['sha256'])

    def intact():
        return {name: (closed / name).read_bytes() for name in contents if (closed / name).exists()} == contents

    return SimpleNamespace(closed=closed, apply=apply, restore=restore, folder=folder, intact=intact)


MOVES = [('manifest.tmp', 'manifest.json'), ('a', '0.file'), ('b', '1.file')]


def test_darwin_gc_and_restore_move_every_file_with_renameatx_np(local, darwin, scratch):
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert darwin.libc.renames == MOVES and not (scratch.closed / 'a').exists()
    assert relay_command(local, *scratch.restore)['restored'] == 2
    assert darwin.libc.renames == [*MOVES, ('0.file', 'a'), ('1.file', 'b')] and scratch.intact()


def test_darwin_gc_never_clobbers_a_target_which_appears_before_the_rename(local, darwin, scratch):
    relay_command(local, *scratch.apply)

    def concurrent_writer(done, name, destination, target_fd):
        if destination == 'a':
            (scratch.closed / 'a').write_bytes(b'someone else wrote this')

    darwin.libc.fail = concurrent_writer
    refused = relay_command(local, *scratch.restore, code=1)
    assert os.strerror(errno.EEXIST) in refused.err
    assert (scratch.closed / 'a').read_bytes() == b'someone else wrote this'
    assert (scratch.folder / '0.file').read_bytes() == b'a\0\r'
    # Still in the way: the next run refuses on its own check, before any rename.
    darwin.libc.fail, before = None, list(darwin.libc.renames)
    assert 'changed since manifest' in relay_command(local, *scratch.restore, code=3).err
    assert darwin.libc.renames == before
    (scratch.closed / 'a').unlink()
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


@pytest.mark.parametrize('number', [errno.EACCES, errno.EIO])
def test_darwin_rename_error_is_reported_and_the_source_is_left(local, darwin, scratch, number):
    darwin.libc.fail = lambda done, name, destination, fd: number if name == 'b' else None
    refused = relay_command(local, *scratch.apply, code=1)
    assert os.strerror(number) in refused.err
    assert (scratch.closed / 'b').read_bytes() == b'b\xff' and not (scratch.folder / '1.file').exists()
    assert (scratch.folder / '0.file').read_bytes() == b'a\0\r'
    darwin.libc.fail = None
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


def test_darwin_without_renameatx_np_refuses_and_moves_nothing(local, darwin, scratch):
    del darwin.libc.renameatx_np
    refused = relay_command(local, *scratch.apply, code=3)
    assert 'requires renameatx_np with RENAME_EXCL' in refused.err and scratch.intact()


@pytest.mark.parametrize(('apply_at', 'restore_at'), [(0, 0), (2, 1)])
def test_darwin_interrupted_gc_and_restore_converge_on_retry(local, darwin, scratch, apply_at, restore_at):
    darwin.libc.fail = crash_at(apply_at)
    with pytest.raises(Crash):
        relay_command(local, *scratch.apply)
    darwin.libc.fail = None
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert not (scratch.closed / 'a').exists() and not (scratch.closed / 'b').exists()
    darwin.libc.renames.clear()
    darwin.libc.fail = crash_at(restore_at)
    with pytest.raises(Crash):
        relay_command(local, *scratch.restore)
    darwin.libc.fail = None
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


def test_darwin_gc_reads_the_boot_session_uuid_for_a_recorded_process(local, darwin, scratch):
    """A legacy supervisor identity from this boot keeps its files; one from an earlier boot does not."""
    data = relay.load('pilot')
    data['workers']['W1']['controlled'] = True
    identity = {'pid': os.getsid(0), 'started': 0, 'boot': BOOT}
    data['supervised'] = {'R1': {'worker': 'W1', 'state': 'ambiguous', 'identity': identity}}
    relay.save('pilot', data)
    darwin.libc.sysctls.clear()
    assert {k['reason'] for k in relay_command(local, 'gc')['kept']} == {'active Worker'}
    assert set(darwin.libc.sysctls) == {'kern.bootsessionuuid'}
    identity['boot'] = 'an-earlier-boot'
    relay.save('pilot', data)
    assert len(relay_command(local, 'gc')['manifest']['entries']) == 2


def test_darwin_upgrade_and_legacy_archive_restore(local, darwin, monkeypatch):
    p = running(local)
    before = engine.load('pilot')
    ship_new_instructions(monkeypatch)
    plan = relay_command(local, 'upgrade', '--project', 'pilot')
    assert sorted(plan['legacy']) == sorted(LEGACY_BYTES)
    assert set(darwin.asked()) == {str(p.folder / path) for path in LEGACY_BYTES}
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply')['changed'] is True
    assert without(engine.load('pilot'), 'events', 'upgrade') == without(before, 'events')
    assert relay_command(local, 'upgrade', '--project', 'pilot', '--apply')['changed'] is False

    darwin.libc.renames.clear()
    applied = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    assert applied['archived'] == len(LEGACY_BYTES)
    assert [destination for _, destination in darwin.libc.renames] == [
        'manifest.json', *(f'{i}.file' for i in range(len(LEGACY_BYTES)))]
    restored = relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', applied['archive'])
    assert restored['restored'] == len(LEGACY_BYTES) == len(darwin.libc.renames) - 1 - len(LEGACY_BYTES)
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content


@pytest.mark.parametrize('held', ['holder', 'absent', 'lsof-error', 'no-lsof'])
def test_darwin_legacy_archive_follows_what_lsof_reports(local, darwin, monkeypatch, held):
    p = running(local)
    lock = p.folder / '.project/pursuit.lock'
    if held == 'holder':
        darwin.holders({lock: [4242]})
    elif held == 'lsof-error':
        darwin.holders(error=True)
    elif held == 'no-lsof':
        (darwin.folder / 'lsof').unlink()
        monkeypatch.setattr(hostos, 'LSOF', ())  # The system's own fixed locations.
        assert hostos.lsof() is None
    result = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    kept = {k['path']: k['reason'] for k in result['kept']}
    if held == 'holder':
        assert kept['.project/pursuit.lock'] == 'held by live process 4242'
        assert result['archived'] == len(LEGACY_BYTES) - 1 and lock.exists()
    elif held == 'absent':
        assert '.project/pursuit.lock' not in kept and result['archived'] == len(LEGACY_BYTES)
    else:
        assert {kept[path] for path in LEGACY_BYTES} == {'open-file check unavailable on this host'}
        assert result['archived'] == 0
        assert all((p.folder / path).read_bytes() == content for path, content in LEGACY_BYTES.items())


def test_darwin_busy_state_lock_names_the_holder_lsof_reports_or_says_it_cannot(local, darwin, monkeypatch):
    pilot(local, count=1)
    path = Projects.meta_dir('pilot') / 'relay.lock'
    monkeypatch.setattr(relay, 'LOCK_WAIT_SECONDS', 0.05)
    hold = ('import fcntl, sys, time; f = open(sys.argv[1], "a"); '
            'fcntl.flock(f, fcntl.LOCK_EX); print(1, flush=True); time.sleep(60)')
    holder = subprocess.Popen([sys.executable, '-c', hold, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == '1'
        for reported, expected in (([holder.pid], f'held by pid {holder.pid}'), ([], 'holder not identified')):
            darwin.holders({path: reported})
            with pytest.raises(relay.Conflict, match=expected), relay.locked('pilot'):
                pass
    finally:
        holder.kill()
        holder.wait()
    assert str(path) in darwin.asked()
    with path.open('a') as own:  # The lock file was left in place and is usable again.
        fcntl.flock(own, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize('crash', [0, 3])
def test_darwin_interrupted_legacy_archive_and_restore_are_recovered(local, darwin, crash):
    p = running(local)
    project = Projects.find('pilot')
    darwin.libc.fail = crash_at(crash + 1)  # Rename 0 publishes the manifest.
    with pytest.raises(Crash):
        upgrade.archive_legacy(project, apply=True)
    darwin.libc.fail = None
    retried = relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply')
    archive_id, = upgrade._archives(project)
    assert retried['resumed'] == [archive_id]
    assert not any((p.folder / path).exists() for path in LEGACY_BYTES)

    darwin.libc.renames.clear()
    darwin.libc.fail = crash_at(crash)
    with pytest.raises(Crash):
        upgrade.restore_legacy(project, archive_id)
    darwin.libc.fail = None
    assert 'interrupted' in relay_command(local, 'archive-legacy', '--project', 'pilot', '--apply', code=3).err
    relay_command(local, 'archive-legacy', '--project', 'pilot', '--restore', archive_id)
    for path, content in LEGACY_BYTES.items():
        assert (p.folder / path).read_bytes() == content
    assert [e['kind'] for e in upgrade_events(engine.load('pilot'))] == ['archive.created', 'archive.restored']


def test_darwin_interrupted_upgrade_retries_to_the_same_result(local, darwin, monkeypatch):
    p = running(local)
    before = engine.load('pilot')
    ship_new_instructions(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(instructions, 'write', lambda project: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            upgrade.upgrade(Projects.find('pilot'), apply=True)
    assert engine.load('pilot')['upgrade']['state'] == 'running'
    result = relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert result['recovered'] is True and result['instructions']['current'] is True and darwin.asked()
    assert without(engine.load('pilot'), 'events', 'upgrade') == without(before, 'events')
    for filename, text in instructions.bundle().items():
        assert (p.folder / filename).read_text() == text


def test_darwin_storage_cutover_checks_the_boot_session_and_rolls_back(local, darwin, monkeypatch):
    p = running(local)
    with relay.locked('pilot'):
        data = engine.load('pilot')
        data['supervised'] = {'R1': {'worker': 'W9', 'round': 1, 'state': 'ambiguous',
                                     'identity': {'pid': os.getsid(0), 'started': 0, 'boot': BOOT}}}
        engine.save('pilot', data)
    darwin.libc.sysctls.clear()
    blocked = relay_command(local, 'migrate-storage', '--project', 'pilot', '--apply', code=3)
    assert 'still needs to drain' in blocked.err and darwin.libc.sysctls
    with relay.locked('pilot'):
        data = engine.load('pilot')
        data['supervised']['R1']['identity']['boot'] = 'an-earlier-boot'
        engine.save('pilot', data)
    before = engine.load('pilot')
    source = p.folder / '.project/relay.json'
    assert relay_command(local, 'migrate-storage', '--project', 'pilot', '--apply')['schema'] == 3
    ship_new_instructions(monkeypatch)
    relay_command(local, 'upgrade', '--project', 'pilot', '--apply')
    assert relay_command(local, 'migrate-storage', '--project', 'pilot', '--rollback')['schema'] == 2
    assert json.loads(source.read_text())['schema_version'] == 2
    assert without(engine.load('pilot'), 'events', 'upgrade') == without(before, 'events')
