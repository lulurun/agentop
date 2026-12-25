"""A real agentop service, or one Relay command, over agents which are only files: what is done to them is logged.

    python relay_service.py serve PORT | python relay_service.py command SESSION relay fox steer M1A1 --text Hello
"""

import asyncio
import fcntl
import json
import os
import sys
import time
from types import SimpleNamespace

from agentop import harnesses, ops, paths
from agentop.core import (
    OpsError,
    SessionNotFound,
    Sessions,
    SessionTracker,
    StartResult,
)
from agentop.core import records as registry
from agentop.core.tmux import Session

# A service waits 2 seconds between passes; these wait less, to be killed at more moments in a short test.
PASS_SECONDS, SETTLE_NS = 0.05, 15_000_000


def folder():
    return paths.state_dir().parent / 'fake'


def effects(kind=None):
    try:
        rows = [json.loads(line) for line in (folder() / 'effects').read_text().splitlines()]
    except FileNotFoundError:
        return []
    return [row for row in rows if kind in (None, row['kind'])]


def effect(kind, session, **fields):
    folder().mkdir(exist_ok=True, parents=True)
    with (folder() / 'effects').open('a') as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.write(json.dumps({'kind': kind, 'session': session, 'by': os.getpid(), 'at': time.time(), **fields}) + '\n')


def live():
    found = {}
    for row in effects():
        if row['kind'] == 'start':
            found[row['session']] = row
        elif row['kind'] == 'stop':
            found.pop(row['session'], None)
    return found


def session(sid):
    row = live().get(sid)
    if row is None:
        raise SessionNotFound(sid)

    def send(text, **_):
        effect('send', sid, text=text)

    return SimpleNamespace(id=sid, project=row['project'], tool=row['tool'], conversation_id=row['conversation'],
                           pid=row['pid'], started_at=1.0, display_name=sid, input_problem=lambda: None, send=send,
                           harness=SimpleNamespace(turn_end_settle=0), messages=list)


def start(tool, cwd, label, params=None, *, name=None, project=None, **_):
    # Past the highest process id Linux gives, so never a real one.
    pid = 5_000_000 + len(effects('start'))
    if name in live():
        raise OpsError(f'{name} exists')
    effect('start', name, tool=tool, project=project, conversation=f'{name}-thread', pid=pid)
    registry.upsert_session(name, {'project': project, 'tool': tool, 'managed': True, 'status': 'running',
                                   'agent_session_id': f'{name}-thread', 'agent_pid': pid, 'agent_started': 1.0,
                                   'created_at': time.time()})
    return StartResult(name, pid, 1.0, agent_session_id=f'{name}-thread')


def stop(sid, project=None):
    if sid not in live():
        raise SessionNotFound(sid)
    effect('stop', sid)
    return {'id': sid}


def install():
    Session.list_all = staticmethod(lambda: dict.fromkeys(live(), 0))
    Session.has = staticmethod(lambda sid: sid in live())
    Session.current = staticmethod(lambda: os.environ.get('FAKE_SESSION'))
    Sessions.get = staticmethod(session)
    Sessions.list = staticmethod(lambda **_: [session(sid) for sid in live()])
    SessionTracker._collect = staticmethod(lambda with_meta: ({}, {}, []))
    ops.start, ops.stop_session = start, stop
    harnesses.installed = lambda agents=None: [harnesses.get_agent('codex')]


def serve(port):
    import uvicorn

    from agentop.api import create_app
    from agentop.plugin import DEFAULT_ROOT
    from agentop.service.v3.common.instance import Config
    from agentop.service.v3.common.plugins import PluginHost
    from agentop.service.v3.common.stream import SessionStream

    real = asyncio.sleep
    asyncio.sleep = lambda seconds, *args: real(PASS_SECONDS if seconds == 2 else seconds, *args)
    stream = SessionStream(tick_seconds=3600)
    host = PluginHost(stream, roots=[DEFAULT_ROOT])
    host._folders = lambda: [DEFAULT_ROOT / 'relay']
    register = host._import_and_register

    def imported(*args):
        register(*args)
        from agentop.plugins.relay import journal

        journal.SETTLE_NS = SETTLE_NS

    host._import_and_register = imported
    uvicorn.run(create_app(Config(port=port), stream=stream, plugins=host), host='127.0.0.1', port=port, log_level='warning')


def main():
    install()
    if sys.argv[1] == 'serve':
        serve(int(sys.argv[2]))
    else:
        from agentop import cli
        from agentop.plugins.relay import delivery

        delivery.kick = lambda name: None
        os.environ['FAKE_SESSION'] = sys.argv[2]
        sys.argv = ['agentop', *sys.argv[3:]]
        cli.main()


if __name__ == '__main__':
    main()
