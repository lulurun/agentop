"""Host primitives: the Linux paths run here; the macOS branches run against fixtures of the macOS calls."""

import ctypes
import errno
import fcntl
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agentop.plugins.relay import hostos

linux = pytest.mark.skipif(sys.platform != 'linux', reason='Linux host primitives')


class FakeDarwinLibc:
    """sysctlbyname and renameatx_np as macOS libc exposes them."""

    def __init__(self, values):
        self.values, self.renames = values, []
        # A plain function, as the real symbol is, so the caller can set its argtypes.
        self.renameatx_np = lambda *args: self._rename(*args)

    def sysctlbyname(self, name, buffer, size, new, new_size):
        value = self.values.get(name.decode())
        if value is None:
            ctypes.set_errno(errno.ENOENT)
            return -1
        data = value.encode() + b'\0'
        if buffer is None:
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t)).contents.value = len(data)
        else:
            ctypes.memmove(buffer, data, len(data))
        return 0

    def _rename(self, source_fd, name, target_fd, destination, flags):
        self.renames.append((name, destination, flags))
        target = os.path.join(os.readlink(f'/proc/self/fd/{target_fd}') if sys.platform == 'linux' else '',
                              destination.decode())
        if flags & hostos.RENAME_EXCL and os.path.lexists(target):
            ctypes.set_errno(errno.EEXIST)
            return -1
        os.rename(name.decode(), destination.decode(), src_dir_fd=source_fd, dst_dir_fd=target_fd)
        return 0


@pytest.fixture
def darwin(monkeypatch):
    libc = FakeDarwinLibc({'kern.bootsessionuuid': '3F2504E0-4F89-11D3-9A0C-0305E82C3301'})
    monkeypatch.setattr(hostos, 'system', lambda: 'darwin')
    monkeypatch.setattr(hostos, '_libc', lambda: libc)
    return libc


def test_darwin_boot_identity_comes_from_the_boot_session_uuid(darwin):
    assert hostos.boot_id() == '3F2504E0-4F89-11D3-9A0C-0305E82C3301'
    darwin.values.clear()
    with pytest.raises(OSError):
        hostos.boot_id()


def test_darwin_has_no_pidfd_and_signals_after_a_check(darwin, monkeypatch):
    sent = []
    monkeypatch.setattr(hostos.os, 'kill', lambda pid, number: sent.append((pid, number)))
    assert not hostos.pidfd()
    with hostos.held(4242) as send:
        send(signal.SIGTERM)
    assert sent == [(4242, 0), (4242, signal.SIGTERM)]

    def gone(pid, number):
        raise ProcessLookupError(pid)
    monkeypatch.setattr(hostos.os, 'kill', gone)
    with pytest.raises(ProcessLookupError), hostos.held(4242):
        pass


@linux
def test_darwin_no_clobber_rename_uses_renameatx_np_with_rename_excl(darwin, tmp_path):
    (tmp_path / 'a').write_text('a')
    (tmp_path / 'taken').write_text('kept')
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(OSError) as refused:
            hostos.rename_noreplace(folder, 'a', folder, 'taken')
        assert refused.value.errno == errno.EEXIST and (tmp_path / 'taken').read_text() == 'kept'
        hostos.rename_noreplace(folder, 'a', folder, 'b')
    finally:
        os.close(folder)
    assert (tmp_path / 'b').read_text() == 'a' and not (tmp_path / 'a').exists()
    assert [flags for *_, flags in darwin.renames] == [hostos.RENAME_EXCL, hostos.RENAME_EXCL]


def fake_lsof(tmp_path, monkeypatch, script):
    tool = tmp_path / 'lsof'
    tool.write_text(f'#!/bin/sh\n{script}\n')
    tool.chmod(0o755)
    monkeypatch.setattr(hostos, 'lsof', lambda: str(tool))


@pytest.mark.parametrize(('script', 'expected'), [
    ("printf 'p12\\nf3\\np7\\n'", [7, 12]),
    ('exit 1', []),
    ("echo 'lsof: status error' >&2; exit 1", None),
    ('exit 2', None),
])
def test_darwin_open_holders_parse_lsof_and_admit_when_it_cannot_tell(darwin, tmp_path, monkeypatch, script, expected):
    fake_lsof(tmp_path, monkeypatch, script)
    assert hostos.open_holders(tmp_path / 'state.lock') == expected


def test_darwin_open_holders_without_lsof_cannot_tell(darwin, monkeypatch, tmp_path):
    monkeypatch.setattr(hostos, 'lsof', lambda: None)
    assert hostos.open_holders(tmp_path / 'x') is None
    assert hostos.flock_holders(tmp_path / 'x') == []


def test_darwin_flock_holders_are_the_other_processes_with_the_file_open(darwin, tmp_path, monkeypatch):
    fake_lsof(tmp_path, monkeypatch, f"printf 'p{os.getpid()}\\np31\\n'")
    assert hostos.flock_holders(tmp_path / 'state.lock') == [31]


@linux
def test_linux_primitives_on_this_host(tmp_path):
    assert hostos.boot_id() == Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    (tmp_path / 'a').write_text('a')
    (tmp_path / 'taken').write_text('kept')
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(OSError) as refused:
            hostos.rename_noreplace(folder, 'a', folder, 'taken')
        assert refused.value.errno == errno.EEXIST
    finally:
        os.close(folder)
    assert (tmp_path / 'taken').read_text() == 'kept'

    lock = tmp_path / 'state.lock'
    lock.touch()
    hold = ('import fcntl, sys, time; f = open(sys.argv[1]); '
            'fcntl.flock(f, fcntl.LOCK_EX); print(1, flush=True); time.sleep(30)')
    holder = subprocess.Popen([sys.executable, '-c', hold, str(lock)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline().strip() == b'1'
        assert holder.pid in hostos.flock_holders(lock) and holder.pid in hostos.open_holders(lock)
        with hostos.held(holder.pid) as send:
            send(signal.SIGTERM)
        assert holder.wait(5) == -signal.SIGTERM
    finally:
        holder.kill()
        holder.wait()
    with pytest.raises(ProcessLookupError), hostos.held(holder.pid):
        pass
    with open(lock) as own:
        fcntl.flock(own, fcntl.LOCK_EX)
        assert os.getpid() in hostos.flock_holders(lock)
