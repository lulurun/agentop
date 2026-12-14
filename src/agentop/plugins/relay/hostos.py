"""Host primitives with a Linux and a macOS implementation: boot identity, signalling, no-clobber moves, open files."""

import ctypes
import os
import shutil
import signal
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

# <sys/stdio.h>: renamex_np/renameatx_np flag which fails with EEXIST instead of replacing.
RENAME_EXCL = 0x00000004
RENAME_NOREPLACE = 1
LSOF = ('/usr/sbin/lsof', '/usr/bin/lsof')


def system():
    return sys.platform


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def pidfd():
    """Whether this host can hold a process by descriptor, which closes the check-to-signal race."""
    if system() != 'linux' or not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        return False
    try:
        fd = os.pidfd_open(os.getpid())
        try:
            signal.pidfd_send_signal(fd, 0)
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


def supervision():
    """Whether a Relay supervisor can identify and stop its provider tree on this host."""
    if system() == 'linux':
        return pidfd()
    return system() == 'darwin'


def _sysctl_string(name):
    libc = _libc()
    size = ctypes.c_size_t(0)
    if libc.sysctlbyname(name.encode(), None, ctypes.byref(size), None, ctypes.c_size_t(0)):
        raise OSError(ctypes.get_errno(), f'sysctl {name}')
    buffer = ctypes.create_string_buffer(size.value)
    if libc.sysctlbyname(name.encode(), buffer, ctypes.byref(size), None, ctypes.c_size_t(0)):
        raise OSError(ctypes.get_errno(), f'sysctl {name}')
    return buffer.value.decode()


def boot_id():
    """An identifier which changes at every boot, so a recorded pid is never trusted across one."""
    if system() == 'darwin':
        return _sysctl_string('kern.bootsessionuuid')
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


@contextmanager
def held(pid):
    """A signaller for `pid`; ProcessLookupError if it is gone.

    On Linux the pidfd keeps naming the same process, so a check made while it is held stays true. macOS has
    no such handle: callers check identity just before signalling, and pid reuse inside that window is a
    documented residual.
    """
    if system() == 'linux':
        fd = os.pidfd_open(pid)
        try:
            yield lambda number: signal.pidfd_send_signal(fd, number)
        finally:
            os.close(fd)
        return
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    yield lambda number: os.kill(pid, number)


def rename_noreplace(source_fd, name, target_fd, destination):
    """Rename between directory descriptors; EEXIST, never a replacement, when the destination exists."""
    libc = _libc()
    if system() == 'darwin':
        rename, flag, what = getattr(libc, 'renameatx_np', None), RENAME_EXCL, 'renameatx_np with RENAME_EXCL'
    else:
        rename, flag, what = getattr(libc, 'renameat2', None), RENAME_NOREPLACE, 'renameat2 with RENAME_NOREPLACE'
    if rename is None:
        raise NotImplementedError(what)
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(source_fd, os.fsencode(name), target_fd, os.fsencode(destination), flag):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def publish_new(folder, name, content):
    """Create `name` in the directory `folder` (a descriptor) with complete `content`, never replacing a file.

    Returns False when the name already exists. Readers never see a partial file.
    """
    if system() == 'linux':
        fd = os.open('.', os.O_TMPFILE | os.O_WRONLY, 0o644, dir_fd=folder)
        with os.fdopen(fd, 'wb') as tmp:
            tmp.write(content)
            tmp.flush()
            try:
                os.link(f'/proc/self/fd/{fd}', name, dst_dir_fd=folder)
            except FileExistsError:
                return False
        return True
    # No unnamed files: a private name, then link(), which fails rather than replace. An interruption can
    # leave the private name behind; it is never read as `name`.
    temporary = f'.{name}.relay-{uuid.uuid4().hex}'
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644, dir_fd=folder)
    try:
        with os.fdopen(fd, 'wb') as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.link(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(temporary, dir_fd=folder)


def directory_flags():
    """Flags to walk directories by descriptor without following links or opening contents."""
    return os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_PATH', os.O_RDONLY)


def lsof():
    return shutil.which('lsof') or next((p for p in LSOF if os.access(p, os.X_OK)), None)


def open_holders(path):
    """Pids with `path` open, which includes every flock holder; None when the host cannot tell."""
    path = Path(path)
    if system() == 'linux':
        pids = set()
        try:
            inode = str(path.stat().st_ino)
            for line in Path('/proc/locks').read_text().splitlines():
                fields = line.split()
                if len(fields) > 5 and fields[5].rsplit(':', 1)[-1] == inode:
                    pids.add(int(fields[4]))
        except (OSError, ValueError):
            pass
        target = str(path)
        for pid in filter(str.isdigit, os.listdir('/proc')):
            try:
                for fd in os.listdir(f'/proc/{pid}/fd'):
                    if os.readlink(f'/proc/{pid}/fd/{fd}') == target:
                        pids.add(int(pid))
                        break
            except OSError:
                continue
        return sorted(pids)
    tool = lsof()
    if not tool:
        return None
    try:
        done = subprocess.run([tool, '-n', '-P', '-w', '-F', 'p', '--', str(path)], capture_output=True,
                              text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # lsof exits 1 both for "nobody has it open" and for some errors; only empty stderr means the former.
    if done.returncode not in (0, 1) or (done.returncode == 1 and done.stderr.strip()):
        return None
    return sorted({int(line[1:]) for line in done.stdout.splitlines() if line.startswith('p') and line[1:].isdigit()})


def flock_holders(path):
    """Pids which may hold an flock on `path`: on Linux the kernel's lock table, elsewhere whoever has it open."""
    if system() == 'linux':
        pids = []
        try:
            inode = str(Path(path).stat().st_ino)
            for line in Path('/proc/locks').read_text().splitlines():
                fields = line.split()
                if fields[1] == 'FLOCK' and fields[5].rsplit(':', 1)[-1] == inode:
                    pids.append(int(fields[4]))
        except (OSError, ValueError, IndexError):
            pass
        return pids
    return [pid for pid in (open_holders(path) or []) if pid != os.getpid()]
