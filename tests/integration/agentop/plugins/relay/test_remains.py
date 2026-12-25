"""What is left of a terminal after its agent, found with real processes and a real tmux server."""

import os
import shutil
import subprocess
import sys
import time

import pytest

from agentop import procid
from agentop.core import tmux
from agentop.core.tmux import Session
from agentop.plugins.relay import remains
from tests.support.fixtures import tmux_server

__all__ = ['tmux_server']

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux') or shutil.which('tmux') is None,
                                reason='needs Linux and tmux')


@pytest.fixture(autouse=True)
def own_processes(tmp_path, monkeypatch):
    """Show `find` this test's processes only: without a scope, a pane shares its cgroup with all that runs beside it."""
    real, root = remains._about, os.path.realpath(tmp_path)

    def about(pid):
        if not (found := real(pid)):
            return None
        up = found
        while up and up['pid'] != os.getpid():
            up = real(up['parent']) if up['parent'] > 1 else None
        if up:
            return found
        # What the tmux server started is no descendant, but works under the test's folder.
        try:
            return found if os.readlink(f'/proc/{pid}/cwd').startswith(f'{root}/') else None
        except OSError:
            return None

    monkeypatch.setattr(remains, '_about', about)


def wait(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not (found := predicate()):
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.02)
    return found


class Terminal:
    """A shell in a tmux session, as a Worker's agent has, and what the test starts from it."""

    def __init__(self, folder, private):
        assert Session.new('worker', str(folder))
        pid = int(tmux.first_panes('#{pane_pid}')['worker'])
        # Just after its fork the pane still shows the environment and scope of the tmux server.
        server = tmux.run('display-message', '-p', '#{socket_path},#{pid}', text=True).stdout.strip()
        self.mark = wait(lambda: (m := remains.mark(pid, procid.started_of(pid))) and m['server'] == server and m)
        self.folder, self.pids = folder, []
        if not private:
            # As an older tmux, or a machine without systemd: the pane shares its cgroup with the rest.
            self.mark['private'] = False

    def start(self, command):
        file = self.folder / f'pid{len(self.pids)}'
        tmux.run('send-keys', '-t', '=worker:', f'{command} {file}', 'Enter')
        self.pids.append(int(wait(lambda: file.exists() and file.read_text().strip())))
        return self.pids[-1]

    def kill(self):
        for pid in self.pids:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


@pytest.fixture(params=['scope', 'shared'])
def terminal(request, tmux_server, tmp_path):
    folder = tmp_path / 'project'
    folder.mkdir()
    (folder / 'left.py').write_text(
        'import os, sys, time\n'
        'if "fork" in sys.argv and os.fork(): os._exit(0)\n'
        'if "daemon" in sys.argv and os.fork(): os._exit(0)\n'
        'if "daemon" in sys.argv: os.setsid()\n'
        'import signal; signal.signal(signal.SIGHUP, signal.SIG_IGN)\n'
        'open(sys.argv[-1] + ".tmp", "w").write(str(os.getpid())); os.rename(sys.argv[-1] + ".tmp", sys.argv[-1])\n'
        'time.sleep(120)\n')
    found = Terminal(folder, request.param == 'scope')
    if request.param == 'scope' and not found.mark['private']:
        found.kill()
        pytest.skip('tmux gives its panes no scope of their own here')
    yield found
    found.kill()


def panes():
    return set(tmux.run('list-panes', '-a', '-F', '#{pane_id}', text=True).stdout.split())


def ended(terminal, **more):
    Session.kill('worker')
    return wait_settled(lambda: remains.find(terminal.mark, folder=str(terminal.folder), panes=panes(), **more))


def wait_settled(look):
    """The shell itself takes a moment to go."""
    deadline, found = time.monotonic() + 2, look()
    while any(k['name'] in ('sh', 'bash', 'dash') for k in found.ours) and time.monotonic() < deadline:
        time.sleep(0.02)
        found = look()
    return found


def test_a_closed_terminal_with_nothing_left_is_clean(terminal):
    assert ended(terminal).clean


@pytest.mark.parametrize('how', ['fork', 'daemon'])
def test_a_background_command_which_outlives_its_terminal_is_found(terminal, how):
    pid = terminal.start(f'{sys.executable} {terminal.folder}/left.py {how}')
    found = ended(terminal)
    assert [k['pid'] for k in found.ours] == [pid] and not found.clean
    terminal.kill()
    assert wait(lambda: remains.find(terminal.mark, folder=str(terminal.folder), panes=panes()).clean)


def test_one_with_a_cleared_environment_is_never_called_clean(terminal):
    pid = terminal.start(f'env -i {sys.executable} {terminal.folder}/left.py daemon')
    found = ended(terminal)
    # Its scope still holds it; without one, all that is known is that it hides where it came from.
    assert pid in [k['pid'] for k in (found.ours if terminal.mark['private'] else found.unsure)]


def test_one_which_drops_only_the_terminal_variables(terminal):
    pid = terminal.start(f'env -u TMUX -u TMUX_PANE {sys.executable} {terminal.folder}/left.py daemon')
    found = ended(terminal)
    assert pid in [k['pid'] for k in (found.ours if terminal.mark['private'] else found.unsure)]


def test_what_works_in_the_worktree_from_elsewhere_is_unsure(terminal, tmp_path):
    tree = tmp_path / 'tree'
    tree.mkdir()
    code = 'import sys, time; f = open(sys.argv[1], sys.argv[2]); print(1, flush=True); time.sleep(60)'
    (tree / 'file').write_text('x')
    others = {how: subprocess.Popen([sys.executable, '-c', code, str(tree / 'file'), how], stdout=subprocess.PIPE, cwd='/')
              for how in ('a', 'r')}
    inside = subprocess.Popen(['sleep', '60'], cwd=tree)
    try:
        for other in others.values():
            other.stdout.readline()
        found = ended(terminal, area=str(tree))
        assert {k['pid'] for k in found.unsure} == {others['a'].pid, inside.pid} and not found.ours
    finally:
        for process in (*others.values(), inside):
            process.kill()
            process.wait()


def test_another_session_in_the_project_folder_is_not_the_workers(terminal):
    assert Session.new('other', str(terminal.folder))
    file = terminal.folder / 'other'
    tmux.run('send-keys', '-t', '=other:', f'{sys.executable} {terminal.folder}/left.py {file}', 'Enter')
    terminal.pids.append(int(wait(lambda: file.exists() and file.read_text())))
    assert ended(terminal).clean


def test_a_second_pane_an_agent_opened_counts(terminal):
    tmux.run('split-window', '-d', '-t', '=worker:', '-c', str(terminal.folder))
    pids = tmux.run('list-panes', '-s', '-t', '=worker', '-F', '#{pane_id} #{pane_pid}', text=True).stdout.split()
    second = pids[2]
    file = terminal.folder / 'second'
    wait(lambda: remains.also(terminal.mark, pids[1::2]) or terminal.mark.get('others'))
    assert [p['pane'] for p in terminal.mark['others']] == [second]
    tmux.run('send-keys', '-t', second, f'{sys.executable} {terminal.folder}/left.py daemon {file}', 'Enter')
    terminal.pids.append(int(wait(lambda: file.exists() and file.read_text())))
    assert terminal.pids[0] in [k['pid'] for k in ended(terminal).ours]


def test_no_record_or_another_boot(terminal):
    assert remains.find(None).blind and remains.find({'pid': 1}).blind
    _, _, ticks = terminal.mark['identity'].split(':')
    # The machine restarted: nothing of it can run.
    assert remains.find({**terminal.mark, 'identity': f'proc:another-boot:{ticks}'}).clean


def test_a_mark_is_only_taken_of_the_process_named(terminal):
    pid = terminal.mark['pid']
    assert remains.mark(pid, 'proc:another-boot:1') is None and remains.mark(pid, 1.0) is None
    # Not in tmux: nothing to know its children by.
    env = {k: v for k, v in os.environ.items() if not k.startswith('TMUX')}
    plain = subprocess.Popen(['sleep', '60'], env=env)
    try:
        assert remains.mark(plain.pid, procid.started_of(plain.pid)) is None
    finally:
        plain.kill()
        plain.wait()


def test_another_system_is_blind(terminal, monkeypatch):
    monkeypatch.setattr(procid, 'started_of', lambda pid: 1.0)
    assert remains.find(terminal.mark).blind
    monkeypatch.setattr(sys, 'platform', 'darwin')
    assert remains.mark(terminal.mark['pid'], None) is None
