"""OS containment for protected Worker process trees: capability checks and the bwrap policy."""

import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from agentop import paths

from . import proc

POLICY_VERSION = 2
PYTHON = '/usr/bin/python3'
HOME_INSIDE = '/home/worker'
RUN_INSIDE = '/run/relay'
PORT = 8991
PROVIDERS = ('codex', 'claude')
# Relay records and guidance, and config which unsandboxed sessions in the folder would load and execute.
PROTECTED_FILES = ('AGENTS.md', 'CLAUDE.md', 'PAXTON_SKILL.md', 'FOX_SKILL.md', 'PROJECT_GUIDE.md', 'WORKAROUNDS.md')
PROTECTED_DIRS = ('track', '.claude', '.codex', '.agents')
CONFIG_NAMES = ('.claude', '.codex', '.agents', '.mcp.json', '.envrc', '.vscode')
OVERRIDE_FILES = ('AGENTS.override.md', 'CLAUDE.local.md')
# Relay's Worker worktrees: each is writable only by the Worker it belongs to.
TREES = 'relay-worktrees'
MAX_HARDLINK_MOUNTS = 512
SYSTEM_ETC = ('ssl', 'ca-certificates', 'passwd', 'group', 'ld.so.cache', 'ld.so.conf', 'ld.so.conf.d',
              'localtime', 'nsswitch.conf', 'alternatives', 'gitconfig')


class LaunchDenied(ValueError):
    def __init__(self, tool, reason):
        super().__init__(f'Unsupported protected Worker capability: {reason}')
        self.tool, self.reason = tool, reason


@lru_cache(maxsize=8)
def _namespaces_work(bwrap):
    command = [bwrap, '--unshare-all', '--die-with-parent', '--ro-bind', '/', '/', '--proc', '/proc', '--', '/bin/true']
    try:
        return subprocess.run(command, capture_output=True, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def platform_name():
    return sys.platform


def probe(tool):
    """The verified containment for `tool` on this host, or LaunchDenied with what would fix it."""
    platform = platform_name()
    if platform == 'darwin':
        raise LaunchDenied(tool, 'macOS Seatbelt enforcement is unverified and disabled. It needs a native macOS test '
                                 'run and an owner decision. Run Workers on a verified Linux host.')
    if platform != 'linux':
        raise LaunchDenied(tool, f'no verified sandbox for {platform}. Run Workers on a verified Linux host.')
    if tool not in PROVIDERS:
        raise LaunchDenied(tool, f'{tool} has no verified protected launch path. Choose --tool codex or --tool claude.')
    if not hasattr(os, 'pidfd_open'):
        raise LaunchDenied(tool, 'this kernel or Python lacks pidfd process supervision.')
    bwrap = shutil.which('bwrap') or next((p for p in ('/usr/bin/bwrap', '/usr/local/bin/bwrap')
                                           if os.access(p, os.X_OK)), None)
    if not bwrap:
        raise LaunchDenied(tool, 'bubblewrap (bwrap) is not installed. Install it with the system package manager.')
    if not _namespaces_work(bwrap):
        raise LaunchDenied(tool, 'bwrap cannot create user, PID and network namespaces. Enable unprivileged user '
                                 'namespaces on this host.')
    if not os.access(PYTHON, os.X_OK):
        raise LaunchDenied(tool, f'{PYTHON} is needed inside the sandbox.')
    return {'version': POLICY_VERSION, 'platform': 'linux-bwrap', 'bwrap': bwrap, 'tool': tool}


def admit(project, tool):
    """Admission for a new Worker. Every Relay Worker is protected; there is no unprotected result."""
    capability = probe(tool)
    provider_binary(tool, writable_roots(project, {}))
    return capability


def within(path, root):
    return path == root or root in path.parents


def check_root(path, *, writable=True):
    """Refuse a work area which would expose the owner's home, agentop's state or credentials."""
    resolved = Path(path).resolve()
    if resolved != Path(path):
        raise ValueError(f'{path} no longer names the registered folder. Inspect it before launching.')
    home = Path.home().resolve()
    sensitive = [home / name for name in ('.ssh', '.codex', '.claude', '.gnupg', '.config', '.aws')]
    state = [paths.state_dir().resolve(), paths.logs_dir().resolve()]
    if not resolved.is_dir():
        raise ValueError(f'{path} is not a folder')
    if within(home, resolved) or any(within(s, resolved) or within(resolved, s) for s in (*sensitive, *state)):
        raise ValueError(f'{resolved} would expose the home folder, credentials or agentop state')
    if writable and within(paths.projects_dir().resolve(), resolved):
        raise ValueError(f'{resolved} would expose other projects')
    return resolved


def writable_roots(project, data):
    own = project.dir.resolve()
    roots = [own]
    projects = paths.projects_dir().resolve()
    for area in data.get('work_areas', []):
        if area['mode'] != 'rw':
            continue
        path = check_root(area['path'])
        if within(path, projects) and not within(path, own):
            raise ValueError(f'{path} belongs to another project')
        roots.append(path)
    return roots


def readonly_roots(data):
    return [check_root(a['path'], writable=False) for a in data.get('work_areas', []) if a['mode'] == 'ro']


def provider_binary(tool, roots):
    """The provider executable and the path to mount for it, outside every writable area."""
    found = shutil.which(tool)
    if not found:
        raise LaunchDenied(tool, f'{tool} is not on PATH.')
    real = Path(found).resolve()
    if any(within(real, root) for root in roots):
        raise LaunchDenied(tool, f'{real} is inside a Worker-writable folder.')
    mount = real
    if real.parent.name == 'bin' and real.parent.parent.parent.name == 'releases':
        mount = real.parent.parent
    with real.open('rb') as stream:
        line = stream.readline(256)
    if line.startswith(b'#!'):
        interpreter = Path(line[2:].split()[0].decode())
        if not str(interpreter.resolve()).startswith(('/usr/', '/bin/')):
            raise LaunchDenied(tool, f'{real} needs {interpreter}, which is not a system interpreter. '
                                     'Install the native provider binary.')
    return real, mount


@dataclass
class Policy:
    roots: list
    readonly: list = field(default_factory=list)
    hidden: list = field(default_factory=list)
    masked: list = field(default_factory=list)
    pinned: list = field(default_factory=list)
    readable: list = field(default_factory=list)
    git_dirs: list = field(default_factory=list)


def _plain(path):
    if path.is_symlink():
        raise ValueError(f'{path} is a symbolic link where Relay expects a protected path. Inspect and remove it.')


def _ensure_dir(path):
    _plain(path)
    path.mkdir(exist_ok=True)


def prepare(project, data, *, readable=(), worktree=None):
    """Compute the mounts for one launch from the folders as they are now.

    With a `worktree` record, only that checkout and results/ are writable; the project is readable.
    """
    own = project.dir.resolve()
    shared = [*readonly_roots(data), *readable]
    if worktree:
        repo = check_root(worktree['repo'], writable=False)
        shared += [own, *([] if within(repo, own) else [repo])]
        policy = Policy([check_root(worktree['path'], writable=False), own / 'results'], readable=shared)
    else:
        policy = Policy(writable_roots(project, data), readable=shared)
    # TREES exists before any worktree does, so a turn already running cannot write into a later one.
    for name in (*PROTECTED_DIRS, 'results', TREES):
        _ensure_dir(own / name)
    try:
        with (own / '.mcp.json').open('x') as config:
            config.write('{"mcpServers": {}}\n')
    except FileExistsError:
        pass
    for name in (*PROTECTED_FILES, *PROTECTED_DIRS, *OVERRIDE_FILES, '.mcp.json'):
        path = own / name
        _plain(path)
        if path.exists():
            policy.readonly.append(path)
    _plain(own / '.project')
    policy.hidden.append(own / '.project')
    for snapshot in (own / 'results').glob('*_round*'):
        if not snapshot.is_symlink():
            policy.readonly.append(snapshot)
    for worker in data['workers'].values():
        if worker.get('artifact_layout') == 1:
            for round_record in worker['rounds']:
                if relative := round_record.get('artifact'):
                    snapshot = own / relative
                    if snapshot.is_relative_to(own / 'results') and snapshot.resolve() == snapshot and snapshot.is_file():
                        policy.readonly.append(snapshot)
    links = {}
    for root in policy.roots:
        _walk(root, own, policy, links)
    trees = own / TREES
    # A read-only mount does not stop a connection to a socket, so what is only readable is masked too.
    for folder in (*(policy.readable if worktree else ()), trees):
        if folder.is_dir():
            seen = Policy([])
            _walk(folder, own, seen, {})
            policy.masked.extend(seen.masked)
    if not worktree:
        policy.readonly.append(trees)
    external = {path.parent for found, total in links.values() if len(found) < total for path in found}
    exposed = [path for found, total in links.values() if len(found) < total for path in found]
    if len(exposed) > MAX_HARDLINK_MOUNTS:
        exposed = [p for p in external if not any(other in p.parents for other in external)]
        if len(exposed) > MAX_HARDLINK_MOUNTS or any(p in policy.roots for p in exposed):
            raise ValueError('Too many files are hard-linked outside the work areas to protect. '
                             'Recreate those files with copies, such as UV_LINK_MODE=copy.')
    policy.readonly.extend(exposed)
    protected = [*policy.readonly, *policy.hidden, *policy.masked, *policy.git_dirs]
    pinned = set()
    for path in protected:
        for parent in path.parents:
            if any(parent != root and root in parent.parents for root in policy.roots):
                pinned.add(parent)
    policy.pinned = sorted(pinned - set(policy.readonly) - set(policy.git_dirs), key=lambda p: len(p.parts))
    return policy


def _walk(root, own, policy, links):
    stack = [root]
    while stack:
        folder = stack.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                path = Path(entry.path)
                top = folder == own
                if top and entry.name in (*PROTECTED_FILES, *PROTECTED_DIRS, *OVERRIDE_FILES, '.mcp.json', '.project',
                                          TREES):
                    continue
                if entry.is_symlink():
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if policy.roots and entry.name == '.git':
                    _git(path, policy)
                    if stat.S_ISREG(mode):
                        continue
                if entry.name == '.project' or entry.name in CONFIG_NAMES:
                    policy.readonly.append(path)
                elif stat.S_ISDIR(mode):
                    stack.append(path)
                elif stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
                    policy.masked.append(path)
                elif stat.S_ISREG(mode):
                    info = entry.stat(follow_symlinks=False)
                    if info.st_nlink > 1:
                        key = info.st_dev, info.st_ino
                        links.setdefault(key, ([], info.st_nlink))[0].append(path)


def check_common_dir(path):
    if path.resolve() != path or not path.is_dir():
        raise ValueError(f'{path} is a redirected Git directory. Inspect it before use.')
    common = path / 'commondir'
    if not os.path.lexists(common):
        return
    _plain(common)
    fd = os.open(common, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or stream.read(3) not in (b'.', b'.\n'):
            raise ValueError(f'{common} redirects Git metadata. Inspect this repository before use.')


def _prepare_git_dir(path):
    # Walk from / without following links. Another turn may still be editing the tree.
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH
    folder = os.open('/', flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=folder)
            os.close(folder)
            folder = child
        # Git needs a writable .git for index.lock. Publish a complete self-reference
        # without replacing an owner's file, then bind it read-only like config.
        try:
            os.stat('commondir', dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            fd = os.open('.', os.O_TMPFILE | os.O_WRONLY, 0o644, dir_fd=folder)
            with os.fdopen(fd, 'wb') as tmp:
                tmp.write(b'.\n')
                tmp.flush()
                try:
                    os.link(f'/proc/self/fd/{fd}', 'commondir', dst_dir_fd=folder)
                except FileExistsError:
                    pass
        check_common_dir(path)
        # Git accepts a missing config. Make that name mountable too.
        try:
            config = os.open('config', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder)
        except FileExistsError:
            pass
        else:
            os.close(config)
        try:
            os.mkdir('hooks', dir_fd=folder)
        except FileExistsError:
            if not stat.S_ISDIR(os.stat('hooks', dir_fd=folder, follow_symlinks=False).st_mode):
                raise ValueError(f'{path}/hooks must be a directory')
    finally:
        os.close(folder)


def _git(path, policy):
    if path.is_file():
        policy.readonly.append(path)
        return
    worktrees = path / 'worktrees'
    if worktrees.is_dir() and any(worktrees.iterdir()):
        policy.readonly.append(path)
        return
    _prepare_git_dir(path)
    policy.git_dirs.append(path)
    for name in ('hooks', 'config', 'config.worktree', 'info', 'modules', 'commondir'):
        child = path / name
        _plain(child)
        if child.exists():
            policy.readonly.append(child)


def command(capability, policy, *, argv, cwd, env, home=None, mounts=(), writable_mounts=()):
    """The bwrap command line. `mounts` are (source, target) binds added last, read-only unless listed writable."""
    cmd = [capability['bwrap'], '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL', '--clearenv',
           '--ro-bind', '/usr', '/usr']
    for name in ('bin', 'sbin', 'lib', 'lib64'):
        path = Path('/') / name
        if path.is_symlink():
            cmd += ['--symlink', os.readlink(path), str(path)]
        elif path.exists():
            cmd += ['--ro-bind', str(path), str(path)]
    for name in SYSTEM_ETC:
        cmd += ['--ro-bind-try', f'/etc/{name}', f'/etc/{name}']
    cmd += ['--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    if home:
        cmd += ['--bind', str(home), HOME_INSIDE]
    else:
        cmd += ['--tmpfs', HOME_INSIDE]
    for path in policy.readable:
        cmd += ['--ro-bind', str(path), str(path)]
    for root in policy.roots:
        cmd += ['--bind', str(root), str(root)]
    # File binds guard existing inodes only. A host editor can replace the name.
    for path in policy.pinned:
        cmd += ['--bind', str(path), str(path)]
    for path in policy.git_dirs:
        cmd += ['--bind', str(path), str(path)]
    for path in policy.readonly:
        cmd += ['--ro-bind', str(path), str(path)]
    for path in policy.hidden:
        cmd += ['--tmpfs', str(path), '--remount-ro', str(path)]
    for path in policy.masked:
        cmd += ['--ro-bind', '/dev/null', str(path)]
    for source, target in writable_mounts:
        cmd += ['--bind', str(source), str(target)]
    for source, target in mounts:
        cmd += ['--ro-bind', str(source), str(target)]
    cmd += ['--remount-ro', '/', '--chdir', str(cwd)]
    base = {'HOME': HOME_INSIDE, 'PATH': f'{RUN_INSIDE}/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
            'TMPDIR': '/tmp', 'SHELL': '/bin/sh', 'USER': 'worker', 'TERM': 'dumb'}
    for key, value in {**base, **env}.items():
        cmd += ['--setenv', key, value]
    return [*cmd, '--', *argv]


def run_script(project, data, argv, *, cwd=None, timeout=300, env=None, worktree=None, stdout=None, stderr=None):
    """Run under the Worker file, network and process policy, without credentials.

    With `stdout`, output goes to those files and (exit code, timed out) is returned; without, a CompletedProcess.
    """
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError('A script needs a structured argument list')
    capability = probe('codex')
    policy = prepare(project, data, worktree=worktree)
    cwd = Path(cwd or project.dir).resolve()
    if not any(within(cwd, root) for root in policy.roots):
        raise ValueError(f'{cwd} is outside the work areas')
    cmd = command(capability, policy, argv=argv, cwd=cwd, env=env or {})
    if stdout is not None:
        return proc.run(cmd, timeout=timeout, stdout=stdout, stderr=stderr)
    code, out, err = proc.capture(cmd, timeout=timeout)
    if code is None:
        raise subprocess.TimeoutExpired(argv, timeout, out, err)
    return subprocess.CompletedProcess(argv, code, out, err)


def seatbelt_profile(policy, port=PORT):
    """Unverified macOS profile. probe() refuses macOS, so nothing launches with it."""
    def rule(action, operation, path, kind='subpath'):
        return f'({action} {operation} ({kind} {json.dumps(str(path))}))'

    lines = ['(version 1)', '(deny default)', '(allow process-exec process-fork)',
             '(allow signal (target same-sandbox))', '(allow sysctl-read)']
    lines += [rule('allow', 'file-read*', p) for p in ('/usr', '/bin', '/System', '/Library', *policy.readable)]
    lines += [rule('allow', 'file-read* file-write*', root) for root in policy.roots]
    lines += [rule('deny', 'file-write*', path) for path in (*policy.readonly, *policy.masked)]
    lines += [rule('deny', 'file-read* file-write*', path) for path in policy.hidden]
    lines.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    return '\n'.join(lines) + '\n'
