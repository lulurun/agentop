"""Runs inside the Worker sandbox with the system Python: the provider port and the report client. Stdlib only."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

SOCKETS = '/run/relay/sock'
# Files, not a socket: a provider's own command sandbox may forbid connecting to one.
REQUESTS = '/tmp/relay-requests'
REPLIES = '/run/relay/replies'
REPLY_SECONDS = 700


def pipe(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        try:
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def serve(server):
    while True:
        client, _ = server.accept()
        upstream = socket.socket(socket.AF_UNIX)
        try:
            upstream.connect(f'{SOCKETS}/provider.sock')
        except OSError:
            client.close()
            continue
        for source, target in ((client, upstream), (upstream, client)):
            threading.Thread(target=pipe, args=(source, target), daemon=True).start()


def launch(port, argv):
    server = socket.socket()
    server.bind(('127.0.0.1', port))
    server.listen(64)
    threading.Thread(target=serve, args=(server,), daemon=True).start()
    # A stop TERMs the provider; this process leaving first would kill the sandbox before it could finish.
    signal.signal(signal.SIGTERM, lambda *_: None)
    return subprocess.call(argv)


def request(value):
    name = uuid.uuid4().hex
    with open(f'{REQUESTS}/{name}.tmp', 'x', encoding='utf-8') as stream:
        json.dump(value, stream)
    os.rename(f'{REQUESTS}/{name}.tmp', f'{REQUESTS}/{name}.json')
    deadline = time.monotonic() + REPLY_SECONDS
    while time.monotonic() < deadline:
        try:
            with open(f'{REPLIES}/{name}.json', encoding='utf-8') as stream:
                return json.load(stream)
        except FileNotFoundError:
            time.sleep(0.05)
    raise OSError('no reply')


USAGE = """A protected Worker can only run:
  agentop relay worker report --summary TEXT [--blocked] [--likely N]
  agentop relay worker inbox
  agentop relay worker request-effect --kind push|deploy|restart -- ARGV...
  agentop relay worker request-effect --kind write --source FILE --target PATH
  agentop relay worker effect G1
  agentop relay status --json"""


def parse(args):
    if args[:2] != ['relay', 'worker'] or len(args) < 3:
        return None
    operation, rest = args[2], args[3:]
    argv = []
    if '--' in rest:
        argv, rest = rest[rest.index('--') + 1:], rest[:rest.index('--')]
    value = {'operation': operation}
    while rest:
        flag = rest.pop(0)
        if flag == '--json':
            continue
        if flag == '--blocked' and operation == 'report':
            value['blocked'] = True
        elif flag in ('--summary', '--likely', '--kind', '--source', '--target') and rest:
            value[flag[2:]] = rest.pop(0)
        elif operation == 'effect' and not flag.startswith('-') and 'grant' not in value:
            value['grant'] = flag
        else:
            return None
    if value.get('summary') == '-':
        value['summary'] = sys.stdin.read()
    if 'likely' in value:
        value['likely'] = int(value['likely'])
    if operation == 'request-effect':
        value.update(argv=argv, cwd=os.getcwd())
        for key in ('source', 'target'):
            if key in value:
                value[key] = os.path.abspath(value[key])
    return value if operation in ('report', 'inbox', 'request-effect', 'effect') else None


def cli(args):
    # Project guidance has every session read its role here; a Worker has none and sees no records.
    if list(args) in (['relay', 'status'], ['relay', 'status', '--json']):
        print(json.dumps({'current_role': None, 'folder': os.environ.get('AGENTOP_RELAY_FOLDER')}))
        return 0
    try:
        value = parse(list(args))
    except ValueError:
        value = None
    if value is None:
        print(USAGE, file=sys.stderr)
        return 3
    try:
        result = request(value)
    except (OSError, ValueError) as exc:
        print(f'Error: the Relay broker is unavailable: {exc}', file=sys.stderr)
        return 1
    if 'error' in result:
        print(f'Error: {result["error"]}', file=sys.stderr)
        return 3
    print(json.dumps(result['ok']))
    return 0


if __name__ == '__main__':
    if sys.argv[1] == 'launch':
        sys.exit(launch(int(sys.argv[2]), sys.argv[sys.argv.index('--') + 1:]))
    sys.exit(cli(sys.argv[2:]))
