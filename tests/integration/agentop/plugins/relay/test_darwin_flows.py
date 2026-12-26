"""Darwin exclusive-rename call fixtures and portable lock contention coverage."""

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
from agentop.plugins.relay import archive, errors, store
from tests.integration.agentop.plugins.relay.test_storage_archive import scratch_setup
from tests.integration.agentop.plugins.relay.test_upgrade import Crash
from tests.support.relay import local, pilot, relay_command

__all__ = ['local']

class DarwinLibc:
    """Stand-in for the Darwin libc call, with injectable failures."""

    def __init__(self):
        self.renames, self.fail = [], None
        # A plain function, as the real symbol is, so archive.move can set its argtypes.
        self.renameatx_np = lambda *args: self._rename(*args)

    def _rename(self, source_fd, name, target_fd, destination, flags):
        assert flags == 0x4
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


@pytest.fixture
def darwin(monkeypatch):
    libc = DarwinLibc()
    monkeypatch.setattr(archive, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(archive.ctypes, 'CDLL', lambda *args, **kwargs: libc)
    return libc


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
    store.save(project.name, data)
    dry = relay_command(local, 'gc')
    manifest = local.root / 'gc.json'
    manifest.write_text(json.dumps(dry))
    darwin.renames.clear()
    apply = ('gc', '--apply', str(manifest))
    restore = ('gc', '--restore', dry['sha256'])
    folder = project.dir.joinpath(*archive.ROOT, dry['sha256'])

    def intact():
        return {name: (closed / name).read_bytes() for name in contents if (closed / name).exists()} == contents

    return SimpleNamespace(closed=closed, apply=apply, restore=restore, folder=folder, intact=intact)


MOVES = [('manifest.tmp', 'manifest.json'), ('a', '0.file'), ('b', '1.file')]


def test_darwin_gc_and_restore_move_every_file_with_renameatx_np(local, darwin, scratch):
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert darwin.renames == MOVES and not (scratch.closed / 'a').exists()
    assert relay_command(local, *scratch.restore)['restored'] == 2
    assert darwin.renames == [*MOVES, ('0.file', 'a'), ('1.file', 'b')] and scratch.intact()


def test_darwin_gc_never_clobbers_a_target_which_appears_before_the_rename(local, darwin, scratch):
    relay_command(local, *scratch.apply)

    def concurrent_writer(done, name, destination, target_fd):
        if destination == 'a':
            (scratch.closed / 'a').write_bytes(b'someone else wrote this')

    darwin.fail = concurrent_writer
    refused = relay_command(local, *scratch.restore, code=1)
    assert os.strerror(errno.EEXIST) in refused.err
    assert (scratch.closed / 'a').read_bytes() == b'someone else wrote this'
    assert (scratch.folder / '0.file').read_bytes() == b'a\0\r'
    # Still in the way: the next run refuses on its own check, before any rename.
    darwin.fail, before = None, list(darwin.renames)
    assert 'changed since manifest' in relay_command(local, *scratch.restore, code=3).err
    assert darwin.renames == before
    (scratch.closed / 'a').unlink()
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


@pytest.mark.parametrize('number', [errno.EACCES, errno.EIO])
def test_darwin_rename_error_is_reported_and_the_source_is_left(local, darwin, scratch, number):
    darwin.fail = lambda done, name, destination, fd: number if name == 'b' else None
    refused = relay_command(local, *scratch.apply, code=1)
    assert os.strerror(number) in refused.err
    assert (scratch.closed / 'b').read_bytes() == b'b\xff' and not (scratch.folder / '1.file').exists()
    assert (scratch.folder / '0.file').read_bytes() == b'a\0\r'
    darwin.fail = None
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


def test_darwin_without_renameatx_np_refuses_and_moves_nothing(local, darwin, scratch):
    del darwin.renameatx_np
    refused = relay_command(local, *scratch.apply, code=3)
    assert 'requires exclusive rename (renameatx_np)' in refused.err and scratch.intact()


@pytest.mark.parametrize(('apply_at', 'restore_at'), [(0, 0), (2, 1)])
def test_darwin_interrupted_gc_and_restore_converge_on_retry(local, darwin, scratch, apply_at, restore_at):
    darwin.fail = crash_at(apply_at)
    with pytest.raises(Crash):
        relay_command(local, *scratch.apply)
    darwin.fail = None
    assert relay_command(local, *scratch.apply)['archived'] == 2
    assert not (scratch.closed / 'a').exists() and not (scratch.closed / 'b').exists()
    darwin.renames.clear()
    darwin.fail = crash_at(restore_at)
    with pytest.raises(Crash):
        relay_command(local, *scratch.restore)
    darwin.fail = None
    assert relay_command(local, *scratch.restore)['restored'] == 2 and scratch.intact()


def test_busy_state_lock_reports_timeout_and_remains_usable(local, monkeypatch):
    pilot(local, count=1)
    path = Projects.meta_dir('pilot') / 'relay.lock'
    monkeypatch.setattr(store, 'LOCK_WAIT_SECONDS', 0.05)
    hold = ('import fcntl, sys, time; f = open(sys.argv[1], "a"); '
            'fcntl.flock(f, fcntl.LOCK_EX); print(1, flush=True); time.sleep(60)')
    holder = subprocess.Popen([sys.executable, '-c', hold, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == '1'
        with pytest.raises(errors.Conflict, match='Relay lock stayed busy for 0.05s'), store.locked('pilot'):
            pytest.fail('Acquired the lock while another process held it')
    finally:
        holder.kill()
        holder.wait()
    with path.open('a') as own:  # The lock file was left in place and is usable again.
        fcntl.flock(own, fcntl.LOCK_EX | fcntl.LOCK_NB)
