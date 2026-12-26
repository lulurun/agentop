"""Whether an attempt has ended, and what of it could still write: read from the machine, by identity.

It decides nothing: recovery_policy.py says what follows, and recovery.py asks for a proof only where one is needed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from agentop import procid
from agentop.core import Sessions

from . import records, relay, remains


@dataclass
class Proof:
    """Whether nothing of an attempt can still write. `running` and `unsure` say what stands against it."""

    facts: list[str] = field(default_factory=list)
    running: list[dict] = field(default_factory=list)
    unsure: list[dict] = field(default_factory=list)

    @property
    def proven(self) -> bool:
        return not (self.running or self.unsure)

    def token(self, w) -> str:
        """Names exactly what is not proven, so a statement covers what was shown and nothing that came later."""
        return records.digest([w['id'], w['session'], w['status'], sorted([k['code'], k.get('pid', 0), k.get('started', 0)]
                                                                        for k in (*self.running, *self.unsure))])

    def said(self) -> str:
        return '; '.join(k['text'] for k in (*self.running, *self.unsure)) or 'nothing of it runs'

    def to_dict(self) -> dict:
        return {'proven': self.proven, 'facts': self.facts, 'running': self.running, 'unsure': self.unsure}


def _against(code, text, **more):
    return {'code': code, 'text': text, **more}


def prove(project, data, w, *, close=False) -> Proof:
    """Check the recorded agent by its identity, its tmux session, and everything started from its terminal.

    `close` ends its tmux session once its agent is proven gone and nothing runs in it.
    """
    proof, identity = Proof(), w.get('launch_identity') or {}
    launch, mark = w.get('launch'), w.get('process_mark')
    if not identity:
        if launch in ('uncertain', 'starting'):
            proof.unsure.append(_against('launch', f'its launch is {launch}: its tool may still appear'))
        else:
            proof.facts.append('no agent of it ever started')
        return proof
    pid, started = identity['pid'], None
    if mark and mark['pid'] == pid:
        started = mark['identity']
    else:
        started = Sessions.agent_identity(w['session'], pid) or identity.get('started_at')
    standing = procid.standing(procid.Claim(pid, started))
    if standing is procid.Standing.VERIFIED:
        proof.running.append(_against('agent', f'its agent, PID {pid}, still runs', pid=pid))
        return proof
    # Without the boot ID and start ticks, a clock change can make a live agent look like another process.
    if standing is procid.Standing.UNVERIFIABLE or (standing is procid.Standing.REPLACED and not isinstance(started, str)):
        proof.unsure.append(_against('identity', f'whether PID {pid} is still its agent cannot be told', pid=pid))
        return proof
    proof.facts.append(f'its agent, PID {pid}, has ended')

    panes = Sessions.panes()
    if panes is None:
        proof.unsure.append(_against('tmux', 'tmux did not answer'))
        return proof
    if w['session'] in panes:
        if Sessions.pane_busy(w['session']):
            proof.running.append(_against('terminal', f'something runs in its terminal {w["session"]}'))
            return proof
        if not close:
            proof.facts.append('its terminal is open, with nothing running in it')
        else:
            if mark:
                remains.also(mark, panes[w['session']].values())
            relay.Session.kill(w['session'])
            if relay.Session.has(w['session']):
                proof.unsure.append(_against('tmux', 'its tmux session did not close'))
                return proof
            proof.facts.append('its terminal was closed')
    else:
        proof.facts.append('its tmux session is gone')
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    found = _left(project, mark, tree)
    if close:
        # What a closed terminal hangs up takes a moment to end.
        until = time.monotonic() + 1
        while found.ours and time.monotonic() < until:
            time.sleep(0.05)
            found = _left(project, mark, tree)
    shell = set(panes[w['session']].values()) if w['session'] in panes and not close else set()
    proof.running += [_against('process', f'{k["name"]}, PID {k["pid"]}: {k["why"]}', pid=k['pid'], started=k['started'])
                      for k in found.ours if k['pid'] not in shell]
    proof.unsure += [_against('process', f'{k["name"]}, PID {k["pid"]}: {k["why"]}', pid=k['pid'], started=k['started'])
                     for k in found.unsure]
    if found.blind:
        proof.unsure.append(_against('blind', f'what it left running cannot be told: {found.blind}'))
    if proof.proven:
        proof.facts.append('nothing started from its terminal is left')
    return proof


def _left(project, mark, tree):
    panes = Sessions.panes()
    return remains.find(mark, area=tree['path'] if tree else None, folder=str(project.dir),
                        panes=None if panes is None else {pane for found in panes.values() for pane in found})


def pane_pids(session) -> list[int]:
    return list(((Sessions.panes() or {}).get(session) or {}).values())


def exited_left(project, data, w):
    """What a tool that ran for a moment left behind, before its kept terminal is closed."""
    pids = pane_pids(w['session'])
    mark = remains.mark(pids[0], procid.started_of(pids[0])) if pids else None
    if mark is None:
        return 'what the tool left running when it exited cannot be told'
    tree = data.get('worktrees', {}).get(w.get('worktree'))
    found = _left(project, mark, tree)
    left = [f'{k["name"]}, PID {k["pid"]}: {k["why"]}' for k in (*found.ours, *found.unsure) if k['pid'] != pids[0]]
    return '; '.join(left) or found.blind
