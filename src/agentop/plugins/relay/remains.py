"""What is left of a Worker's terminal once its agent has gone: any process it started that could still write.

It only reads /proc and the cgroup files (docs/0_13_01_relay.md 7.10). Where it cannot tell, it says so.
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from agentop import procid

PROC = Path('/proc')
CGROUPS = Path('/sys/fs/cgroup')
# tmux gives each pane a systemd scope of its own; a process cannot leave it by setsid, nohup or a cleared environment.
PRIVATE = re.compile(r'/tmux-spawn-[0-9a-f-]+\.scope$')
# Without that scope, a child forked while /proc was being read shows up in the next look; only one which forks and
# exits faster than every look stays hidden.
LOOKS, PAUSE = 4, 0.03


@dataclass
class Found:
    """`ours` was started from the Worker's terminal; `unsure` may have been; `blind` says why nothing could be told."""

    ours: list[dict] = field(default_factory=list)
    unsure: list[dict] = field(default_factory=list)
    blind: str | None = None

    @property
    def clean(self) -> bool:
        return not (self.ours or self.unsure or self.blind)


def _token(value):
    """(boot ID, start ticks) of a procid token, or None."""
    parts = value.split(':') if isinstance(value, str) else []
    return (parts[1], int(parts[2])) if len(parts) == 3 and parts[0] == 'proc' and parts[2].isdigit() else None


def _environ(pid) -> dict | None:
    """Its environment as it was started with; None when unreadable or overwritten by the process."""
    raw = (PROC / str(pid) / 'environ').read_bytes()
    found = dict(part.split(b'=', 1) for part in raw.split(b'\0') if b'=' in part)
    return {k.decode(errors='replace'): v.decode(errors='replace') for k, v in found.items()} or None


def _cgroup(pid) -> str | None:
    lines = (PROC / str(pid) / 'cgroup').read_text().splitlines()
    return next((line[3:] for line in lines if line.startswith('0::')), None)


def _place(pid) -> dict | None:
    env, cgroup = _environ(pid) or {}, _cgroup(pid)
    server = env.get('TMUX', '').rpartition(',')[0]
    if not server or not env.get('TMUX_PANE'):
        return None
    # A server started in another tmux's pane may share that scope with its own panes.
    host = _readable(server.rpartition(',')[2])
    return {'server': server, 'pane': env['TMUX_PANE'], 'cgroup': cgroup,
            'private': bool(cgroup and PRIVATE.search(cgroup) and host and host != cgroup)}


def mark(pid, started) -> dict | None:
    """What everything started from the terminal of the running process `pid` can be known by. None if it can't be read."""
    if not sys.platform.startswith('linux'):
        return None
    claim = procid.Claim(pid, started)
    try:
        if procid.standing(claim) is not procid.Standing.VERIFIED:
            return None
        identity, place = procid.started_of(pid), _place(pid)
        if not place or not _token(identity) or procid.standing(claim) is not procid.Standing.VERIFIED:
            return None
    except (OSError, ValueError):
        return None
    return {'pid': pid, 'identity': identity, **place}


def also(mark, pane_pids) -> None:
    """Add the session's other panes, which an agent can open, to its mark."""
    known = {p['pane'] for p in (mark, *mark.get('others', ()))}
    for pid in pane_pids:
        try:
            place = _place(pid)
        except (OSError, ValueError):
            continue
        if place and place['server'] == mark['server'] and place['pane'] not in known:
            known.add(place['pane'])
            mark.setdefault('others', []).append(place)


def _members(cgroup) -> list[int]:
    """The processes in a cgroup now, by the kernel's own list; none when it is gone."""
    folder = CGROUPS / cgroup.lstrip('/')
    found = []
    for path in (folder / 'cgroup.procs', *folder.rglob('cgroup.procs')) if folder.is_dir() else ():
        try:
            found += [int(line) for line in path.read_text().split()]
        except OSError:
            continue
    return sorted(set(found))


def _about(pid) -> dict | None:
    """Its name, start ticks and parent; None once it has ended."""
    try:
        text = (PROC / str(pid) / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    head, _, rest = text.rpartition(')')
    fields = rest.split()
    if fields[0] in 'ZX':
        return None
    return {'pid': pid, 'name': head.partition('(')[2], 'started': int(fields[19]), 'parent': int(fields[1])}


def _row(about, why) -> dict:
    return {'pid': about['pid'], 'name': about['name'], 'started': about['started'], 'why': why}


def _inside(path, area) -> bool:
    return path == area or path.startswith(area + '/')


def _works_in(pid, area) -> str | None:
    """How a process of ours could write in `area`: its folder, or a file it has open to write."""
    base = PROC / str(pid)
    try:
        if _inside(os.readlink(base / 'cwd'), area):
            return 'its folder is there'
        for fd in os.listdir(base / 'fd'):
            try:
                if _inside(os.readlink(base / 'fd' / fd), area):
                    flags = (base / 'fdinfo' / fd).read_text().partition('flags:')[2].split()[0]
                    if int(flags, 8) & 3:
                        return 'it has a file open to write there'
            except (OSError, IndexError, ValueError):
                continue
    except OSError:
        pass
    return None


def _ancestors() -> set[int]:
    found, pid = set(), os.getpid()
    while pid > 1 and pid not in found:
        found.add(pid)
        about = _about(pid)
        pid = about['parent'] if about else 0
    return found


def find(mark, *, area=None, folder=None, panes=None) -> Found:
    """What still runs of the terminal `mark` names.

    `area` is a folder only this Worker writes to (its worktree): whatever works there counts as unsure. `folder` is
    the shared project folder, which only helps where the terminal has no cgroup of its own. `panes` are the tmux
    panes there are now, or None when tmux did not say.
    """
    began = _token((mark or {}).get('identity'))
    if not began:
        return Found(blind='Relay has no record of which terminal its processes came from')
    here = _token(procid.started_of(os.getpid()))
    if not here:
        return Found(blind='this system does not show the processes of a terminal')
    if here[0] != began[0]:
        return Found()
    places = [mark, *mark.get('others', ())]
    shared = [p for p in places if not p['private']]
    area, folder = area and os.path.realpath(area), folder and os.path.realpath(folder)
    found = Found()
    for look in range(LOOKS if shared else 1):
        if look:
            time.sleep(PAUSE)
        found = _scan(places, began[1], area, folder, panes)
        if not found.clean:
            break
    return found


def _scan(places, since, area, folder, panes):
    found, seen, mine = Found(), set(), _ancestors()
    for place in places:
        for pid in _members(place['cgroup']) if place['private'] else ():
            if pid != os.getpid() and pid not in seen and (about := _about(pid)):
                seen.add(pid)
                found.ours.append(_row(about, 'it runs in the scope of its terminal'))
    marks = {(p['server'], p['pane']) for p in places}
    servers = {p['server'] for p in places}
    shared = {p['cgroup'] for p in places if not p['private']}
    for entry in os.scandir(PROC):
        if not entry.name.isdigit() or (pid := int(entry.name)) in seen or pid == os.getpid():
            continue
        about = _about(pid)
        # Kernel threads, children of PID 2, are nobody's.
        if about is None or about['started'] < since or about['parent'] == 2:
            continue
        try:
            env, cgroup = _environ(pid), _cgroup(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            env, cgroup = None, _readable(pid)
        if env is None:
            if cgroup in shared:
                found.unsure.append(_row(about, 'it started after the Worker beside its terminal, and hides its environment'))
            elif area and pid not in mine and (how := _works_in(pid, area)):
                found.unsure.append(_row(about, f'{how}, and Relay cannot tell who started it'))
            continue
        server, pane = env.get('TMUX', '').rpartition(',')[0], env.get('TMUX_PANE')
        if (server, pane) in marks:
            found.ours.append(_row(about, 'it was started from its terminal'))
        elif pid in mine:
            continue
        elif area and (how := _works_in(pid, area)):
            found.unsure.append(_row(about, f'{how}, and Relay cannot tell who started it'))
        elif folder and cgroup in shared and not pane and _works_in(pid, folder):
            found.unsure.append(_row(about, 'it works in the project folder and names no terminal'))
        elif (folder and server in servers and pane and (panes is None or pane not in panes) and _works_in(pid, folder)):
            found.unsure.append(_row(about, 'it works in the project folder, from a terminal that is gone'))
    return found


def _readable(pid) -> str | None:
    try:
        return _cgroup(pid)
    except OSError:
        return None
